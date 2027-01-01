"""User settings in `$XDG_CONFIG_HOME/keryx/config.json`; a session may override its own few."""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import logging
import math
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

log = logging.getLogger("keryx")

# Go's duration units, which Ollama's `keep_alive` uses, in seconds.
_UNITS = {
    "ns": 1e-9,
    "us": 1e-6,
    "µs": 1e-6,
    "μs": 1e-6,
    "ms": 1e-3,
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
}
_DURATION_PART = re.compile(r"(\d+(?:\.\d*)?|\.\d+)(ns|us|µs|μs|ms|s|m|h)")


def _xdg(name: str, usual: str) -> Path:
    """A base folder; a relative path is ignored, as the XDG specification says to. It would name
    one folder for a hook in a project and another for the daemon."""
    value = os.environ.get(name, "")
    return Path(value) if os.path.isabs(value) else Path.home() / usual


def config_dir() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "keryx"


def own_mark() -> str:
    """Empty with the usual config folder, else a mark for the names of what a daemon has to itself.

    One daemon speaks for every session that shares its settings, so sessions with another config
    folder get another daemon: one's file must not decide where the other's replies go."""
    here, usual = (os.path.realpath(p) for p in (config_dir(), Path.home() / ".config" / "keryx"))
    return "" if here == usual else "-" + hashlib.sha256(os.fsencode(here)).hexdigest()[:12]


def cache_dir() -> Path:
    return _xdg("XDG_CACHE_HOME", ".cache") / "keryx"


def log_dir() -> Path:
    """Where the daemon's logs live: XDG state data, not cache, so clearing a cache keeps them."""
    return _xdg("XDG_STATE_HOME", ".local/state") / "keryx" / "log"


# The daemon log's bounds, for the daemon and for a hook that has to say why it is silent.
LOG_BYTES = 1_000_000  # per file
OLD_LOGS = 5  # files kept beside the current one


def move_old_logs(names: tuple[str, ...]) -> None:
    """Bring logs over from the cache folder earlier versions used. A file already in the new
    folder is never replaced; the old one then stays where it is."""
    try:
        log_dir().mkdir(parents=True, exist_ok=True)
    except OSError as exc:  # speech without a log beats silence; `keryx status` says so
        log.warning("cannot make the log folder: %s", exc)
        return
    for name in names:
        old, new = cache_dir() / name, log_dir() / name
        if old.is_file() and not os.path.exists(new):  # Path.exists raises in a closed folder
            try:
                shutil.move(old, new)  # a rename, or a copy when the folders are on two drives
            except OSError as exc:
                log.warning("could not move %s to %s: %s", old, new, exc)


def socket_path() -> Path:
    return cache_dir() / f"keryx{own_mark()}.sock"


