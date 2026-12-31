"""keryx: give Claude Code a voice.

keryx hook             read a Claude Code hook payload on stdin
keryx replay-hook      the same for the synchronous "say that again" prompt hook
keryx on | off         turn speech on or off
keryx speak-only [ID|FILE ...] | --everyone   let only these sessions speak (none: show the list)
keryx reserve [VOICE ...] | --none   only on request or as a face (none: show them)
keryx status           show settings, daemon state and setup checks; exit 1 if one is missing
keryx say [--out FILE] [--voice NAME] [TEXT]   speak TEXT or write to FILE (-: stdin)
keryx again            say this terminal's last line again
keryx pronounce [WORD [SAYING]]   list, forget (WORD only) or set how to say WORD; /ipa/ = phonemes
keryx voice [NAME]     preview the voices and pick one, or set the one named (name or number)
keryx voices [N]       say a line in each of the first N voices in the catalogue
keryx volume [0-100]   show or set the speech volume (0 to 100)
keryx stop             cut off current speech
keryx daemon           run the speech daemon in the foreground
"""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from keryx import client
from keryx.config import (
    LOG_BYTES,
    OLD_LOGS,
    Config,
    config_path,
    log_dir,
    may_speak,
    own_mark,
    plain_address,
    set_stored,
)

if TYPE_CHECKING:
    # Only for annotations (`from __future__ import annotations` keeps them unevaluated), so the
    # latency-sensitive hook path never imports voices.py; the runtime use is lazy in `_set_voice`.
    from keryx.voices import VoiceSpec

COMMANDS = (
    "hook",
    "replay-hook",
    "on",
    "off",
    "speak-only",
    "reserve",
    "status",
    "say",
    "again",
    "pronounce",
    "voice",
    "voices",
    "volume",
    "stop",
    "daemon",
)


def _reconcile() -> bool:
    """Ping the daemon with our version, retiring one from an older keryx; spawns one if none
    runs. False (with a message) if none answers. Needed before any op a stale daemon would
    mishandle: `say` with an explicit voice, and `set_voice`, which an old daemon lacks."""
    from keryx import version

    try:
        client.current({"op": "ping", "version": version()})
        return True
    except (OSError, ValueError) as exc:
        print(f"the keryx daemon did not answer: {exc}", file=sys.stderr)
        return False


def _refused(cfg: Config) -> str:
    """Why a command that speaks does nothing while speech is off."""
    return f"keryx is off: {cfg.problem}" if cfg.problem else "keryx is off; `keryx on` first"


def _store(**changes: object) -> bool:
    """Save settings; False, having said why, when the file cannot be written."""
    try:
        set_stored(**changes)
        return True
    except OSError as exc:
        print(f"keryx: could not write {config_path()}: {exc.strerror}", file=sys.stderr)
        return False


def _log_problem(problem: str, hook: bool = False) -> None:
    """Say in the daemon's log why nothing is spoken. A hook writes there itself: nobody sees
    its own output, and no daemon may be running to say it."""
    from keryx import applog, version

    if hook:
        file = log_dir() / "daemon.log"
        applog.setup(
            "keryx", version(), file=file, stderr=False, max_bytes=LOG_BYTES, keep=OLD_LOGS
        )
    message = f"speech is off: {problem}"
    applog.event(logging.getLogger("keryx"), logging.WARNING, "config.invalid", message)


def _play(specs: list[VoiceSpec], line: Callable[[int, VoiceSpec], str]) -> None:
    """Say `line(n, spec)` in each spec's voice; print the daemon's error for any it refuses."""
    for n, spec in enumerate(specs, 1):
        request = {"op": "say", "kind": "notice", "text": line(n, spec), "voice": spec.label()}
        reply = client.send_or_spawn(request)
        if not reply.get("ok"):
            print(f"{spec.label()}: {reply.get('error')}", file=sys.stderr)


def _preview(specs: list[VoiceSpec]) -> bool:
    """List the voices on screen and say a sample line in each. False if no daemon answers."""
    if not _reconcile():
        return False
    for n, spec in enumerate(specs, 1):
        print(f"{n:2}. {spec.spoken()}")
    _play(specs, lambda n, spec: f"Voice {n}, {spec.spoken()}. This is how I read your replies.")
    return True


