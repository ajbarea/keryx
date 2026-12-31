"""Keep each session's latest spoken reply as one clip, for klepsydra's wall to play again, with a
mark beside it that says which reply it holds.

Contract: docs/reply-clips.md. Every failure is logged at debug and swallowed; speech never
waits on or fails because of these files.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path

import numpy as np

from keryx.speaking import read_json
from keryx.voice import write_wav

log = logging.getLogger("keryx")

FOLDER = "replies"
SCHEMA = 1  # of the mark's file
KEEP = 32  # sessions whose files are kept, newest first; klepsydra shows far fewer than this
GAP = 0.25  # seconds of silence between sentences, as the player leaves between clips
STALE_TMP = 60.0  # seconds before another run's temp file counts as litter
SESSION = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
KEPT = re.compile(rf"({SESSION.pattern})\.(wav|json)")
TMP = re.compile(rf"tmp-\d+-{SESSION.pattern}\.(?:wav|json)")
MARKED_CHARS = 4000  # of a reply's text that its mark covers; klepsydra keeps a reply to 8,000
WAITING = 64  # writes that may wait for a slow drive; past that the newest is dropped
CLOSE_WAIT = 2.0  # seconds `close` waits for them (a hung drive must not hold up the exit)
MARK_BYTES_MAX = 4096  # read of a mark's file, which holds about 100
_BLANK = re.compile(r"[ \t\n\r\f\v]+")
_LONE = re.compile("[\ud800-\udfff]")


def replies_dir(fleet: Path | None) -> Path | None:
    """The clips' folder: `replies/` beside klepsydra's `fleet/`."""
    return None if fleet is None else fleet.parent / FOLDER


def mark_of(text: str) -> str:
    """A reply's mark: the same for the text the Stop hook gives and the text in the transcript."""
    kept = _LONE.sub("\ufffd", _BLANK.sub("", text)[:MARKED_CHARS])
    return hashlib.sha256(kept.encode()).hexdigest()[:32]


