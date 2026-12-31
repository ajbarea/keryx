"""Keep every spoken reply as a small Opus file, the newest up to a size, for klepsydra to play
beside its words in a chat's history.

Contract: docs/reply-clips.md, "Every spoken reply". Every failure is logged at debug and
swallowed; speech never waits on or fails because of these files.
"""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import heapq
import io
import itertools
import json
import logging
import math
import os
import re
import socket
import stat
import time
from collections.abc import Generator
from pathlib import Path

import numpy as np

from keryx.background import Background
from keryx.claim import claim_folder
from keryx.replies import SESSION, STALE_TMP, joined, mark_of
from keryx.speaking import read_json

log = logging.getLogger("keryx")

SCHEMA = 1  # of the index
INDEX = "index.json"
INDEX_MAX = 8 << 20  # bytes read of one; a reply takes about 130
MARK = re.compile(r"[0-9a-f]{32}")
FILE = re.compile(rf"({MARK.pattern})\.opus")
TMP = re.compile(rf"tmp-\d+-(?:{FILE.pattern}|{re.escape(INDEX)})")
WAITING = 32  # replies that may wait to be encoded; past that the newest is not kept
FOLDER_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FOREIGN = (
    errno.ENOTDIR,
    errno.ELOOP,
    errno.ENOENT,
)  # a file, a link, or gone: no folder of keryx's


@dataclasses.dataclass
class Session:
    """One session's folder as last read or written."""

    entries: dict[str, dict]  # its index entries, by mark
    stamp: int  # the folder's own time: another one means that somebody changed what is in it
    told: bool  # whether the index on the disk says the same


