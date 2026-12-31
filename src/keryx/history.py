"""Keep every spoken reply as a small Opus file, the newest up to a size, for klepsydra to play
beside its words in a chat's history.

Contract: docs/reply-clips.md, "Every spoken reply". Every failure is logged at debug and
swallowed; speech never waits on or fails because of these files.
"""

from __future__ import annotations

import contextlib
import heapq
import io
import json
import logging
import math
import os
import re
import stat
import time
from collections.abc import Generator
from pathlib import Path
from typing import TypeGuard

import numpy as np

from keryx.background import Background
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

Kept = dict[str, dict]  # one session's index entries, by mark


class ReplyHistory:
    """One thread of its own writes and deletes, so nothing here needs a lock.

    The folders are listed once, at the first reply; after that `_kept` is what is there. Every
    name is looked up in a folder held open, never by its path, so no link swapped in for a
    folder can lead a delete outside `replies/`."""

    def __init__(self, folder: Path | None, limit: int, background: bool = True):
        """`folder` is `replies_dir(fleet_dir())`; `limit` is in bytes, and 0 keeps nothing new."""
        self._folder = folder
        self._limit = limit
        self._kept: dict[str, Kept] | None = None
        self._total = 0
        self._oldest: list[tuple[float, str, str]] = []  # a heap; an entry replaced since is stale
        self._stuck: set[tuple[str, str]] = set()  # out of the index, and not deleted yet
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
        self._writer.close(deadline)

    def _keep(
        self,
        session: str,
        sentences: list[tuple[np.ndarray, int]],
        mark: str,
        at: float,
        voice: str,
    ) -> None:
        try:
            samples, rate = joined(sentences)
            sound = opus(samples, rate)
            entry = {"mark": mark, "at": round(at, 3), "bytes": len(sound)}
            if voice:
                entry["voice"] = voice
            entry["seconds"] = round(samples.size / rate, 2)
            with self._replies(make=True) as replies:
                if replies is None:
                    return
                if self._kept is None:
                    self._look(replies)
                with contextlib.suppress(FileExistsError):
                    os.mkdir(session, 0o755, dir_fd=replies)
                with _folder(session, replies) as folder:
                    _put(folder, f"{mark}.opus", sound)
                self._add(session, entry)
                self._stuck.discard((session, mark))
                self._trim(replies, session)
        except Exception as exc:
            log.debug("could not keep a reply of %s's: %s", session, exc)

    @contextlib.contextmanager
    def _replies(self, make: bool = False) -> Generator[int | None]:
        """`replies/`, held open; None unless klepsydra's `fleet/` beside it is a real folder."""
        folder = self._folder
        if folder is None:
            yield None
            return
        fleet = folder.parent / "fleet"
        if fleet.is_symlink() or not fleet.is_dir():
            yield None
            return
        if make:
            folder.mkdir(exist_ok=True)
        with _folder(folder, None) as fd:
            yield fd

    def _look(self, replies: int) -> None:
        """What an earlier daemon kept, and its litter gone."""
        kept: dict[str, Kept] = {}
        for name in os.listdir(replies):
            if SESSION.fullmatch(name):
                try:
                    with _folder(name, replies) as folder:
                        kept[name] = _read(folder)
                except OSError as exc:  # a link, a file, or a folder that cannot be read
                    log.debug("not one of keryx's reply folders: %s: %s", name, exc)
        # keryx leaves no more than its limit, so either that is lower now or an index is wrong:
        # what is deleted next must not rest on its word.
        if sum(e["bytes"] for entries in kept.values() for e in entries.values()) > self._limit:
            for name, entries in kept.items():
                with contextlib.suppress(OSError), _folder(name, replies) as folder:
                    for mark, entry in entries.items():
                        st = _regular(folder, f"{mark}.opus")
                        entry["bytes"] = st.st_size if st else 0
        self._kept, self._total, self._oldest = {}, 0, []
        for session, entries in kept.items():
            for entry in entries.values():
                self._add(session, entry)

    def _add(self, session: str, entry: dict) -> None:
        assert self._kept is not None
        entries = self._kept.setdefault(session, {})
        if (old := entries.pop(entry["mark"], None)) is not None:
            self._total -= old["bytes"]
        entries[entry["mark"]] = entry
        self._total += entry["bytes"]
        heapq.heappush(self._oldest, (entry["at"], session, entry["mark"]))

    def _trim(self, replies: int, session: str) -> None:
        """Bring the total under the limit, oldest first, and write the index of `session` and of
        every session that lost a reply: a reply leaves the index before its file goes."""
        assert self._kept is not None
        changed = {session}
        while self._total > self._limit and self._oldest:
            at, owner, mark = heapq.heappop(self._oldest)
            entry = self._kept.get(owner, {}).get(mark)
            if entry is None or entry["at"] != at:
                continue  # said again since: the newer one is further on in the heap
            del self._kept[owner][mark]
            self._total -= entry["bytes"]
            self._stuck.add((owner, mark))
            changed.add(owner)
        for owner in changed:
            if entries := self._kept.get(owner):
                try:
                    with _folder(owner, replies) as folder:
                        _put(folder, INDEX, _index(entries))
                except OSError as exc:
                    log.debug("could not write the index of %s's replies: %s", owner, exc)
        for owner, mark in list(self._stuck):
            if _delete(replies, owner, f"{mark}.opus"):
                self._stuck.discard((owner, mark))
                changed.add(owner)
        for owner in changed:
            if not self._kept.get(owner):
                self._kept.pop(owner, None)
                _delete(replies, owner, INDEX)
                with contextlib.suppress(OSError):  # something else is in it: it stays
                    os.rmdir(owner, dir_fd=replies)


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