@dataclass
class Config:
    enabled: bool = True
    voice: str = "af_heart"
    # Give each terminal its own voice; `voice` is the first one handed out.
    distinct_voices: bool = True
    # Voices handed out only on request (KERYX_VOICE) or as klepsydra's face, such as
    # an orchestrator's.
    reserved_voices: list[str] = field(default_factory=list)
    # Only these sessions speak: session ids, or files (an absolute or ~ path) holding one id a
    # line, read at each hook event so a change applies at once. Empty: every session speaks.
    speak_only: list[str] = field(default_factory=list)
    speed: float = 1.0
    # Every sentence is brought to this integrated loudness (LUFS) before it plays.
    loudness: float = -16.0
    # User volume (0-100), applied on a -40 dB to 0 dB curve after loudness normalization; 0 mutes.
    volume: int = 100
    model: str = "gemma3:4b"
    ollama_host: str = "http://localhost:11434"
    # How long Ollama keeps the summarizer loaded after its last use; "0" unloads after every reply.
    keep_alive: str = "5m"
    # With the model not loaded and less than this free, replies are trimmed, not summarized;
    # 0 turns the check off. RAM: the model's 1.22 GB peak RSS plus earlyoom's 0.5 GB floor.
    min_free_ram_mb: int = 2048
    # GPU memory (MiB): loading gemma3:4b took 3.8 GB, plus margin.
    min_free_vram_mb: int = 4096
    # Apps (Windows process names) turned down to `duck_ratio` of their volume while speaking.
    duck_apps: list[str] = field(default_factory=lambda: ["Spotify"])
    duck_ratio: float = 0.25
    # Write speaking.json into klepsydra's fleet folder (when it exists) as each clip plays.
    speaking_signal: bool = True
    # Keep each session's latest reply as one WAV beside klepsydra's fleet folder (when it exists).
    reply_clips: bool = True
    # And every spoken reply as a small Opus file, up to this many MB of them; 0 keeps no new ones.
    reply_history_mb: int = 500
    # Spoken WAVs are written here because Windows can only play from its own drives.
    audio_dir: str = "/mnt/c/Windows/Temp/keryx"

    # Not a setting: what is wrong with the file this was loaded from, which turns speech off.
    problem = ""
    # Shown by `status` only when a fallback was needed. Speech stays on.
    voice_warning = ""

    @classmethod
    def load(cls, env: bool = True) -> Config:
        """Settings from the file, then, unless `env` is False, the ones this session's
        environment may set for itself (`PER_SESSION`). `KERYX_ENABLED` can only turn speech off.

        A file that is there but cannot be read, or that gives a setting a value of the wrong
        type, turns speech off, and `problem` says why. Only a missing file means the defaults."""
        raw, problem = _stored()
        # speak_only fails closed: a plain string is a list of one, and any other value
        # that is not a list of strings names nobody rather than letting every session speak.
        # So does a file that cannot be read.
        if isinstance(raw.get("speak_only"), str):
            raw["speak_only"] = [raw["speak_only"]]
        # JSON `0` or `300` (seconds) is as good as "0" or "300".
        if isinstance(raw.get("keep_alive"), int | float) and not isinstance(
            raw["keep_alive"], bool
        ):
            raw["keep_alive"] = str(raw["keep_alive"])
        # A volume of 50.0 (a slider's float) is as good as 50.
        volume = raw.get("volume")
        if isinstance(volume, float) and not math.isnan(volume):
            raw["volume"] = round(min(max(volume, -1.0), 101.0))  # an infinity clamps below
        defaults = cls()
        misfits = [
            f.name
            for f in fields(cls)
            if f.name in raw and not _fits(raw[f.name], getattr(defaults, f.name))
        ]
        cfg = cls(
            **{f.name: raw[f.name] for f in fields(cls) if f.name in raw and f.name not in misfits}
        )
        for name in PER_SESSION if env else ():
            value = os.environ.get(variable(name))
            if value is not None:
                wanted = from_text(value, type(getattr(defaults, name)))
                # `keryx off` is for every session, whatever one's environment says.
                setattr(cfg, name, cfg.enabled and wanted if name == "enabled" else wanted)
        if env and (unread := unread_settings()):
            log.warning(not_read(unread))
        # The catalogue reads the first two letters even for voices outside the stock list.
        if len(cfg.voice.strip()) < 2:
            cfg.voice = defaults.voice
            cfg.voice_warning = f"voice is too short, using {cfg.voice}"
        if keep_alive_seconds(cfg.keep_alive) is None:
            log.warning(
                "keep_alive %r is not seconds or a duration such as 10m; using %s",
                cfg.keep_alive,
                defaults.keep_alive,
            )
            cfg.keep_alive = defaults.keep_alive
        if not (0 <= cfg.volume <= 100):
            nearest = min(max(cfg.volume, 0), 100)
            log.warning("volume %r is outside 0 to 100; using %s", cfg.volume, nearest)
            cfg.volume = nearest
        slowest, fastest = SPEEDS
        if not (slowest <= cfg.speed <= fastest):
            nearest = min(max(cfg.speed, slowest), fastest)
            log.warning(
                "speed %r is outside %s to %s; using %s", cfg.speed, slowest, fastest, nearest
            )
            cfg.speed = nearest
        if misfits:
            wrong = (f'"{n}" is not {_KINDS[type(getattr(defaults, n))]}' for n in misfits)
            problem = f"{config_path()}: {', '.join(wrong)}"
        if problem:
            cfg.problem, cfg.enabled = problem, False
            if not raw or "speak_only" in misfits:
                cfg.speak_only = [SPEAK_ONLY_NOBODY]
            log.warning("speech is off: %s", problem)
        return cfg

    def save(self) -> None:
        write_raw(asdict(self))


