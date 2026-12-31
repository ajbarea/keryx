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
import re
import time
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
    def __init__(self, folder: Path | None, enabled: bool = True, keep: int = KEEP):
        """`folder` is `replies_dir(fleet_dir())`; nothing is written unless klepsydra's
        `fleet/` beside it is a real folder."""
        self._folder = folder
        self._enabled = enabled
        self._keep = keep

    def save(
        self, session: str, sentences: list[tuple[np.ndarray, int]], text: str, at: float
    ) -> None:
        """Write `sentences` (samples and rate, in order) as `session`'s one clip, replacing
        its last, with the mark of the reply's `text`, given to keryx `at`; then drop all but the
        newest `keep` sessions' files. No sentences removes the session's clip, which an older
        reply would otherwise stand in for. A clip of a newer reply stays."""
        folder = self._folder
        if not (self._enabled and folder and SESSION.fullmatch(session)):
            return
        clip, mark = folder / f"{session}.wav", folder / f"{session}.json"
        tmp_clip, tmp_mark = (folder / f"tmp-{os.getpid()}-{f.name}" for f in (clip, mark))
        try:
            fleet = folder.parent / "fleet"
            if fleet.is_symlink() or not fleet.is_dir() or folder.is_symlink():
                return
            folder.mkdir(exist_ok=True)
            if at < _marked_at(mark) <= time.time():
                return
            size = 0
            if sentences:
                write_wav(tmp_clip, *_joined(sentences))
                size = tmp_clip.stat().st_size
            doc = {"v": SCHEMA, "mark": mark_of(text), "at": round(at, 3), "bytes": size}
            tmp_mark.write_text(json.dumps(doc, separators=(",", ":")) + "\n")
            # The mark first: until the clip follows, its size says the two do not belong together.
            os.replace(tmp_mark, mark)
            if sentences:
                os.replace(tmp_clip, clip)
            else:
                clip.unlink(missing_ok=True)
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
