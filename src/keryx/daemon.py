"""The long-lived process: keeps Kokoro loaded and serves requests on a Unix socket.

Requests are one JSON object per connection, answered with one JSON line:
`{"op": "say", "text", "kind", "session", "terminal", "source", "voice"}`,
`{"op": "render", "text", "path", "voice"}`,
`{"op": "prompt", "session", "terminal", "source", "voice", "warm"}`, `{"op": "stop"}`,
`{"op": "warm", "version", "session", "terminal", "source"}`, `{"op": "ping"}`,
`{"op": "again", "terminal", "session"}`, `{"op": "set_voice", "voice", "terminal", "session"}`,
`{"op": "quit"}`. `warm` and `ping` answer with the daemon's version; `again` answers whether
there was a line to say again; `set_voice` answers whether a terminal was pinned to the voice.
Only `stop` and `quit`, a newer keryx taking over, and a replay cut speech off; a `prompt` does not.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import http.client
import json
import logging
import os
import shutil
import socket
import stat
import threading
import time
from collections.abc import Callable
from pathlib import Path

from keryx import applog, older, version
from keryx.client import daemon_lock, read_all
from keryx.config import (
    LOG_BYTES,
    OLD_LOGS,
    Config,
    address_failure,
    cache_dir,
    log_dir,
    move_old_logs,
    own_mark,
    plain_address,
    socket_path,
)
from keryx.headroom import gpu_free_mb, low_memory, mem_available_mb, model_loaded
from keryx.history import ReplyHistory
from keryx.player import WindowsPlayer
from keryx.procs import process_id
from keryx.pronounce import Lexicon
from keryx.replies import ReplyClips, replies_dir
from keryx.speaker import Speaker, SpeechQueue, Utterance, slot_names
from keryx.speaking import SpeakingSignal, face_of, fleet_dir
from keryx.summarize import OllamaClient, ollama_keep_alive, spoken
from keryx.voice import KokoroVoice
from keryx.voices import SELECTABLE, VoiceBook, VoiceSpec, holder

log = logging.getLogger("keryx")

IDLE_EXIT_SECONDS = 4 * 3600
VERSION = version()


def log_path() -> Path:
    return log_dir() / "daemon.log"


def configure_logging(to_terminal: bool) -> None:
    """Log to the terminal in the foreground as plain lines, else to the bounded `daemon.log`
    as JSON lines. `applog.py` writes both; it also logs the start, the stop and a crash."""
    if not to_terminal:
        move_old_logs(("daemon.log", "daemon.log.1"))
    applog.setup(
        "keryx",
        VERSION,
        file=False if to_terminal else log_path(),
        stderr=to_terminal,
        max_bytes=LOG_BYTES,
        keep=OLD_LOGS,
    )
    # The phonemizer warns on every sentence it cannot place a stress mark in. Its own level
    # cannot be set: importing it, which happens when Kokoro loads, resets it to WARNING.
    logging.getLogger("phonemizer").addFilter(errors_only)


def errors_only(record: logging.LogRecord) -> bool:
    return record.levelno >= logging.ERROR


def handle(
    request: dict,
    speaker: SpeechQueue,
    warm: Callable[[], None] | None = None,
    status: Callable[[], dict] | None = None,
) -> dict:
    """`status` supplies extra fields for the ping reply."""
    op = request.get("op")
    if op == "ping":
        return {"ok": True, "pid": os.getpid(), "version": VERSION, **(status() if status else {})}
    if op == "quit":
        speaker.stop()
        return {"ok": True, "quit": True}
    if op == "stop":
        speaker.stop()
        return {"ok": True}
    if op == "prompt":
        # What is being said plays to its end, and what waits is still said.
        claim(request, speaker)
        # A prompt was just sent, so a reply is coming: load the summarizer meanwhile.
        if request.get("warm"):
            start_warming(warm)
        return {"ok": True}
    if op == "warm":
        # This process keeps the code it started with; a hook from an updated keryx
        # retires it so the next hook spawns the new code.
        # Only for a newer keryx: a session still running older hooks must not retire it.
        if request.get("version") and older(VERSION, request["version"]):
            speaker.stop()
            return {"ok": True, "quit": True, "version": VERSION}
        claim(request, speaker)
        start_warming(warm)
        return {"ok": True, "version": VERSION}
    if op == "again":
        who = holder(str(request.get("terminal") or ""), str(request.get("session") or ""))
        return {"ok": True, "replayed": speaker.again(who)}
    if op == "set_voice":
        try:
            spec = VoiceSpec.parse(request.get("voice"))
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        # `keryx voice` offers the rotation pool and the specialty voices; a blend or any other
        # voice is not a pick (the config `voice` is the escape hatch for an arbitrary Kokoro one).
        if spec.label() not in SELECTABLE:
            return {"ok": False, "error": f"not a selectable voice: {spec.label()!r}"}
        # And this Kokoro build must actually have it, so the CLI never persists a pick that would
        # fall back to the default on restart.
        if not speaker.knows(spec):
            return {"ok": False, "error": f"voice not available: {spec.label()!r}"}
        who = holder(str(request.get("terminal") or ""), str(request.get("session") or ""))
        return {"ok": True, "pinned": speaker.pin(who, spec.label())}
    if op == "say":
        text = str(request.get("text") or "")
        if not text.strip():
            return {"ok": False, "error": "empty text"}
        voice = None
        if request.get("terminal") or request.get("session"):
            voice = claim(request, speaker)
            # No voice book (distinct_voices off): the asked-for voice, if Kokoro has it.
            if voice is None and request.get("voice"):
                with contextlib.suppress(ValueError):
                    asked = VoiceSpec.parse(request["voice"])
                    voice = asked if speaker.knows(asked) else None
        elif request.get("voice"):
            try:
                voice = VoiceSpec.parse(request["voice"])
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if not speaker.knows(voice):
                return {"ok": False, "error": f"unknown voice {voice.label()!r}"}
        speaker.submit(
            Utterance(
                text=text,
                kind="notice" if request.get("kind") == "notice" else "reply",
                session=str(request.get("session") or ""),
                terminal=str(request.get("terminal") or ""),
                source=str(request.get("source") or ""),
                voice=voice,
            )
        )
        return {"ok": True}
    if op == "render":
        text = str(request.get("text") or "")
        path_str = str(request.get("path") or "")
        if not text.strip() or not path_str:
            return {"ok": False, "error": "empty text or path"}
        try:
            voice = VoiceSpec.parse(request["voice"]) if request.get("voice") else None
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if voice is not None and not speaker.knows(voice):
            return {"ok": False, "error": f"unknown voice {voice.label()!r}"}
        try:
            seconds = speaker.render(text, Path(path_str), voice)
            return {"ok": True, "seconds": seconds}
        except Exception as exc:
            applog.event(
                log,
                logging.ERROR,
                "clip.render_failed",
                f"could not render audio to {path_str}",
                exc_info=True,
                path=path_str,
            )
            return {"ok": False, "error": str(exc)}
    return {"ok": False, "error": f"unknown op {op!r}"}


def claim(request: dict, speaker: SpeechQueue) -> VoiceSpec | None:
    """Hold the requesting terminal's voice (its session's, outside a terminal); return it.

    klepsydra's face for the session decides first, so a `/clear` moves the voice with it."""
    session = str(request.get("session") or "")
    voice = request.get("voice")
    return speaker.claim(
        holder(str(request.get("terminal") or ""), session),
        str(request.get("source") or ""),
        voice=str(voice) if voice else None,
        face=face_of(fleet_dir(), session),
    )