def _set_voice(cfg: Config, arg: str | None) -> int:
    """`keryx voice`: pick a voice by preview, or set the one named in `arg`."""
    from keryx.procs import terminal_id
    from keryx.voices import VoiceSpec, resolve, stock

    if not cfg.enabled:
        print(_refused(cfg), file=sys.stderr)
        return 1
    specs = stock(cfg.voice)
    choice = arg
    reconciled = False
    if choice is None:
        if not _preview(specs):  # reconciles, then plays each voice
            return 1
        reconciled = True
        if not sys.stdin.isatty():
            print("run `keryx voice <name or number>` to set one")
            return 0
        current = VoiceSpec((cfg.voice,)).spoken()
        try:
            choice = input(f"Pick a voice (number or name, Enter keeps {current}): ").strip()
        except EOFError:
            choice = ""
        if not choice:
            print("keeping the current voice")
            return 0
    label = resolve(choice, specs)
    if label is None:
        print(f"no voice matches {choice!r}; run `keryx voice` to hear them", file=sys.stderr)
        return 2
    if label in {resolve(r, specs) for r in cfg.reserved_voices}:
        print(
            f"{label} is reserved (keryx reserve): {RESERVED_RULE}",
            file=sys.stderr,
        )
        return 2
    # Retire a stale daemon (direct `keryx voice NAME` skips the preview that would have), so
    # it understands `set_voice` before config and daemon can diverge.
    if not reconciled and not _reconcile():
        return 1
    spoken = VoiceSpec.parse(label).spoken()
    terminal = terminal_id()
    try:
        reply = client.send_or_spawn({"op": "set_voice", "voice": label, "terminal": terminal})
    except (OSError, ValueError) as exc:
        print(f"the daemon did not answer, voice unchanged: {exc}", file=sys.stderr)
        return 1
    if not reply.get("ok"):
        print(f"{label}: {reply.get('error')}", file=sys.stderr)
        return 1
    # Persist only a voice the daemon accepted, so a refusal never leaves config pointing at one.
    if not _store(voice=label):
        return 1
    pinned = bool(reply.get("pinned"))
    # The voice is set; a failed confirmation line must not crash the command.
    line = f"Now speaking in {spoken}." if pinned else f"This is {spoken}."
    with contextlib.suppress(OSError, ValueError):
        client.send_or_spawn({"op": "say", "kind": "notice", "text": line, "voice": label})
    print(_voice_set(label, spoken, pinned, bool(terminal), cfg.distinct_voices))
    return 0


def _voice_set(label: str, spoken: str, pinned: bool, in_terminal: bool, distinct: bool) -> str:
    """Who speaks in the voice just set. A pin acts at once; the config `voice` acts on files at
    once and on the daemon when it restarts, where `pool()` never lets a specialty voice lead."""
    from keryx.voices import SPECIALTY

    if not distinct:
        here = "this terminal now, " if pinned else ""
        return f"voice set to {spoken}: {here}every terminal speaks in it once keryx restarts."
    if pinned:
        here = ": this terminal now."
    else:
        here = " for files `keryx say --out` writes; " + (
            # The daemon started with other settings: this voice reserved, or one voice for all.
            "this terminal has not changed. Run it again once keryx restarts."
            if in_terminal
            else "no terminal changes now. Run it inside Claude Code to change one."
        )
    if label in SPECIALTY:
        order = f"The pool voices are still handed out before {spoken}."
    else:
        order = (
            f"Once keryx restarts, {spoken} is the first voice handed out, "
            "unless another terminal or repo has it."
        )
    return f"voice set to {spoken}{here} {order} A repo keeps the voice it has."