def _put(folder: int, name: str, data: bytes) -> None:
    """Write `name` in the open `folder` whole, by a temp file moved over the old one."""
    tmp = f"tmp-{os.getpid()}-{name}"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp, dir_fd=folder)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=folder)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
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


def _delete(replies: int, session: str, name: str) -> bool:
    """Delete the regular file `name` from `session`'s real folder. False when it is still there
    and may go later; what is not keryx's is left, and counts as gone."""
    try:
        with _folder(session, replies) as folder:
            if _regular(folder, name):
                os.unlink(name, dir_fd=folder)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError as exc:
        log.debug("could not delete %s of %s's: %s", name, session, exc)
        return False


def _index(entries: Kept) -> bytes:
    replies = sorted(entries.values(), key=lambda e: e["at"])
    return (json.dumps({"v": SCHEMA, "replies": replies}, separators=(",", ":")) + "\n").encode()


def _read(folder: int) -> Kept:
    """The replies in the open `folder`, by the index where it names them: asking a Windows drive
    for one file's size takes a millisecond, and there can be ten thousand."""
    listed: Kept = {}
    try:
        doc = read_json(INDEX, INDEX_MAX, folder)
        replies = doc.get("replies") if isinstance(doc, dict) and doc.get("v") == SCHEMA else None
        for entry in replies if isinstance(replies, list) else ():
            if sane := _entry(entry):
                listed[sane["mark"]] = sane
    except (OSError, ValueError, RecursionError) as exc:
        if not isinstance(exc, FileNotFoundError):
            log.debug("an index of kept replies cannot be read, and is made again: %s", exc)
    kept: Kept = {}
    now = time.time()
    for name in os.listdir(folder):
        if m := FILE.fullmatch(name):
            if entry := listed.get(m[1]):
                kept[m[1]] = entry
            elif st := _regular(folder, name):
                kept[m[1]] = {"mark": m[1], "at": round(st.st_mtime, 3), "bytes": st.st_size}
        elif (
            TMP.fullmatch(name) and (st := _regular(folder, name)) and now - st.st_mtime > STALE_TMP
        ):
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=folder)
    return kept


def _entry(entry: object) -> dict | None:
    """An index's entry with the fields that make sense; None without a mark, a time or a size."""
    if not isinstance(entry, dict):
        return None
    mark, at, size = entry.get("mark"), entry.get("at"), entry.get("bytes")
    if not (isinstance(mark, str) and MARK.fullmatch(mark) and _number(at) and _number(size)):
        return None
    # A time ahead of the clock would never be the oldest.
    out = {"mark": mark, "at": min(at, round(time.time(), 3)), "bytes": max(int(size), 0)}
    if isinstance(entry.get("voice"), str):
        out["voice"] = entry["voice"]
    if _number(entry.get("seconds")):
        out["seconds"] = entry["seconds"]
    return out


def _number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