class ReplyHistory:
    """One thread of its own writes and deletes, so nothing here needs a lock.

    The files say what is kept: each has its reply's time as its own, and its size is asked of the
    disk. The index is written for readers, and keryx takes only a reply's voice and length from
    it. So a stale or a broken index deletes nothing, and what is over the limit is judged by what
    is there: a folder that somebody else changed is read again first.

    Every name is looked up in a folder held open, never by its path, so no link swapped in for a
    folder can lead a delete outside `replies/`."""

    def __init__(self, folder: Path | None, limit: int, background: bool = True):
        """`folder` is `replies_dir(fleet_dir())`; `limit` is in bytes, and 0 keeps nothing new."""
        self._folder = folder
        self._limit = limit
        self._claim: socket.socket | None = None  # one daemon at a time counts and deletes
        self._sessions: dict[str, Session] | None = None
        self._unread: set[str] = set()  # sessions whose folder could not be read just now
        self._stuck: set[tuple[str, str]] = set()  # out of the index, and not deleted yet
        self._order = itertools.count()
        self._writer = Background("keryx-history", WAITING, background)
        self._on = folder is not None and limit > 0

    def keep(
        self,
        session: str,
        sentences: list[tuple[np.ndarray, int]],
        text: str,
        at: float,
        voice: str = "",
    ) -> None:
        """Keep `sentences`, said by `voice`, as the reply `text` that keryx was given `at`."""
        if self._on and sentences and SESSION.fullmatch(session):
            self._writer.run(lambda: self._keep(session, sentences, mark_of(text), at, voice))

    def close(self, deadline: float) -> None:
        self._on = False
        if self._writer.close(deadline) and self._claim is not None:
            self._claim.close()

    def _keep(
        self,
        session: str,
        sentences: list[tuple[np.ndarray, int]],
        mark: str,
        at: float,
        voice: str,
    ) -> None:
        try:
            with self._replies() as replies:
                if replies is None:
                    return
                samples, rate = joined(sentences)
                sound = opus(samples, rate)
                if len(sound) > self._limit:
                    log.debug("a reply of %s's is larger than all that may be kept", session)
                    return
                entry = {"mark": mark, "at": round(at, 3), "bytes": len(sound)}
                if voice:
                    entry["voice"] = voice
                entry["seconds"] = round(samples.size / rate, 2)
                if self._sessions is None:
                    self._look(replies)
                with contextlib.suppress(FileExistsError):
                    os.mkdir(session, 0o755, dir_fd=replies)
                one = self._fresh(replies, session)
                if one is None:  # rather than write an index without what is there
                    log.debug("%s's kept replies cannot be read: this one is not kept", session)
                    return
                with _folder(session, replies) as folder:
                    try:
                        _put(folder, f"{mark}.opus", sound, entry["at"])
                        self._add(one, entry)
                        self._stuck.discard((session, mark))
                    finally:
                        one.told = False
                        one.stamp = os.fstat(folder).st_mtime_ns
                self._trim(replies, entry["at"])
        except Exception as exc:
            log.debug("could not keep a reply of %s's: %s", session, exc)

    @contextlib.contextmanager
    def _replies(self) -> Generator[int | None]:
        """`replies/`, held open; None unless klepsydra's `fleet/` beside it is a real folder, and
        while another daemon has it."""
        folder = self._folder
        if folder is None:
            yield None
            return
        fleet = folder.parent / "fleet"
        if fleet.is_symlink() or not fleet.is_dir():
            yield None
            return
        folder.mkdir(exist_ok=True)
        with _folder(folder, None) as fd:
            if self._claim is None:
                self._claim = claim_folder("replies", folder)
            if self._claim is None:
                log.debug("another daemon keeps the replies in %s", folder)
            yield fd if self._claim is not None else None

    def _look(self, replies: int) -> None:
        """What an earlier daemon kept, and its litter gone."""
        self._sessions = {}
        for name in os.listdir(replies):
            if SESSION.fullmatch(name):
                self._read(replies, name)

    def _read(self, replies: int, name: str) -> Session | None:
        """Read the folder of session `name`; None when it is not one of keryx's, or cannot be
        read just now."""
        assert self._sessions is not None
        self._sessions.pop(name, None)
        self._unread.discard(name)
        try:
            with _folder(name, replies) as folder:
                stamp = os.fstat(folder).st_mtime_ns
                kept, told = _kept(folder)
        except OSError as exc:
            if exc.errno not in FOREIGN:
                self._unread.add(name)
                log.debug("could not read %s's kept replies: %s", name, exc)
            return None
        one = self._sessions[name] = Session({}, stamp, told)
        for entry in sorted(kept, key=lambda e: e["at"]):
            if (name, entry["mark"]) not in self._stuck:  # `_trim` still deletes that one
                self._add(one, entry)
        return one

    def _fresh(self, replies: int, name: str) -> Session | None:
        """Session `name` as it is on the disk now: read again when somebody else changed it."""
        assert self._sessions is not None
        one = self._sessions.get(name)
        if one is not None:
            try:
                st = os.stat(name, dir_fd=replies, follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode) and st.st_mtime_ns == one.stamp:
                    return one
            except OSError as exc:
                log.debug("could not look at %s's folder: %s", name, exc)
        return self._read(replies, name)

    def _add(self, one: Session, entry: dict) -> None:
        one.entries.pop(entry["mark"], None)
        one.entries[entry["mark"]] = entry | {"order": next(self._order)}

    def _trim(self, replies: int, now: float) -> None:
        """Bring the total under the limit, oldest first, `now` being the time of the reply just
        kept. A reply leaves its index before its file goes, and what could not be written or
        deleted the last time is tried again."""
        assert self._sessions is not None
        if self._total() > self._limit:
            for name in [*self._sessions, *self._unread]:
                if one := self._fresh(replies, name):
                    self._not_ahead(replies, name, one, now)
            total = self._total()
            oldest = [
                (e["at"], e["order"], name, mark)
                for name, one in self._sessions.items()
                for mark, e in one.entries.items()
            ]
            heapq.heapify(oldest)
            while total > self._limit:
                _, _, name, mark = heapq.heappop(oldest)
                one = self._sessions[name]
                total -= one.entries.pop(mark)["bytes"]
                one.told = False
                self._stuck.add((name, mark))
        doomed: dict[str, list[str]] = {}
        for name, mark in self._stuck:
            doomed.setdefault(name, []).append(mark)
        changed = doomed.keys() | {name for name, one in self._sessions.items() if not one.told}
        for name in changed:
            try:
                self._write(replies, name, doomed.get(name, []))
            except OSError as exc:
                if exc.errno in FOREIGN:  # the folder is gone, or something else has its name
                    self._sessions.pop(name, None)
                    self._stuck -= {(name, mark) for mark in doomed.get(name, [])}
                log.debug("could not tidy %s's kept replies: %s", name, exc)

    def _not_ahead(self, replies: int, name: str, one: Session, now: float) -> None:
        """Give session `name`'s replies from after `now` that time: a clock that ran ahead and was
        put right would else have its replies stay, and every one said since go first."""
        ahead = [e for e in one.entries.values() if e["at"] > now]
        if not ahead:
            return
        one.told = False
        with contextlib.suppress(OSError), _folder(name, replies) as folder:
            for e in ahead:
                e["at"] = now
                if _regular(folder, file := f"{e['mark']}.opus"):
                    os.utime(file, (now, now), dir_fd=folder, follow_symlinks=False)

    def _total(self) -> int:
        assert self._sessions is not None
        return sum(e["bytes"] for one in self._sessions.values() for e in one.entries.values())

    def _write(self, replies: int, name: str, doomed: list[str]) -> None:
        """Session `name`'s index as its entries are now, then the files of `doomed` gone."""
        assert self._sessions is not None
        one = self._sessions.get(name)
        with _folder(name, replies) as folder:
            if one is not None:
                # An index that another program holds open is written at the next reply. The files
                # go all the same: the limit counts for more than a list that is late.
                try:
                    if one.entries:
                        _put(folder, INDEX, _index(one.entries))
                    else:
                        _delete(folder, INDEX)
                    one.told = True
                except OSError as exc:
                    log.debug("could not write the index of %s's replies: %s", name, exc)
            for mark in doomed:
                try:
                    _delete(folder, f"{mark}.opus")
                    self._stuck.discard((name, mark))
                except OSError as exc:
                    log.debug("could not delete a reply of %s's: %s", name, exc)
            if one is not None:
                one.stamp = os.fstat(folder).st_mtime_ns
        if one is None or (one.told and not one.entries):
            self._sessions.pop(name, None)
            with contextlib.suppress(OSError):  # something else is in it: it stays
                os.rmdir(name, dir_fd=replies)