def _speak_only(cfg: Config, targets: list[str]) -> int:
    """`keryx speak-only`: show, set or clear the sessions that may speak."""
    usage = "usage: keryx speak-only [ID|FILE ...] | --everyone"
    if not targets:
        print("\n".join(cfg.speak_only) if cfg.speak_only else "every session speaks")
        return 0
    if targets == ["--everyone"]:
        entries: list[str] = []
    elif any(t.startswith("-") or not t.strip() for t in targets):
        print(usage, file=sys.stderr)
        return 2
    else:
        entries = []
        for t in (t.strip() for t in targets):
            # A path (it has a / or names something here) is stored absolute, so the hook,
            # which runs in each session's own folder, finds it; anything else is an id.
            if "/" in t or Path(t).expanduser().exists():
                path = os.path.abspath(os.path.expanduser(t))
                if Path(path).is_dir():
                    print(
                        f"keryx speak-only: {path} is a folder, not a file of session ids",
                        file=sys.stderr,
                    )
                    return 2
                if not Path(path).is_file():
                    print(f"note: {path} is not a file yet; until it is, it names nobody")
                entries.append(path)
            else:
                entries.append(t)
    if not _store(speak_only=entries):
        return 1
    print("only these speak: " + ", ".join(entries) if entries else "every session speaks")
    if Config.load().speak_only != entries:
        print("note: KERYX_SPEAK_ONLY in the environment overrides this")
    return 0


# Who a reserved voice goes to, as `keryx reserve` and `keryx voice` both say it.
RESERVED_RULE = "a session gets one only with KERYX_VOICE or when klepsydra gave it that face"


def _reserve(cfg: Config, targets: list[str]) -> int:
    """`keryx reserve`: show, set or clear the voices handed out only on request or as a face."""
    usage = "usage: keryx reserve [VOICE ...] | --none"
    if not targets:
        print(", ".join(cfg.reserved_voices) if cfg.reserved_voices else "no voice is reserved")
        return 0
    if targets == ["--none"]:
        names: list[str] = []
    elif any(t.startswith("-") or not t.strip() for t in targets):
        print(usage, file=sys.stderr)
        return 2
    else:
        from keryx.voices import resolve, stock

        specs = stock(cfg.voice)
        names = []
        for t in targets:
            label = resolve(t, specs)
            if label is None:
                print(
                    f"keryx reserve: {t} is not a voice (keryx voice lists them)", file=sys.stderr
                )
                return 2
            if label not in names:
                names.append(label)
    if not _store(reserved_voices=names):
        return 1
    if names:
        print(f"reserved: {', '.join(names)}: {RESERVED_RULE}")
    else:
        print("no voice is reserved")
    print("note: the daemon reads this when it starts (keryx off, then keryx on)")
    return 0


def _volume(cfg: Config, targets: list[str]) -> int:
    """`keryx volume`: show or set speech volume (0 to 100)."""
    usage = "usage: keryx volume [0-100]"
    if not targets:
        print(cfg.volume)
        return 0
    if len(targets) != 1:
        print(usage, file=sys.stderr)
        return 2
    raw = targets[0].strip()
    level = int(raw) if raw.isascii() and raw.isdigit() else -1
    if not (0 <= level <= 100):
        print(f"keryx volume: {targets[0]!r} must be a whole number from 0 to 100", file=sys.stderr)
        return 2
    if not _store(volume=level):
        return 1
    print(f"volume: {level}")
    return 0


