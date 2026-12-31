"""The speech queue: shorten each utterance, synthesize it sentence by sentence, play it.

Shortening has its own thread, so a notice is spoken while a reply waits on the model.
Synthesis runs ahead of playback, by up to PLAY_AHEAD queued sentences plus the one in
flight and one waiting for room, so speech starts after the first sentence is ready instead
of after the whole line. A repo name is announced when its line starts playing, and only if
the last line heard came from another repo. One queue serves every Claude
session on the machine, so sessions never talk over each other.
"""

from __future__ import annotations

import dataclasses
import itertools
import logging
import queue
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import numpy as np

from keryx import applog
from keryx.config import volume_reader
from keryx.loudness import apply_volume
from keryx.player import Player
from keryx.replies import ReplyClips
from keryx.speaking import SpeakingSignal, envelope
from keryx.text import split_sentences
from keryx.voice import write_wav
from keryx.voices import POOL, VoiceSpec, holder

log = logging.getLogger("keryx")

RING = 8  # WAV slots; more than can be queued for playback at once
PLAY_AHEAD = 2
# Other apps come back up after this much quiet, so the music does not pump between lines.
UNDUCK_AFTER = 1.0
LAST_LINES = 64  # holders whose last line can be said again
ANNOUNCEMENTS = 32  # synthesized repo names kept


class Voice(Protocol):
    def synth(self, text: str, voice: VoiceSpec | None = None) -> tuple[np.ndarray, int]: ...
    def has(self, spec: VoiceSpec) -> bool: ...


class Voices(Protocol):
    def assign(
        self, holder: str, source: str, requested: str | None = None, face: str | None = None
    ) -> VoiceSpec: ...
    def pin(self, holder: str, label: str) -> bool: ...


class SpeechQueue(Protocol):
    def submit(self, utt: Utterance) -> None: ...
    def stop(self) -> None: ...
    def claim(
        self, holder: str, source: str, voice: str | None = None, face: str | None = None
    ) -> VoiceSpec | None: ...
    def pin(self, holder: str, label: str) -> bool: ...
    def knows(self, spec: VoiceSpec) -> bool: ...
    def again(self, holder: str) -> bool: ...
    def close(self, timeout: float = 5.0) -> None: ...
    def idle(self) -> bool: ...
    def render(self, text: str, path: Path, voice: VoiceSpec | None = None) -> float: ...


@dataclass
class Utterance:
    text: str
    kind: str = "reply"  # "reply" is shortened first; "notice" is spoken as given
    session: str = ""
    terminal: str = ""  # holds the voice; the session when empty
    source: str = ""
    cancelled: threading.Event = field(default_factory=threading.Event)
    line: str | None = None  # the words to say, once shortened
    voice: VoiceSpec | None = None  # None: the configured voice
    heard: bool = False  # its first sentence has started playing
    announced: bool = False  # its source name was heard before the line
    always_announce: bool = False  # a replay repeats the name it was first heard with
    replay: bool = False  # said before; only here because someone asked again


@dataclass(frozen=True, slots=True)
class _Clip:
    """One sentence's audio for the play thread; no `wav` marks all of `utt`'s audio queued."""

    utt: Utterance
    wav: Path | None = None
    seconds: float = 0.0
    announcement: bool = False
    levels: list[float] = field(default_factory=list)
    sentence: str = ""  # what `spoken` records once the clip plays


