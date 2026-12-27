"""Kokoro-82M through ONNX Runtime: CUDA when its runtime wheels are installed, else CPU."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import subprocess
import traceback
from collections.abc import Callable, Container
from pathlib import Path
from typing import Protocol

import numpy as np
import soundfile as sf

from keryx import applog
from keryx.config import cache_dir
from keryx.loudness import TARGET_LUFS, normalize
from keryx.pronounce import PHONEMES_CLOSE, PHONEMES_OPEN
from keryx.voices import POOL, VoiceSpec

log = logging.getLogger("keryx")


def no_details(record: logging.LogRecord) -> bool:
    return record.levelno >= logging.WARNING


# Kokoro's debug lines hold each sentence as phonemes, and it takes its level from LOG_LEVEL, which
# a session may have set for a program of its own.
logging.getLogger("kokoro_onnx").addFilter(no_details)

RELEASE = "model-files-v1.0"
REPO = "thewh1teagle/kokoro-onnx"
MODEL = "kokoro-v1.0.onnx"
VOICES = "voices-v1.0.bin"
# SHA-256 of the release files; a download that differs is discarded.
CHECKSUMS = {
    MODEL: "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5",
    VOICES: "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
}
STYLE_CACHE = 64  # blends kept; each is about 0.5 MB
_SPLICE = re.compile(f"{PHONEMES_OPEN}([^{PHONEMES_CLOSE}]*){PHONEMES_CLOSE}")
# Closing and opening marks rejoin the word they belong to. ASCII quotes open and close
# alike, so they are left as they are.
_SPACE_BEFORE_MARK = re.compile(r"\s+([.,!?;:)\]}\u201d\u2019])")
_SPACE_AFTER_OPEN = re.compile(r"([(\[{\u201c\u2018])\s+")
_POSSESSIVE = re.compile(r"^['\u2019]s\b")
_SIBILANTS = ("s", "z", "ʃ", "ʒ", "tʃ", "dʒ")
_VOICELESS = ("p", "t", "k", "f", "θ", "x", "ç")


def possessive(ipa: str) -> str:
    """The 's ending English gives a word ending in `ipa`: "iz", s or z."""
    end = ipa.rstrip("ˈˌː")
    if end.endswith(_SIBILANTS):
        return "\u026az"  # the vowel of "kit", then z
    return "s" if end.endswith(_VOICELESS) else "z"


def splice(text: str, phonemize) -> str | None:
    """`text` as phonemes, with each marked word's phonemes kept as given; None when
    nothing is marked, so plain text keeps Kokoro's own path."""
    parts = _SPLICE.split(text)
    if len(parts) == 1:
        return None
    # split() alternates text and captured phonemes: even indexes are text. A possessive
    # 's after a marked word joins it.
    for i in range(1, len(parts), 2):
        if i + 1 < len(parts) and _POSSESSIVE.match(parts[i + 1]):
            parts[i] += possessive(parts[i])
            parts[i + 1] = parts[i + 1][2:]
    out = [phonemize(p) if i % 2 == 0 else p for i, p in enumerate(parts) if p.strip()]
    joined = " ".join(o.strip() for o in out)
    return _SPACE_AFTER_OPEN.sub(r"\1", _SPACE_BEFORE_MARK.sub(r"\1", joined))


def model_dir() -> Path:
    return cache_dir() / "models"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_models() -> Path:
    """Fetch the model files once, ~350 MB, keeping only a download that matches its hash."""
    d = model_dir()
    d.mkdir(parents=True, exist_ok=True)
    for name in (MODEL, VOICES):
        if not (d / name).exists():
            url = f"https://github.com/{REPO}/releases/download/{RELEASE}/{name}"
            curl = ["curl", "-fsSL", "--connect-timeout", "20", "--max-time", "900"]
            part = d / f"{name}.part"
            subprocess.run([*curl, "-o", str(part), url], check=True)
            if sha256(part) != CHECKSUMS[name]:
                part.unlink()
                raise RuntimeError(f"{name} downloaded from {url} does not match its checksum")
            part.rename(d / name)
    return d