class ReplyClips:
    def __init__(
        self,
        folder: Path | None,
        enabled: bool = True,
        keep: int = KEEP,
        background: bool = True,
    ):
        """`folder` is `replies_dir(fleet_dir())`; nothing is written unless klepsydra's
        `fleet/` beside it is a real folder. With `background`, one worker thread writes, in
        order: a clip takes a Windows drive a tenth of a second, which speech must not wait."""
        self._folder = folder
        self._enabled = enabled and folder is not None
        self._keep = keep
        self._todo: queue.Queue[Callable[[], None] | None] = queue.Queue(WAITING)
        self._worker: threading.Thread | None = None
        if background and self._enabled:
            self._worker = threading.Thread(target=self._work, name="keryx-replies", daemon=True)
            self._worker.start()

    def begin(self, session: str, text: str, at: float) -> None:
        """Say that a clip of the reply `text`, given to keryx `at`, is being made."""
        self._run(lambda: self._write(session, None, text, at))

    def save(
        self, session: str, sentences: list[tuple[np.ndarray, int]], text: str, at: float
    ) -> None:
        """Keep `sentences` as the clip of the reply `text`, given to keryx `at`."""
        self._run(lambda: self._write(session, sentences, text, at))

    def close(self) -> None:
        """Let the writes that wait be done, for at most `CLOSE_WAIT`; later ones are dropped."""
        self._enabled = False
        if self._worker is not None:
            with contextlib.suppress(queue.Full):
                self._todo.put(None, timeout=CLOSE_WAIT)
            self._worker.join(CLOSE_WAIT)

    def _run(self, write: Callable[[], None]) -> None:
        if not self._enabled:
            return
        if self._worker is None:
            write()
            return
        try:
            self._todo.put_nowait(write)
        except queue.Full:
            log.debug("the replies folder is too slow: a clip was dropped")

    def _work(self) -> None:
        while (write := self._todo.get()) is not None:
            write()

    def _write(
        self, session: str, sentences: list[tuple[np.ndarray, int]] | None, text: str, at: float
    ) -> None:
        """Write `sentences` (samples and rate, in order) as `session`'s one clip, replacing
        its last, with the mark of the reply's `text`, given to keryx `at`; then drop all but the
        newest `keep` sessions' files. No sentences removes the session's clip, which an older
        reply would otherwise stand in for; None only says the clip is being made. A newer
        reply's files stay."""
        folder = self._folder
        if folder is None or not SESSION.fullmatch(session):
            return
        at = round(at, 3)  # as it is written, so a reply is never older than its own mark
        clip, mark = folder / f"{session}.wav", folder / f"{session}.json"
        tmp_clip, tmp_mark = (folder / f"tmp-{os.getpid()}-{f.name}" for f in (clip, mark))
        try:
            fleet = folder.parent / "fleet"
            if fleet.is_symlink() or not fleet.is_dir() or folder.is_symlink():
                return
            folder.mkdir(exist_ok=True)
            if at < _marked_at(mark) <= time.time():
                return
            doc = {"v": SCHEMA, "mark": mark_of(text), "at": at}
            if sentences:
                write_wav(tmp_clip, *_joined(sentences))
                doc["bytes"] = tmp_clip.stat().st_size
            elif sentences is not None:
                doc["bytes"] = 0
            tmp_mark.write_text(json.dumps(doc, separators=(",", ":")) + "\n")
            # The mark first: until the clip follows, its size says the two do not belong together.
            os.replace(tmp_mark, mark)
            if sentences:
                os.replace(tmp_clip, clip)
            elif sentences is not None:
                clip.unlink(missing_ok=True)
            if sentences is not None:
                self._prune(folder)
        except Exception as exc:
            log.debug("could not keep %s's reply: %s", session, exc)
            for tmp in (tmp_clip, tmp_mark):
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)

    def _prune(self, folder: Path) -> None:
        sessions: dict[str, dict[str, os.DirEntry[str]]] = {}  # by id, its files by ending
        now = time.time()
        for entry in os.scandir(folder):
            try:
                if (m := KEPT.fullmatch(entry.name)) and entry.is_file(follow_symlinks=False):
                    sessions.setdefault(m[1], {})[m[2]] = entry
                elif TMP.fullmatch(entry.name) and now - entry.stat().st_mtime > STALE_TMP:
                    os.unlink(entry.path)
            except OSError as exc:
                log.debug("could not prune %s: %s", entry.name, exc)
        if len(sessions) <= self._keep:
            return  # the usual case, with no file's time to ask for
        newest = sorted(sessions.values(), key=_written, reverse=True)
        for files in newest[self._keep :]:
            for entry in files.values():
                with contextlib.suppress(OSError):
                    os.unlink(entry.path)


def _joined(sentences: list[tuple[np.ndarray, int]]) -> tuple[np.ndarray, int]:
    """The sentences as one run of samples, with a gap between them, and their rate."""
    rate = sentences[0][1]
    gap = np.zeros(round(rate * GAP), dtype=np.float32)
    parts: list[np.ndarray] = []
    # Kokoro has one rate; a sentence at another would play at the wrong pitch.
    for samples, r in sentences:
        if r != rate:
            continue
        if parts:
            parts.append(gap)
        parts.append(np.asarray(samples, dtype=np.float32))
    return np.concatenate(parts), rate


def _marked_at(mark: Path) -> float:
    """When the reply that `mark` names was given to keryx; 0 where there is no mark to read."""
    try:
        doc = read_json(mark, MARK_BYTES_MAX)
        return float(doc["at"]) if isinstance(doc, dict) else 0.0
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return 0.0


def _written(files: dict[str, os.DirEntry[str]]) -> float:
    """When a session's clip was written, or its mark where there is no clip."""
    try:
        return (files.get("wav") or files["json"]).stat().st_mtime
    except OSError:
        return 0.0