def config_path() -> Path:
    return config_dir() / "config.json"


# A setting's type, as a message names it.
_KINDS = {
    bool: "true or false",
    int: "a whole number",
    float: "a number",
    str: "text",
    list: "a list of texts",
}

# The speeds Kokoro takes; it refuses every sentence at any other.
SPEEDS = (0.5, 2.0)

# The settings a session's environment may set, for that session alone: its hook reads them. The
# rest are the daemon's, and it has the environment of whichever session started it. One session
# must not decide where every session's replies go, what is kept of them or how they sound.
PER_SESSION = ("enabled", "voice", "speak_only")


def variable(name: str) -> str:
    """The environment variable named for a setting."""
    return f"KERYX_{name.upper()}"


def unread_settings() -> list[str]:
    """The settings this environment names that only `config.json` sets."""
    names = (f.name for f in fields(Config) if f.name not in PER_SESSION)
    return [n for n in names if variable(n) in os.environ]


def not_read(names: list[str]) -> str:
    """What to say of `unread_settings`: names only, since a value may hold a login."""
    verb = "is" if len(names) == 1 else "are"
    return (
        f"{', '.join(map(variable, names))} {verb} not read: one daemon speaks for every session,"
        " so config.json sets this"
    )


def plain_address(address: str) -> str:
    """The host and port of a server address, to show or to log: it may hold a login."""
    found = re.fullmatch(
        r"(?:https?://)?(?:[^/?#]*@)?([\w.-]+|\[[\da-fA-F:]+\])(:\d{1,5})?/*", address
    )
    return found[1] + (found[2] or "") if found else NOT_PLAIN


NOT_PLAIN = "an address that is not a plain host"


def address_failure(address: str, exc: Exception) -> tuple[str, str]:
    """The server and why it could not be asked, to show or to log. An address with a login, or one
    that cannot be read, loses the error's text as well, since that may quote it."""
    host = plain_address(address)
    return host, type(exc).__name__ if "@" in address or host == NOT_PLAIN else str(exc)


def _stored() -> tuple[dict, str]:
    """The file's JSON object, and why it cannot be read as one ("" when it can, or when there
    is no file)."""
    path = config_path()
    try:
        if not stat.S_ISREG(path.stat().st_mode):  # opening a pipe would wait for a writer
            return {}, f"{path} is not a regular file"
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        # A link to a file that is gone is not "no settings": it names some.
        return {}, f"{path} is a link to a file that is not there" if path.is_symlink() else ""
    except OSError as exc:
        return {}, f"{path} cannot be read: {exc.strerror}"
    except UnicodeDecodeError:
        return {}, f"{path} is not UTF-8 text"
    except RecursionError:
        return {}, f"{path} is nested too deep"
    except ValueError as exc:
        return {}, f"{path} is not valid JSON: {exc}"
    return (raw, "") if isinstance(raw, dict) else ({}, f"{path} is not a JSON object")


def read_raw() -> dict:
    """The file's JSON object; empty when it is missing or cannot be read as one."""
    return _stored()[0]


def write_raw(raw: dict) -> None:
    """Replace the file whole, so a reader (the speaker reads it before every clip) never sees
    it half written."""
    path = config_path().resolve()  # a symlinked config.json keeps its link
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with contextlib.suppress(OSError):
            os.fchmod(fd, path.stat().st_mode & 0o777)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(raw, indent=2) + "\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def volume_reader() -> Callable[[], int]:
    """A function returning the volume setting, which loads the config again only when the
    file has changed (so a bad value is not warned about again for every clip)."""
    key_seen: object = object()
    volume = Config().volume

    def read() -> int:
        nonlocal key_seen, volume
        try:
            st = config_path().stat()
            key: object = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            key = None
        if key != key_seen:
            key_seen, cfg = key, Config.load(env=False)
            if not cfg.problem:  # else speech ends; the rest of a line must not turn loud
                volume = cfg.volume
        return volume

    return read