class Speaker:
    def __init__(
        self,
        shorten: Callable[[str], str],
        voice: Voice,
        player: Player,
        audio_dir: Path,
        voices: Voices | None = None,
        pronounce: Callable[[str], str] | None = None,
        signal: SpeakingSignal | None = None,
        replies: ReplyClips | None = None,
        volume: Callable[[], int] | None = None,
    ):
        """`voices` picks each session's voice; None speaks everything in the default.
        `pronounce` rewrites each sentence just before synthesis; `signal` tells klepsydra
        which clip is playing; `replies` keeps each session's latest reply for it; `volume`
        supplies the 0-100 playback volume read before each clip."""
        self._signal = signal
        self._replies = replies
        self._volume = volume or volume_reader()
        self._shorten = shorten
        self._voices = voices
        self._pronounce = pronounce or (lambda text: text)
        self._last: dict[str, Utterance] = {}  # holder -> its last line, to say again
        self._voice = voice
        self._player = player
        self._audio_dir = audio_dir
        self._cond = threading.Condition()
        self._synth_lock = threading.Lock()
        self._to_shorten: list[Utterance] = []  # replies waiting for the summarizer
        self._pending: list[Utterance] = []  # waiting for synthesis
        self._active: list[Utterance] = []  # submitted and not yet fully played
        self._last_source = ""  # the repo whose name was last heard
        self._announcements: dict[tuple[str, VoiceSpec | None], tuple[np.ndarray, int]] = {}
        self._slots = itertools.cycle(range(RING))
        # A clip to play, a clip without audio once its utt's audio is all queued, None to stop.
        self._play_q: queue.Queue[_Clip | None] = queue.Queue(PLAY_AHEAD)
        self._closed = False
        self._synthesizing = False  # the synth thread holds an utterance
        self.spoken: deque[str] = deque(maxlen=50)  # recent sentences, for logs and tests
        self._threads = [
            threading.Thread(target=self._shorten_loop, daemon=True),
            threading.Thread(target=self._synth_loop, daemon=True),
            threading.Thread(target=self._play_loop, daemon=True),
        ]
        for t in self._threads:
            t.start()

    def submit(self, utt: Utterance) -> None:
        if utt.voice is None and self._voices is not None:
            utt.voice = self._voices.assign(holder(utt.terminal, utt.session), utt.source)
        with self._cond:
            (self._to_shorten if utt.kind == "reply" else self._pending).append(utt)
            self._active.append(utt)
            self._cond.notify_all()

    def claim(
        self, holder: str, source: str, voice: str | None = None, face: str | None = None
    ) -> VoiceSpec | None:
        """`holder` started, sent a prompt or speaks: hold its voice, and return it."""
        if self._voices is not None and holder:
            return self._voices.assign(holder, source, requested=voice, face=face)
        return None

    def pin(self, holder: str, label: str) -> bool:
        """Hold `holder` on the voice `label` (`keryx voice`); False if voices are off here."""
        return self._voices is not None and self._voices.pin(holder, label)

    def knows(self, spec: VoiceSpec) -> bool:
        return self._voice.has(spec)

    def render(self, text: str, path: Path, voice: VoiceSpec | None = None) -> float:
        """Synthesize `text` directly to `path` as a single WAV file without playing it."""
        from keryx.voice import render_wav

        spec = voice or getattr(self._voice, "voice", VoiceSpec((POOL[0],)))
        with self._synth_lock:
            return render_wav(text, path, spec, self._voice, self._pronounce)

    def stop(self) -> None:
        """Cancel queued and playing speech."""
        self._cancel(lambda u: True)

    def _cancel(self, doomed: Callable[[Utterance], bool]) -> None:
        with self._cond:
            for utt in self._active:
                if doomed(utt):
                    utt.cancelled.set()
            waiting = self._to_shorten + self._pending
            dropped = [u for u in waiting if u.cancelled.is_set()]
            self._to_shorten[:] = [u for u in self._to_shorten if not u.cancelled.is_set()]
            self._pending[:] = [u for u in self._pending if not u.cancelled.is_set()]
            # Never synthesized, so no end-of-audio marker will come to retire them.
            for utt in dropped:
                self._active.remove(utt)

    def close(self, timeout: float = 5.0) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        for t in self._threads:
            t.join(timeout)
        if self._signal is not None:
            self._signal.clear()
            self._signal.close()

    def idle(self) -> bool:
        with self._cond:
            return not self._active

    def _next(self, waiting: list[Utterance], synth: bool = False) -> Utterance | None:
        with self._cond:
            if synth:
                self._synthesizing = False
            while not waiting and not self._closed:
                self._cond.wait()
            if self._closed:
                return None
            utt = waiting.pop(0)
            if synth:
                self._synthesizing = True  # in the same lock as the pop, so quiet never flickers
            return utt

    def _quiet(self) -> bool:
        """Nothing left to synthesize or play; a reply still being shortened does not count."""
        with self._cond:
            return not self._pending and not self._synthesizing and self._play_q.empty()

    def _shorten_loop(self) -> None:
        while (utt := self._next(self._to_shorten)) is not None:
            try:
                line = self._shorten(utt.text)
            except Exception:
                failed("reply.shorten_failed", f"could not shorten {len(utt.text)} chars", utt)
                line = ""
            with self._cond:
                if utt.cancelled.is_set():
                    self._active.remove(utt)
                    continue
                utt.line = line
                self._pending.append(utt)
                self._cond.notify_all()

    def again(self, holder: str) -> bool:
        """Say `holder`'s last line again in the same voice (anyone's, without a holder)."""
        with self._cond:
            last = self._last.get(holder) if holder else None
            if last is None and not holder and self._last:
                last = next(reversed(self._last.values()))
            if last is None or not last.line:
                return False
            # Cut off what that session is saying now, so the replay is not heard after it, and
            # a waiting replay of the same line, so asking twice does not say it twice. Any other
            # line still waiting, synthesized or not, plays first. One lock from reading the last
            # line to here, so no new line can start in between and be cut.
            self._cancel(
                lambda u: (
                    (u.heard or (u.replay and u.line == last.line))
                    and _owned(u, last.session, last.terminal)
                )
            )
            self.submit(dataclasses.replace(last, cancelled=threading.Event(), replay=True))
            return True

    def _remember(self, utt: Utterance) -> None:
        """Record what `utt` is saying, as its first sentence starts: what was never heard
        cannot be said again."""
        line = utt.line if utt.line is not None else utt.text
        with self._cond:
            key = holder(utt.terminal, utt.session)
            self._last.pop(key, None)  # re-insert so the newest comes last
            self._last[key] = Utterance(
                text=line,
                kind="notice",
                session=utt.session,
                terminal=utt.terminal,
                source=utt.source,
                always_announce=utt.announced,
                voice=utt.voice,
                line=line,
            )
            while len(self._last) > LAST_LINES:
                self._last.pop(next(iter(self._last)))

    def _synth_loop(self) -> None:
        while (utt := self._next(self._pending, synth=True)) is not None:
            try:
                line = "" if utt.cancelled.is_set() else self._text(utt)
                sentences = split_sentences(line)
                if sentences and utt.source:
                    # Whether it is said is decided as it comes up to play.
                    self._clip(utt, f"{utt.source}:", announcement=True)
                said: list[tuple[np.ndarray, int]] = []
                for sentence in sentences:
                    if utt.cancelled.is_set():
                        break
                    if (audio := self._clip(utt, sentence)) is not None:
                        said.append(audio)
                # A reply without its repo name, as far as it was synthesized when cut off;
                # a replay is a notice.
                if self._replies is not None and utt.kind == "reply":
                    self._replies.save(utt.session, said)
            except Exception:
                failed("clip.synth_failed", f"could not synthesize {len(utt.text)} chars", utt)
            finally:
                self._play_q.put(_Clip(utt))
        self._play_q.put(None)

    @staticmethod
    def _text(utt: Utterance) -> str:
        return utt.line if utt.line is not None else utt.text

    def _clip(
        self, utt: Utterance, sentence: str, announcement: bool = False
    ) -> tuple[np.ndarray, int] | None:
        """Synthesize one sentence and queue it, returning its audio; one bad sentence does not
        cost the rest."""
        try:
            with self._synth_lock:
                clean, rate = self._speak(utt, sentence, announcement)
            # The reply clip klepsydra keeps is the unscaled one, so a replay follows the volume
            # at replay time.
            samples = apply_volume(clean, self._volume())
            wav = self._audio_dir / slot_name(next(self._slots))
            seconds = write_wav(wav, samples, rate)
        except Exception:
            failed("clip.synth_failed", f"could not synthesize {len(sentence)} chars", utt)
            return None
        levels: list[float] = []
        if self._signal is not None:
            try:
                levels = envelope(samples, rate)
            except Exception as exc:  # the clip still plays, without a wave
                log.debug("could not compute the envelope: %s", exc)
        self._play_q.put(_Clip(utt, wav, seconds, announcement, levels, sentence))
        return clean, rate

    def _speak(self, utt: Utterance, sentence: str, announcement: bool) -> tuple[np.ndarray, int]:
        said = self._pronounce(sentence)
        if not announcement:
            return self._voice.synth(said, utt.voice)
        # The same few names come up again and again.
        key = (said, utt.voice)
        if key not in self._announcements:
            if len(self._announcements) >= ANNOUNCEMENTS:
                self._announcements.pop(next(iter(self._announcements)))
            self._announcements[key] = self._voice.synth(said, utt.voice)
        return self._announcements[key]

    def _play_loop(self) -> None:
        ducked = False
        while True:
            try:
                item = self._play_q.get(timeout=UNDUCK_AFTER if ducked else None)
            except queue.Empty:
                if self._quiet():
                    if self._signal is not None:
                        self._signal.clear()
                    self._safely(self._player.unduck)
                    ducked = False
                continue
            if item is None:
                break
            utt, wav, announcement = item.utt, item.wav, item.announcement
            if wav is None:
                with self._cond:
                    self._active.remove(utt)
                continue
            if utt.cancelled.is_set() or not self._due(utt, announcement):
                continue
            if not ducked:
                self._safely(self._player.duck)
                ducked = True
            if self._signal is not None:
                spec = utt.voice or getattr(self._voice, "voice", None)
                voice = spec.label() if isinstance(spec, VoiceSpec) else ""
                self._signal.start(utt, item.seconds, item.levels, voice, utt.terminal, utt.session)
            try:
                heard = self._player.play(wav, item.seconds, utt.cancelled)
            except Exception:
                failed("clip.play_failed", f"could not play {wav}", utt)
                heard = None
            if not heard and self._signal is not None:
                self._signal.clear(utt)  # cut off or failed; a finished clip's file just ages out
            if heard is None:
                continue
            if not announcement:
                self.spoken.append(item.sentence)  # heard, or cut off partway
            elif heard:
                with self._cond:
                    self._last_source = utt.source
                    utt.announced = True
                self.spoken.append(item.sentence)
        if ducked:
            self._safely(self._player.unduck)

    def _due(self, utt: Utterance, announcement: bool) -> bool:
        """Whether a clip plays now: a repo's name only when the last name heard was another's,
        and a line's first sentence is what makes it the line to say again."""
        with self._cond:
            if announcement:
                return utt.always_announce or utt.source != self._last_source
            if not utt.heard:
                utt.heard = True
                self._remember(utt)
        return True

    @staticmethod
    def _safely(step: Callable[[], None]) -> None:
        try:
            step()
        except Exception:
            applog.event(
                log,
                logging.ERROR,
                "audio.volume_failed",
                "could not change other apps' volume",
                exc_info=True,
            )


def failed(event: str, message: str, utt: Utterance) -> None:
    """Log the exception being handled, with whose line it cost. A `message` about
    the line gives its length, never its words."""
    facts = {"source": utt.source, "session_id": utt.session, "terminal": utt.terminal}
    applog.event(
        log,
        logging.ERROR,
        event,
        message,
        exc_info=True,
        kind=utt.kind,
        **{k: v for k, v in facts.items() if v},
    )


def _owned(utt: Utterance, session: str, terminal: str) -> bool:
    """Whether `utt` belongs to this session, or to this terminal under another session."""
    return utt.session == session or bool(terminal and utt.terminal == terminal)


def slot_name(i: int) -> str:
    return f"keryx-{i}.wav"


def slot_names() -> list[str]:
    return [slot_name(i) for i in range(RING)]