def _parse_say_args(args: list[str]) -> tuple[str | None, str | None, str]:
    """Parse say arguments: returns (out_file, voice_name, text)."""
    out_file: str | None = None
    voice_name: str | None = None
    positional: list[str] = []
    it = iter(args)
    for arg in it:
        if arg == "--out":
            try:
                out_file = next(it)
            except StopIteration:
                raise ValueError("missing argument for --out") from None
        elif arg.startswith("--out="):
            out_file = arg.partition("=")[2]
        elif arg == "--voice":
            try:
                voice_name = next(it)
            except StopIteration:
                raise ValueError("missing argument for --voice") from None
        elif arg.startswith("--voice="):
            voice_name = arg.partition("=")[2]
        elif arg == "--":
            positional.extend(it)
            break
        elif arg.startswith("-") and arg != "-":
            raise ValueError(f"unknown option: {arg}")
        else:
            positional.append(arg)

    if out_file is not None and not out_file.strip():
        raise ValueError("missing argument for --out")
    if voice_name is not None and not voice_name.strip():
        raise ValueError("missing argument for --voice")

    text = " ".join(positional)
    return out_file, voice_name, text


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    cmd = args[0] if args else "status"
    # The daemon speaks for every session, so none's environment sets anything for it.
    cfg = Config.load(env=cmd != "daemon")

    if cmd in ("hook", "replay-hook") and not cfg.enabled:
        if cfg.problem and cmd == "hook":
            _log_problem(cfg.problem, hook=True)
        return 0

    if cmd == "hook":
        from keryx import hook

        event = hook.parse(sys.stdin.read())
        # A session speak_only leaves out stops here: no summarizer call, no speech.
        if not may_speak(cfg, str(event.get("session_id", ""))):
            return 0

        # AGY has no separate prompt hook: its first PreInvocation (normalized to
        # UserPromptSubmit) can end the turn before the model is called
        # (terminationBehavior, antigravity.google/docs/hooks). The line said again is the answer;
        # an injected message would stay in the conversation.
        if (
            event.get("engine") == "agy"
            and event.get("hook_event_name") == "UserPromptSubmit"
            and hook.is_replay_event(event, hook.entrypoint())
        ):
            from keryx.procs import terminal_id

            who = {"terminal": terminal_id(), "session": event.get("session_id", "")}
            try:
                replayed = client.send({"op": "again", **who}).get("replayed")
            except (OSError, ValueError):
                replayed = False
            if replayed:
                print(json.dumps({"terminationBehavior": "terminate"}))
                return 0
            # The model answers: the full request, as replay-hook sends after no replay.
            with contextlib.suppress(OSError, ValueError):
                client.send_or_spawn(hook.prompt_request(event))
            return 0

        request = hook.request_for(event, hook.entrypoint())
        if request is None:
            return 0
        # Spawning on a prompt, not just a reply, loads the voice while Claude works.
        # No daemon to answer (turned off, or it failed to start): nothing to say.
        with contextlib.suppress(OSError, ValueError):  # ValueError: a truncated reply
            if request["op"] == "warm":
                client.current(request)
            else:
                client.send_or_spawn(request)
        return 0

    if cmd in ("on", "off"):
        # Only this key is written: neither env overrides nor defaults belong in the file.
        enabled = cmd == "on"
        saved = _store(enabled=enabled)
        if enabled and not saved:
            return 1
        ended = True
        if not enabled:
            # Off frees the GPU: the daemon exits (releasing Kokoro) and the model unloads.
            deadline = time.monotonic() + client.OFF_WAIT_SECONDS
            ended = client.quit_daemon(client.OFF_WAIT_SECONDS)
            if cfg.model:
                from http.client import HTTPException

                from keryx.summarize import OllamaClient

                left = max(1.0, deadline - time.monotonic())
                # ValueError, HTTPException: the settings name no address that can be asked.
                with contextlib.suppress(OSError, ValueError, HTTPException):
                    OllamaClient(cfg.model, cfg.ollama_host, load_timeout=left).unload()
        elif problem := Config.load().problem:
            print(f"keryx stays off: {problem}", file=sys.stderr)
            return 1
        else:
            with contextlib.suppress(OSError):
                client.send_or_spawn({"op": "warm"})
        if not ended:
            process = client.daemon_pid() or "(unknown)"
            print(
                "the daemon has not ended after"
                f" {client.OFF_WAIT_SECONDS:g} s and may still play what it holds. Run"
                f" `keryx off` again; if it stays, end process {process}.",
                file=sys.stderr,
            )
            return 1
        if not saved:
            print("the daemon has ended, but the next reply starts it again", file=sys.stderr)
            return 1
        print(f"keryx is {cmd}")
        if Config.load().enabled != enabled:
            print("note: KERYX_ENABLED in the environment overrides this")
        return 0

    if cmd == "speak-only":
        return _speak_only(cfg, args[1:])

    if cmd == "reserve":
        return _reserve(cfg, args[1:])

    if cmd == "status":
        from keryx import doctor

        try:
            daemon = client.send({"op": "ping"})
        except (OSError, ValueError):
            daemon = None
        if not daemon and not client.ended():
            daemon_state: object = "running, but not answering"
        else:
            daemon_state = daemon or (
                "starts with the next reply" if cfg.enabled else "not running"
            )
        shown = plain_address(cfg.ollama_host)  # the file's may hold a login
        state = {**vars(cfg), "ollama_host": shown, "daemon": daemon_state}
        print(json.dumps(state, indent=2))
        found = doctor.checks(cfg, daemon=daemon)
        print()
        print(doctor.render(found))
        return doctor.exit_code(found)

    if cmd == "say":
        try:
            out_file, voice_name, text = _parse_say_args(args[1:])
        except ValueError as exc:
            print(f"keryx say: {exc}", file=sys.stderr)
            return 2

        if text == "-" or (not text and not sys.stdin.isatty()):
            text = sys.stdin.read()

        if not text.strip():
            print("keryx say: empty text", file=sys.stderr)
            return 1

        voice_spec: VoiceSpec | None = None
        if voice_name:
            from keryx.voices import VoiceSpec, resolve, stock

            label = resolve(voice_name, stock(cfg.voice))
            if label is not None:
                voice_spec = VoiceSpec.parse(label)
            else:
                try:
                    voice_spec = VoiceSpec.parse(voice_name)
                except ValueError:
                    print(f"keryx say: no voice matches {voice_name!r}", file=sys.stderr)
                    return 2
        elif out_file:
            from keryx.voices import VoiceSpec

            try:
                voice_spec = VoiceSpec.parse(cfg.voice)
            except ValueError:
                voice_spec = None

        if out_file:
            out_path = Path(out_file).resolve()
            voice_label = voice_spec.label() if voice_spec else None

            # Try daemon first if running to reuse its loaded model
            request = {
                "op": "render",
                "text": text,
                "path": str(out_path),
                "voice": voice_label,
            }
            deadline = time.monotonic() + client.RENDER_WAIT_SECONDS
            while True:
                remaining = deadline - time.monotonic()
                try:
                    reply = client.send(request, timeout=max(0.01, remaining))
                except (
                    FileNotFoundError,
                    ConnectionRefusedError,
                    ConnectionResetError,
                    BlockingIOError,
                ):
                    if not client.lock_held():
                        break
                    if time.monotonic() >= deadline:
                        print(
                            "keryx say: the daemon is busy and did not answer in time",
                            file=sys.stderr,
                        )
                        return 1
                    time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
                except TimeoutError:
                    print(
                        "keryx say: the daemon did not finish rendering; "
                        f"it may still write {out_path} later",
                        file=sys.stderr,
                    )
                    return 1
                except (OSError, ValueError) as exc:
                    if isinstance(exc, OSError) and (
                        exc.errno in (errno.ENAMETOOLONG, errno.ENOTDIR, errno.EACCES)
                        or "AF_UNIX path too long" in str(exc)
                    ):
                        break
                    print(
                        f"keryx say: the daemon did not finish rendering ({exc})",
                        file=sys.stderr,
                    )
                    return 1
                else:
                    if reply.get("ok"):
                        return 0
                    if not str(reply.get("error", "")).startswith("unknown op"):
                        msg = reply.get("error") or "the daemon closed without replying"
                        print(f"keryx say: {msg}", file=sys.stderr)
                        return 1
                    break

            # In-process synthesis (daemon-free fallback)
            try:
                from keryx.pronounce import Lexicon
                from keryx.voice import KokoroVoice, render_wav

                lexicon = Lexicon()
                engine = KokoroVoice(cfg.voice, cfg.speed, cfg.loudness)
                if voice_spec and not engine.has(voice_spec):
                    print(f"keryx say: unknown voice {voice_spec.label()!r}", file=sys.stderr)
                    return 1
                render_wav(text, out_path, voice_spec or engine.voice, engine, lexicon)
                return 0
            except Exception as exc:
                print(f"keryx say: could not render audio: {exc}", file=sys.stderr)
                return 1

        if not cfg.enabled:
            print(_refused(cfg), file=sys.stderr)
            return 1

        request = {"op": "say", "kind": "notice", "text": text}
        if voice_spec:
            request["voice"] = voice_spec.label()
        print(client.send_or_spawn(request))
        return 0

    if cmd == "voices":
        from keryx.voices import catalogue

        try:
            count = int(args[1]) if len(args) > 1 else 8
        except ValueError:
            count = 0
        if count < 1:
            print("usage: keryx voices [N], N a positive whole number", file=sys.stderr)
            return 2
        if not cfg.enabled:
            print(_refused(cfg), file=sys.stderr)
            return 1
        # Reconcile first: an older daemon would ignore `voice` and play every line in one voice.
        if not _reconcile():
            return 1
        _play(catalogue(cfg.voice)[:count], lambda n, spec: f"Voice {n}, {spec.spoken()}.")
        return 0

    if cmd == "voice":
        return _set_voice(cfg, args[1] if len(args) > 1 else None)

    if cmd == "volume":
        return _volume(cfg, args[1:])

    if cmd == "replay-hook":
        # Synchronous UserPromptSubmit: "say that again" replays instead of reaching Claude.
        from keryx import hook
        from keryx.procs import terminal_id

        event = hook.parse(sys.stdin.read())
        if not may_speak(cfg, str(event.get("session_id", ""))) or not hook.is_replay_event(
            event, hook.entrypoint()
        ):
            return 0
        who = {"terminal": terminal_id(), "session": event.get("session_id", "")}
        try:
            replayed = client.send({"op": "again", **who}).get("replayed")
        except (OSError, ValueError):  # no daemon or a truncated reply
            replayed = False
        if replayed:
            print(json.dumps({"decision": "block", "reason": "keryx: saying that again"}))
            return 0
        # Claude answers, so a reply is coming: the full request, which loads the summarizer.
        with contextlib.suppress(OSError, ValueError):
            client.send(hook.prompt_request(event))
        return 0

    if cmd == "again":
        from keryx.procs import terminal_id

        try:
            reply = client.send({"op": "again", "terminal": terminal_id()})
        except (OSError, ValueError):
            reply = {}
        print("saying it again" if reply.get("replayed") else "nothing to say again yet")
        return 0

    if cmd == "pronounce":
        from keryx import pronounce

        try:
            words = pronounce.load(strict=True)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1
        if len(args) == 1:
            for word, saying in sorted(words.items()):
                print(f"{word} -> {saying}")
            if not words:
                print("no pronunciations yet")
            return 0
        word, saying = args[1], " ".join(args[2:]).strip()
        saved = pronounce.same_word(words, word)
        if not saying:
            if saved is None:
                print(f"{word} had no pronunciation")
                return 0
            del words[saved]
            pronounce.save(words)
            print(f"forgot {saved}")
            return 0
        ipa = pronounce.phonemes(saying)
        unknown = pronounce.unknown_phonemes(ipa) if ipa else ""
        if unknown:
            print(f"Kokoro has no sound for {' '.join(unknown)}; not saved", file=sys.stderr)
            return 1
        if saved is not None:
            del words[saved]  # one entry per word, whatever its case
        words[word] = saying
        pronounce.save(words)
        print(f"{word} -> {saying}")
        with contextlib.suppress(OSError):
            client.send({"op": "say", "kind": "notice", "text": word})  # hear it once
        return 0

    if cmd == "stop":
        try:
            client.send({"op": "stop"})
        except (FileNotFoundError, ConnectionRefusedError):
            print("keryx is not running")
            return 0
        except TimeoutError:  # the request is in, and is served next
            print("keryx is busy; speech stops as soon as it is free")
            return 0
        except (OSError, ValueError) as exc:
            print(f"could not reach keryx: {exc}", file=sys.stderr)
            return 1
        print("speech stopped")
        return 0

    if cmd == "daemon":
        import faulthandler

        faulthandler.enable()  # a native abort leaves its stack in daemon.stderr
        try:
            from keryx import daemon

            daemon.configure_logging(to_terminal=sys.stderr.isatty())
            if cfg.problem:  # said here, before the voice loads
                _log_problem(cfg.problem)
                return 0
            if mark := own_mark():  # two daemons in one folder would play each other's clips
                cfg.audio_dir = str(Path(cfg.audio_dir) / f"config{mark}")
            return 0 if daemon.serve(cfg) else client.LOCK_BUSY_EXIT
        except Exception:
            logging.getLogger("keryx").exception(
                "the daemon failed", extra={"event": "daemon.failed"}
            )
            return 1

    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