def start_warming(warm: Callable[[], None] | None) -> None:
    if warm is not None:
        threading.Thread(target=warm, daemon=True).start()


def one_at_a_time(fn: Callable[[], None]) -> Callable[[], None]:
    """Skip a call while another is running; Ollama would only queue repeat loads."""
    running = threading.Lock()

    def once() -> None:
        if not running.acquire(blocking=False):
            return
        try:
            fn()
        finally:
            running.release()

    return once


def voices_path() -> Path:
    """Which voice each repo and terminal has. Two daemons writing one file would each lose the
    other's; one with a config folder of its own starts from what the shared file holds."""
    shared, own = cache_dir() / "voices.json", cache_dir() / f"voices{own_mark()}.json"
    if not own.exists():
        with contextlib.suppress(OSError):
            shutil.copy(shared, own)
    return own


def build_speaker(
    cfg: Config, state: dict | None = None
) -> tuple[Speaker, WindowsPlayer, Callable[[], None] | None]:
    """`state` receives `last_reply`, the path the latest reply took."""
    state = state if state is not None else {}
    client = (
        OllamaClient(cfg.model, cfg.ollama_host, keep_alive=cfg.keep_alive) if cfg.model else None
    )

    # Ollama lists a model in /api/ps only once it has loaded, and loading is what eats the
    # free memory, so a reply during keryx's own preload must not read that as low memory.
    warming = threading.Event()

    def gate() -> str | None:
        """Why not to load the model now; a model loaded or loading costs nothing more."""
        if cfg.min_free_ram_mb <= 0 and cfg.min_free_vram_mb <= 0:
            return None
        if warming.is_set() or model_loaded(cfg.ollama_host, cfg.model):
            return None
        return low_memory(
            cfg.min_free_ram_mb, cfg.min_free_vram_mb, mem_available_mb(), gpu_free_mb()
        )

    @one_at_a_time
    def warm() -> None:
        assert client is not None
        if reason := gate():
            applog.event(
                log,
                logging.INFO,
                "model.warm_skipped",
                f"not warming {cfg.model}: {reason}",
                model=cfg.model,
                reason=reason,
            )
            return
        warming.set()
        try:
            client.warm()
        except (OSError, http.client.HTTPException, ValueError) as exc:
            host, reason = address_failure(cfg.ollama_host, exc)
            applog.event(
                log,
                logging.WARNING,
                "model.warm_failed",
                f"could not warm {cfg.model} at {host}: {reason}",
                model=cfg.model,
                host=host,
                reason=reason,
            )
        finally:
            warming.clear()

    def shorten(text: str) -> str:
        started = time.monotonic()
        line, path = spoken(text, client, gate)
        state["last_reply"] = path
        seconds = time.monotonic() - started
        applog.event(
            log,
            logging.INFO,
            "reply.shortened",
            f"shortened {len(text)} chars to {len(line)} ({path}) in {seconds:.2f}s",
            chars=len(text),
            path=path,
            duration_ms=round(seconds * 1000, 3),
        )
        return line

    player = WindowsPlayer(
        audio_dir=Path(cfg.audio_dir),
        # The default folder, whatever this daemon's own: one that notes volumes apart from the
        # others would save what another has lowered as the volume to go back to.
        duck_dir=Path(Config.audio_dir),
        duck_apps=tuple(cfg.duck_apps),
        duck_ratio=cfg.duck_ratio,
    )
    voice = KokoroVoice(cfg.voice, cfg.speed, cfg.loudness)
    # `voice.voice` is the configured voice, or the fallback when it is not a real Kokoro voice;
    # `voice.has` drops any rotation voice the current Kokoro lacks, so neither the default voice
    # nor a handed-out one can be a voice synthesis would reject.
    book = (
        VoiceBook(
            voices_path(),
            voice.voice.names[0],
            available=voice.has,
            reserved=cfg.reserved_voices,
        )
        if cfg.distinct_voices
        else None
    )
    fleet = fleet_dir()
    signal = SpeakingSignal(fleet, cfg.speaking_signal)
    replies = ReplyClips(replies_dir(fleet), cfg.reply_clips)
    limit = cfg.reply_history_mb * 1_000_000 if cfg.reply_clips else 0
    history = ReplyHistory(replies_dir(fleet), limit)
    speaker = Speaker(
        shorten,
        voice,
        player,
        Path(cfg.audio_dir),
        book,
        Lexicon(),
        signal,
        replies,
        history=history,
    )
    return speaker, player, warm if client and ollama_keep_alive(cfg.keep_alive) != 0 else None