def opus(samples: np.ndarray, rate: int) -> bytes:
    """`samples` as Ogg Opus."""
    import soundfile

    out = io.BytesIO()
    with soundfile.SoundFile(out, "w", rate, 1, format="OGG", subtype="OPUS") as f:
        # A second at a time: one write of a long recording has overrun the stack in libsndfile's
        # Ogg code (libsndfile/libsndfile#1093).
        for start in range(0, samples.size, rate):
            f.write(samples[start : start + rate])
    return out.getvalue()


@contextlib.contextmanager
def _folder(name: str | Path, within: int | None) -> Generator[int]:
    """The real folder `name` in the open folder `within`, held open; OSError for a link."""
    fd = os.open(name, FOLDER_FLAGS, dir_fd=within)
    try:
        yield fd
    finally:
        os.close(fd)


def _put(folder: int, name: str, data: bytes, at: float | None = None) -> None:
    """Write `name` in the open `folder` whole, by a temp file moved over the old one; its time is
    `at`, given one."""
    tmp = f"tmp-{os.getpid()}-{name}"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp, dir_fd=folder)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=folder)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            if at is not None:
                f.flush()
                os.utime(f.fileno(), (at, at))
        os.replace(tmp, name, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=folder)
        raise


def _regular(folder: int, name: str) -> os.stat_result | None:
    """The stat of `name` in the open `folder` when it is a regular file, not a link."""
    try:
        st = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def _delete(folder: int, name: str) -> None:
    """Delete the regular file `name` from the open `folder`; what is not keryx's is left."""
    if _regular(folder, name):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=folder)


def _index(entries: dict[str, dict]) -> bytes:
    replies = [
        {k: v for k, v in e.items() if k != "order"}
        for e in sorted(entries.values(), key=lambda e: (e["at"], e["order"]))
    ]
    return (json.dumps({"v": SCHEMA, "replies": replies}, separators=(",", ":")) + "\n").encode()


def _kept(folder: int) -> tuple[list[dict], bool]:
    """An entry for each reply in the open `folder`, and whether its index says just that."""
    listed: list = []
    try:
        doc = read_json(INDEX, INDEX_MAX, folder)
        if (
            isinstance(doc, dict)
            and doc.get("v") == SCHEMA
            and isinstance(doc.get("replies"), list)
        ):
            listed = doc["replies"]
    except (OSError, ValueError, RecursionError) as exc:
        if not isinstance(exc, FileNotFoundError):
            log.debug("an index of kept replies cannot be read, and is made again: %s", exc)
    told = {e["mark"]: e for e in listed if isinstance(e, dict) and isinstance(e.get("mark"), str)}
    kept: list[dict] = []
    now = time.time()
    for name in os.listdir(folder):
        if m := FILE.fullmatch(name):
            if st := _regular(folder, name):
                kept.append(_entry(m[1], st, told.get(m[1], {})))
        elif (
            TMP.fullmatch(name) and (st := _regular(folder, name)) and now - st.st_mtime > STALE_TMP
        ):
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=folder)
    # An empty folder is told of too: it is taken away.
    return kept, bool(kept) and listed == sorted(kept, key=lambda e: e["at"])


def _entry(mark: str, st: os.stat_result, listed: dict) -> dict:
    """The index entry of a file, with what an index says of it as it is: its voice, its length and
    its time to the millisecond, which WSL cuts to whole seconds on a Windows drive."""
    entry = {"mark": mark, "at": round(st.st_mtime, 3), "bytes": st.st_size}
    at = listed.get("at")
    same = isinstance(at, int | float) and entry["at"] <= at < entry["at"] + 1
    if same and listed.get("bytes") == st.st_size:
        entry["at"] = at
        if isinstance(listed.get("voice"), str):
            entry["voice"] = listed["voice"]
        seconds = listed.get("seconds")
        if isinstance(seconds, float) and math.isfinite(seconds):
            entry["seconds"] = seconds
    return entry