def set_stored(**changes: object) -> None:
    """Write `changes` into the file, leaving its other keys, and the defaults, as they are.

    A file that cannot be read as an object is kept as `config.json.bad` first, or as
    `config.json.bad.1` and so on when there is one already. It may have turned speech off or
    named who speaks, so the new one keeps speech off unless told otherwise.
    """
    path = config_path()
    raw, problem = _stored()
    if problem:
        raw, kept = {"enabled": False}, "nothing in it to keep"
        with contextlib.suppress(OSError):
            if path.stat().st_size:
                names = itertools.chain([".bad"], (f".bad.{n}" for n in itertools.count(1)))
                free = (path.with_name(path.name + end) for end in names)
                aside = next(p for p in free if not os.path.lexists(p))
                path.replace(aside)
                kept = f"the old one is {aside.name}"
        log.warning(
            "%s; wrote a new one with speech %s and every other setting, speak_only too, back"
            " at its default (%s)",
            problem,
            "on" if changes.get("enabled") else "off",
            kept,
        )
    write_raw({**raw, **changes})


def keep_alive_seconds(value: str) -> float | None:
    """`value` (seconds, or a Go duration such as `1h30m`) in seconds; None when it is neither."""
    text = value.strip()
    try:
        seconds = float(text)
    except ValueError:
        sign = -1.0 if text.startswith("-") else 1.0
        body = text[1:] if text[:1] in "+-" else text
        parts = _DURATION_PART.findall(body)
        if not body or "".join(n + u for n, u in parts) != body:
            return None
        seconds = sign * sum(float(n) * _UNITS[u] for n, u in parts)
    return seconds if math.isfinite(seconds) else None


def _fits(value: object, default: object) -> bool:
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, float):
        # Not NaN, an infinity or a whole number too large for a float.
        number = isinstance(value, int | float) and not isinstance(value, bool)
        return number and abs(value) <= sys.float_info.max
    if isinstance(default, list):
        return isinstance(value, list) and all(isinstance(v, str) for v in value)
    if isinstance(default, int):
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, type(default))


def from_text(value: str, kind: type) -> object:
    """An environment value as a setting's type; ValueError when it is not one."""
    if kind is bool:
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if kind is list:
        return [part.strip() for part in value.split(",") if part.strip()]
    if kind is float and not math.isfinite(float(value)):
        raise ValueError(value)  # the file refuses it too
    return kind(value)


# A speak_only file larger than this names nobody: the hook reads it on every event.
SPEAK_ONLY_FILE_MAX = 64 * 1024
# What a malformed speak_only becomes: an entry no session id can equal.
SPEAK_ONLY_NOBODY = "(malformed speak_only: nobody speaks)"


def speak_only_ids(path: str) -> list[str]:
    """The session ids in a speak_only file: one a line, anything after a `#` a comment,
    blank lines skipped. Anything but a readable regular file of at most SPEAK_ONLY_FILE_MAX
    bytes names nobody."""
    file = Path(path).expanduser()
    try:
        if not file.is_file():
            return []
        with file.open("rb") as f:
            data = f.read(SPEAK_ONLY_FILE_MAX + 1)  # bounded even if the file grows meanwhile
        if len(data) > SPEAK_ONLY_FILE_MAX:
            return []
        lines = data.decode().splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    ids = (line.split("#", 1)[0].strip() for line in lines)
    return [i for i in ids if i]


def may_speak(cfg: Config, session: str) -> bool:
    """Whether hook events from `session` may reach the daemon under `speak_only`: every session
    when it is empty; else one it names, or one listed in a file it names. A file that cannot be
    read names nobody, so a missing file keeps every session quiet rather than all speaking."""
    if not cfg.speak_only:
        return True
    if not session:
        return False
    for entry in cfg.speak_only:
        if entry.startswith(("/", "~")):
            if session in speak_only_ids(entry):
                return True
        elif entry == session:
            return True
    return False