def serve(
    cfg: Config,
    sock_path: Path | None = None,
    speaker: SpeechQueue | None = None,
    warm: Callable[[], None] | None = None,
    idle_exit: float = IDLE_EXIT_SECONDS,
    poll: float = 60.0,
) -> bool:
    """Serve until idle or told to quit; False if another daemon holds the lock."""
    sock_path = sock_path or socket_path()
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    # One daemon per socket. Without this, a second daemon would unlink the socket and
    # take it over, leaving the first one running where nobody can reach it.
    # "a+", since "w" would empty the running daemon's before finding it locked.
    lock = open(daemon_lock(sock_path), "a+")  # noqa: SIM115 - held for the lifetime
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        applog.event(
            log,
            logging.INFO,
            "daemon.already_running",
            f"another daemon already owns {sock_path}",
            socket=sock_path,
        )
        lock.close()
        return False
    # Who holds it, for a client that waits for this process to be gone.
    lock.truncate(0)
    lock.write(process_id(os.getpid()))
    lock.flush()
    try:
        _serve_locked(cfg, sock_path, speaker, warm, idle_exit, poll)
    finally:
        lock.close()
    return True


def _serve_locked(
    cfg: Config,
    sock_path: Path,
    speaker: SpeechQueue | None,
    warm: Callable[[], None] | None,
    idle_exit: float,
    poll: float,
) -> None:
    with contextlib.suppress(FileNotFoundError):
        sock_path.unlink()
    player = audio = None
    state: dict = {}
    if speaker is None:
        audio = claim_audio_dir(Path(cfg.audio_dir))
        if audio is not None:
            remove_slots(Path(cfg.audio_dir))  # left by a daemon that was killed
        speaker, player, warm = build_speaker(cfg, state)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    os.chmod(sock_path, 0o600)
    server.listen(16)
    server.settimeout(poll)
    applog.event(
        log,
        logging.INFO,
        "daemon.listening",
        f"listening on {sock_path} (voice={cfg.voice}, model={cfg.model})",
        socket=sock_path,
        voice=cfg.voice,
        model=cfg.model,
    )
    last_activity = time.monotonic()

    def status() -> dict:
        # The model and address this daemon uses, whatever the file says since.
        used = plain_address(cfg.ollama_host) if cfg.model else None
        return {"last_reply": state.get("last_reply"), "model": cfg.model, "ollama_host": used}

    try:
        # `keryx off` saves the setting, then sends quit. Saved before this check (even while
        # the voice loaded, with no socket to quit): exit here. Saved after it: the quit finds
        # this socket listening.
        if not Config.load(env=False).enabled:
            applog.event(log, logging.INFO, "daemon.off", "turned off while starting, exiting")
            return
        while True:
            try:
                conn, _ = server.accept()
            except TimeoutError:
                if speaker.idle() and time.monotonic() - last_activity > idle_exit:
                    applog.event(
                        log,
                        logging.INFO,
                        "daemon.idle",
                        f"idle for {idle_exit:.0f}s, exiting",
                        limit_s=idle_exit,
                    )
                    return
                continue
            last_activity = began = time.monotonic()
            with conn:
                conn.settimeout(5)
                request: object = None
                try:
                    request = current(json.loads(read_all(conn)))
                    reply = (
                        handle(request, speaker, warm, status)
                        if isinstance(request, dict)
                        else {"ok": False}
                    )
                except (json.JSONDecodeError, OSError) as exc:
                    reply = {"ok": False, "error": str(exc)}
                except Exception as exc:
                    # One bad request must not take speech down for every session.
                    applog.event(
                        log,
                        logging.ERROR,
                        "request.failed",
                        f"could not handle {request_summary(request)}",
                        exc_info=True,
                        **request_facts(request),
                    )
                    reply = {"ok": False, "error": str(exc)}
                applog.event(
                    log,
                    logging.INFO if reply.get("ok") else logging.WARNING,
                    "request.handled",
                    f"{request_summary(request)} -> {reply}",
                    **request_facts(request),
                    outcome="success" if reply.get("ok") else "failure",
                    **({"error": reply["error"]} if "error" in reply else {}),
                    duration_ms=round((time.monotonic() - began) * 1000, 3),
                )
                with contextlib.suppress(OSError):
                    conn.sendall((json.dumps(reply) + "\n").encode())
            if reply.get("quit"):
                applog.event(log, logging.INFO, "daemon.quit", "quit requested")
                return
    finally:
        server.close()
        with contextlib.suppress(FileNotFoundError):
            sock_path.unlink()
        speaker.stop()
        speaker.close()
        if player is not None:
            player.close()
        if audio is not None:
            remove_slots(Path(cfg.audio_dir))
            audio.close()