# Kokoro on CUDA, GPU memory over idle: 569 MiB idle and 1366 MiB peak with this and
# ShrinkingSession, against 1178 MiB idle by default (2026-10-21). No gpu_mem_limit is set:
# one below the peak fails mid-sentence, where the CPU fallback cannot catch it.
CUDA_OPTIONS = {"arena_extend_strategy": "kSameAsRequested"}


class ShrinkingSession:
    """Wraps an ORT session to return the CUDA arena's unused memory after each run, so an
    idle Kokoro holds about its weights."""

    def __init__(self, session, ort):
        self._session = session
        self._run_options = ort.RunOptions()
        self._run_options.add_run_config_entry("memory.enable_memory_arena_shrinkage", "gpu:0")

    def __getattr__(self, name):
        return getattr(self._session, name)

    def run(self, output_names, input_feed, run_options=None):
        # Once ORT has moved a failed session to the CPU, the gpu:0 entry would fail every run.
        on_cuda = "CUDAExecutionProvider" in self._session.get_providers()
        return self._session.run(output_names, input_feed, self._run_options if on_cuda else None)


def for_kokoro(session, ort, provider: str):
    """The session Kokoro runs on: shrinking on CUDA, as-is on the CPU (which has no gpu arena)."""
    return ShrinkingSession(session, ort) if provider == "CUDAExecutionProvider" else session


def open_session(ort, model: Path):
    """An ONNX Runtime session on CUDA when it works, else on the CPU.

    CUDA can be listed and still fail to start, as when cuDNN will not load.
    """
    try:
        # Loads the pip-installed CUDA/cuDNN libraries; without them only CPU remains.
        ort.preload_dlls()
    except Exception as exc:
        applog.event(
            log,
            logging.WARNING,
            "voice.cuda_preload_failed",
            f"could not preload the CUDA libraries: {exc}",
            reason=str(exc),
        )
    ort.set_default_logger_severity(3)
    options = ort.SessionOptions()
    options.log_severity_level = 3  # the CUDA provider warns about memcpy nodes on load
    available = ort.get_available_providers()
    wanted = {"CUDAExecutionProvider": ("CUDAExecutionProvider", CUDA_OPTIONS)}
    providers = [
        wanted.get(p, p)
        for p in ("CUDAExecutionProvider", "CPUExecutionProvider")
        if p in available
    ]
    try:
        return ort.InferenceSession(str(model), options, providers=providers)
    except Exception as exc:
        if providers == ["CPUExecutionProvider"]:
            raise
        applog.event(
            log,
            logging.WARNING,
            "voice.cuda_failed",
            f"could not start on CUDA ({exc}); using the CPU",
            reason=str(exc),
        )
        return ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])


def default_voice(requested: str, available: Container[str]) -> str:
    """The configured voice if Kokoro can synthesize it, else the pool's lead. A config `voice`
    that is a typo, or a voice since removed from Kokoro, falls back instead of failing the
    default-synth path with a KeyError."""
    return requested if requested in available else POOL[0]