def claim_audio_dir(audio_dir: Path) -> socket.socket | None:
    """Hold `audio_dir` for this daemon's life; None while another daemon has it.

    The daemon's lock is one per cache folder, so a daemon with another XDG_CACHE_HOME can be
    playing the same slots. An abstract socket name (Linux, unix(7)) goes with its process,
    however that ends, and leaves no file behind."""
    # Windows drives ignore case, so one folder may be spelled two ways.
    folder = os.fsencode(str(audio_dir.resolve()).casefold())
    held = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        held.bind(b"\0keryx-audio-" + hashlib.sha256(folder).hexdigest().encode())
    except OSError:
        held.close()
        return None
    return held


def remove_slots(audio_dir: Path) -> None:
    """Delete keryx's own slot files, for the daemon that has claimed `audio_dir`.

    Only regular files with a slot's name, and only when no part of `audio_dir` is a link: the
    opened folder's own path must be the one asked for. Everything is then done through that
    folder, so one swapped for a link meanwhile changes nothing."""
    try:
        folder = os.open(audio_dir, os.O_PATH | os.O_DIRECTORY)
    except OSError:
        return  # not there: nothing was left
    try:
        if os.readlink(f"/proc/self/fd/{folder}") != str(audio_dir):
            return
        for name in slot_names():
            with contextlib.suppress(OSError):
                if stat.S_ISREG(os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode):
                    os.unlink(name, dir_fd=folder)
    finally:
        os.close(folder)


def current(request: object) -> object:
    """`request` as this version's hooks send it. Hooks of 0.14.0 and older, still in use by
    sessions that started before an update, send a prompt as a `stop` that names its session;
    `keryx stop` names nothing."""
    if isinstance(request, dict) and request.get("op") == "stop" and "session" in request:
        return {**request, "op": "prompt"}
    return request


def request_summary(request: object) -> str:
    if not isinstance(request, dict):
        return "bad request"
    text = str(request.get("text") or "")
    summary = f"{request.get('op')} {request.get('source', '')} {len(text)} chars".strip()
    # The Claude Code session id ties this line to the hook call that sent it.
    session = request.get("session")
    return f"{summary} session={session}" if session else summary


def request_facts(request: object) -> dict[str, object]:
    """The same as fields, for a reader that filters by them; the text itself is not logged."""
    if not isinstance(request, dict):
        return {}
    facts: dict[str, object] = {"op": request.get("op")}
    if request.get("text"):
        facts["chars"] = len(str(request["text"]))
    facts.update((k, request[k]) for k in ("source", "terminal") if request.get(k))
    if request.get("session"):
        facts["session_id"] = request["session"]
    return facts