class KokoroVoice:
    def __init__(self, voice: str, speed: float, loudness: float = TARGET_LUFS):
        import onnxruntime as ort
        from kokoro_onnx import Kokoro

        d = ensure_models()
        session = open_session(ort, d / MODEL)
        self.provider = session.get_providers()[0]
        applog.event(
            log, logging.INFO, "voice.loaded", f"kokoro on {self.provider}", provider=self.provider
        )
        self._kokoro = Kokoro.from_session(for_kokoro(session, ort, self.provider), str(d / VOICES))
        chosen = default_voice(voice, self._kokoro.voices)
        if chosen != voice:
            applog.event(
                log,
                logging.WARNING,
                "voice.unavailable",
                f"voice {voice!r} is not available; using {chosen}",
                asked=voice,
                used=chosen,
            )
        self.voice = VoiceSpec((chosen,))
        self.speed = speed
        self.loudness = loudness
        self._styles: dict[VoiceSpec, np.ndarray] = {}

    def has(self, spec: VoiceSpec) -> bool:
        return all(name in self._kokoro.voices for name in spec.names)

    def style(self, spec: VoiceSpec) -> np.ndarray:
        """A voice's style vectors; a blend is the weighted mean of its voices'."""
        if spec not in self._styles:
            # Scaled by the largest weight first, so huge weights cannot overflow to NaN.
            top = max(spec.weights)
            weights = [w / top for w in spec.weights]
            total = sum(weights)
            parts = [
                (w / total) * self._kokoro.get_voice_style(n).astype(np.float64)
                for n, w in zip(spec.names, weights, strict=True)
            ]
            if len(self._styles) >= STYLE_CACHE:
                self._styles.pop(next(iter(self._styles)))
            self._styles[spec] = sum(parts).astype(np.float32)
        return self._styles[spec]

    def synth(self, text: str, voice: VoiceSpec | None = None) -> tuple[np.ndarray, int]:
        spec = voice or self.voice
        spliced = splice(text, lambda part: self._kokoro.tokenizer.phonemize(part, spec.lang))
        style = self.style(spec)
        try:
            samples, rate = self._kokoro.create(
                text if spliced is None else spliced,
                voice=style,
                speed=self.speed,
                lang=spec.lang,
                is_phonemes=spliced is not None,
            )
        except ValueError as exc:
            # Its message can quote the words it could not say, and the log keeps a message and
            # what it was raised from; only its type and place are safe to pass on.
            *_, (frame, line) = traceback.walk_tb(exc.__traceback__)
            place = "/".join(Path(frame.f_code.co_filename).parts[-2:])
            raise ValueError(
                f"Kokoro refused {len(text)} chars at speed {self.speed:g}: "
                f"{type(exc).__name__} at {place}:{line}"
            ) from None
        # Kokoro's voices range from -19 to -23 LUFS; level them, loud enough for over music.
        return normalize(samples, rate, self.loudness), rate


def write_wav(path: Path, samples: np.ndarray, rate: int) -> float:
    """Write 16-bit PCM (what MCI's waveaudio plays) and return its length in seconds."""
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(path, samples, rate, subtype="PCM_16")
    return len(samples) / rate


class VoiceEngine(Protocol):
    def synth(self, text: str, voice: VoiceSpec | None = None) -> tuple[np.ndarray, int]: ...


def render_wav(
    text: str,
    path: Path,
    voice: VoiceSpec,
    voice_engine: VoiceEngine,
    pronounce: Callable[[str], str] | None = None,
    gap_seconds: float = 0.25,
) -> float:
    """Synthesize `text` into a single WAV file at `path`, applying `pronounce` to each sentence.

    Sentences are separated by `gap_seconds` of silence. The file is written atomically.
    On synthesis or write failure, no file is written and any temp file is removed.
    Returns the total duration in seconds.
    """
    from keryx.text import split_sentences

    sentences = split_sentences(text)
    if not sentences:
        raise ValueError("empty text")

    clean = pronounce or (lambda s: s)
    parts: list[np.ndarray] = []
    sample_rate: int | None = None

    for sentence in sentences:
        said = clean(sentence)
        samples, rate = voice_engine.synth(said, voice)
        if sample_rate is None:
            sample_rate = rate
        parts.append(np.asarray(samples, dtype=np.float32))

    if not parts or sample_rate is None:
        raise ValueError("no audio synthesized")

    if len(parts) > 1 and gap_seconds > 0:
        gap = np.zeros(round(sample_rate * gap_seconds), dtype=np.float32)
        interleaved: list[np.ndarray] = []
        for part in parts:
            if interleaved:
                interleaved.append(gap)
            interleaved.append(part)
        audio = np.concatenate(interleaved)
    else:
        audio = np.concatenate(parts)

    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".tmp-{os.getpid()}-{target.name}")
    try:
        duration = write_wav(tmp, audio, sample_rate)
        tmp.replace(target)
        return duration
    except Exception:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        raise
