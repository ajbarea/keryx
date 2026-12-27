"""Setup checks `keryx status` prints, one line each in the techne doctor format."""

from __future__ import annotations

import contextlib
import http.client
import ipaddress
import json
import os
import re
import shlex
import shutil
import subprocess
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from keryx import older, version
from keryx.config import (
    Config,
    address_failure,
    config_path,
    log_dir,
    not_read,
    plain_address,
    read_raw,
    unread_settings,
)
from keryx.headroom import DIRECT

UV_INSTALL = "curl -LsSf https://astral.sh/uv/install.sh | sh"
OLLAMA_INSTALL = "curl -fsSL https://ollama.com/install.sh | sh"
DEFAULT_AUDIO_DIR = Config().audio_dir
WINDOWS_DRIVE = re.compile(r"^/mnt/[a-z](/|$)")
TIMEOUT = 2.0
TUNED_KV_CACHE = ("q8_0", "q4_0")
FLASH_OFF = ("0", "f", "F", "false", "FALSE", "False")
ENV_FILE = re.compile(r"(.+?) \(ignore_errors=(?:yes|no)\)\s*")
UNREADABLE = "unreadable files"
MEMORY_FIX = (
    "fix: sudo systemctl edit ollama  # add OLLAMA_KV_CACHE_TYPE=q8_0 and"
    " OLLAMA_FLASH_ATTENTION=1; see docs/troubleshooting.md#ollama-server-memory"
)


class Check(NamedTuple):
    status: str
    name: str
    detail: str
    fixes: tuple[str, ...] = ()


Which = Callable[[str], str | None]
Fetch = Callable[[str], bytes]
ServerEnv = Callable[[], dict[str, str] | None]


def _fetch(url: str) -> bytes:
    with DIRECT.open(url, timeout=TIMEOUT) as resp:
        return resp.read()


def _systemd_env(run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run):
    """The OLLAMA_* variables of the running `ollama` systemd unit, or None when there is none.

    `EnvironmentFile=` values override `Environment=`, as in systemd; a file that cannot be read
    is named under `UNREADABLE`.
    """

    def show(prop: str) -> str:
        done = run(
            ["systemctl", "show", "ollama", "-p", prop, "--value"],
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        if done.returncode != 0:
            raise OSError(f"systemctl exited {done.returncode}")
        return done.stdout.strip()

    try:
        if show("LoadState") == "not-found" or show("ActiveState") != "active":
            return None
        assignments = shlex.split(show("Environment"))
        files = ENV_FILE.findall(show("EnvironmentFiles"))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    unreadable = []
    for path in files:
        try:
            text = Path(path).read_text()
        except FileNotFoundError:
            continue
        except OSError:
            unreadable.append(path)
            continue
        for line in text.splitlines():
            if line.strip() and not line.lstrip().startswith(("#", ";")):
                with contextlib.suppress(ValueError):
                    assignments += shlex.split(line)
    pairs = (a.partition("=") for a in assignments)
    env = {k: v for k, _, v in pairs if k.startswith("OLLAMA_") and k.isupper()}
    if unreadable:
        env[UNREADABLE] = ", ".join(unreadable)
    return env


def _is_local(hostname: str) -> bool:
    if hostname.rstrip(".") == "localhost":
        return True
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def _in_cloud(model: str) -> bool:
    """Whether Ollama runs a model of this name on its own servers, by the rule Ollama uses
    (internal/modelref in its source): the tag is `cloud` or ends in `-cloud`."""
    _, tagged, tag = model.strip().lower().rpartition(":")
    return bool(tagged) and (tag == "cloud" or (tag.endswith("-cloud") and "/" not in tag))


def _cloud(model: str, server: str) -> Check:
    fix = f'fix: to keep replies here, set "model" to a local one, such as {Config().model}'
    detail = f"{model} does not run here: replies it shortens are sent to {server}"
    return Check("optional", "cloud-model", detail, (f"{fix}, in {config_path()}",))


def _memory(env: dict[str, str] | None) -> Check:
    if env is None:
        return Check(
            "n/a", "ollama-memory", "not a systemd service; see the docs for its memory settings"
        )
    kv, flash, keep = (
        env.get(k) for k in ("OLLAMA_KV_CACHE_TYPE", "OLLAMA_FLASH_ATTENTION", "OLLAMA_KEEP_ALIVE")
    )
    detail = (
        f"kv_cache={kv or 'f16 (unset)'}, flash_attention={flash or 'auto (unset)'},"
        f" keep_alive={keep or '5m (unset)'}"
    )
    if UNREADABLE in env:
        detail += f"; could not read {env[UNREADABLE]}"
    # Ollama lowercases the cache type and reads flash attention with Go's ParseBool, where
    # anything but these spellings of false (an unparsable value included) is on.
    quantized = (kv or "").lower() in TUNED_KV_CACHE
    if quantized and flash in FLASH_OFF:
        return Check(
            "missing",
            "ollama-memory",
            f"{detail}; a quantized KV cache needs flash attention, so no model can load",
            ("fix: sudo systemctl edit ollama  # set OLLAMA_FLASH_ATTENTION=1",),
        )
    if quantized and flash:
        return Check("ok", "ollama-memory", detail)
    return Check("optional", "ollama-memory", detail, (MEMORY_FIX,))


def _loaded(fetch: Fetch, host: str) -> Check:
    try:
        models = json.loads(fetch(f"{host}/api/ps")).get("models", [])
        shown = [
            f"{m['name']} (context {m['context_length']}, {m['size_vram'] / 1024**3:.1f} GB GPU)"
            for m in models
        ]
    except (OSError, ValueError, AttributeError, KeyError, TypeError, http.client.HTTPException):
        return Check("n/a", "ollama-loaded", "could not read /api/ps")
    return Check("ok", "ollama-loaded", ", ".join(shown) or "none")


def _closed_log() -> Path | None:
    """What keeps the daemon's log from being written, or None; found without writing."""
    folder, log = log_dir(), log_dir() / "daemon.log"
    if os.path.exists(log) and not (os.path.isfile(log) and os.access(log, os.W_OK)):
        return log
    # A folder not made yet is made inside the nearest one that is there.
    there = next(p for p in (folder, *folder.parents) if os.path.exists(p))
    return None if os.path.isdir(there) and os.access(there, os.W_OK | os.X_OK) else there


def _program(name: str, which: Which, detail: str, fixes: tuple[str, ...]) -> Check:
    found = which(name)
    return Check("ok", name, found) if found else Check("missing", name, detail, fixes)


def checks(
    cfg: Config,
    which: Which = shutil.which,
    fetch: Fetch = _fetch,
    server_env: ServerEnv = _systemd_env,
    daemon: dict | None = None,
) -> list[Check]:
    """`daemon` is the running daemon's reply to a ping, if there is one."""
    found = [
        _program("uv", which, "not on PATH", (f"fix: {UV_INSTALL}",)),
        _program(
            "powershell.exe",
            which,
            "not on PATH; keryx plays audio through Windows, so it runs on WSL2 only",
            (),
        ),
    ]
    if cfg.problem:
        fix = f"fix: correct {config_path()}, or move it away to start again from the defaults"
        found.append(Check("missing", "config", f"speech is off: {cfg.problem}", (fix,)))
    if (closed := _closed_log()) is not None:
        detail = f"cannot write {closed}, so keryx speaks without a log"
        fix = f"fix: make {closed} writable, then run keryx off and keryx on"
        found.append(Check("optional", "log", detail, (fix,)))
    if unread := unread_settings():
        names = ", ".join(f'"{name}"' for name in unread)
        fix = f"fix: set {names} in {config_path()} and remove the variable from the environment"
        found.append(Check("optional", "environment", not_read(unread), (fix,)))
    running = daemon or {}
    stale = []
    ours = version()
    if running and older(running.get("version"), ours):
        was = running.get("version") or "no version"
        detail = (
            f"the running daemon is an older keryx ({was}), which may still read KERYX_ variables;"
            " the next session to start replaces it"
        )
        fix = "fix: keryx off, then keryx on"
        found.append(Check("optional", "daemon-version", detail, (fix,)))
    if (used := running.get("model")) is not None and used != cfg.model:
        stale.append(f"the model {used}" if used else "no model")
    if (server := running.get("ollama_host")) and server != plain_address(cfg.ollama_host):
        stale.append(f"the server {server}")
    if stale:
        found.append(
            Check(
                "optional",
                "daemon",
                f"the running daemon still uses {' and '.join(stale)}; it reads its settings when"
                " it starts",
                ("fix: keryx off, then keryx on",),
            )
        )
    in_use = dict.fromkeys((cfg.model, used or ""))  # the file's model, and the daemon's if another
    found += [_cloud(model, "Ollama's servers") for model in in_use if _in_cloud(model)]
    host, shown = cfg.ollama_host.rstrip("/"), plain_address(cfg.ollama_host)
    if not cfg.model:
        found += [Check("n/a", n, "no summarizer model is set") for n in ("ollama", "model")]
    else:
        try:
            fetch(f"{host}/api/version")
            tags = json.loads(fetch(f"{host}/api/tags")).get("models", [])
            names = {m.get("name", "") for m in tags}
        except (OSError, ValueError, AttributeError, http.client.HTTPException) as exc:
            if which("ollama"):
                fix = "fix: ollama serve"
            elif which("ollama.exe"):
                fix = "fix: start the Ollama app in Windows"
            else:
                fix = f"fix: {OLLAMA_INSTALL}"
            _, why = address_failure(cfg.ollama_host, exc)
            found.append(Check("missing", "ollama", f"{shown} did not answer ({why})", (fix,)))
            found.append(Check("n/a", "model", "Ollama is not reachable"))
        else:
            found.append(Check("ok", "ollama", f"{shown} answers"))
            pulled = cfg.model in names or f"{cfg.model}:latest" in names
            # A copy of a cloud model under a plain name still names the server it runs on.
            remote = [
                str(m["remote_host"])
                for m in tags
                if m.get("remote_host") and m.get("name") in (cfg.model, f"{cfg.model}:latest")
            ]
            if remote and not _in_cloud(cfg.model):
                found.append(_cloud(cfg.model, plain_address(remote[0])))
            found.append(
                Check("ok", "model", cfg.model)
                if pulled
                else Check(
                    "missing",
                    "model",
                    f"{cfg.model} is not pulled",
                    (f"fix: ollama pull {cfg.model}",),
                )
            )
            # The local unit says nothing about a server on another machine.
            local = _is_local(urllib.parse.urlsplit(host).hostname or "")
            memory = (
                _memory(server_env())
                if local
                else Check("n/a", "ollama-memory", f"{shown} is not this machine's Ollama")
            )
            found += [memory, _loaded(fetch, host)]
    if WINDOWS_DRIVE.match(cfg.audio_dir):
        found.append(Check("ok", "audio-dir", cfg.audio_dir))
    else:
        source = str(config_path()) if "audio_dir" in read_raw() else "the default"
        fix = f'fix: set "audio_dir": "{DEFAULT_AUDIO_DIR}" in {config_path()}'
        found.append(
            Check(
                "missing",
                "audio-dir",
                f"{cfg.audio_dir} (from {source}) is not on a Windows drive;"
                " Windows plays only from its own drives",
                (fix,),
            )
        )
    return found


def render(found: list[Check]) -> str:
    lines = []
    for check in found:
        lines.append(f"{check.status} {check.name}: {check.detail}")
        if check.status in ("missing", "optional"):
            lines.extend(f"  {fix}" for fix in check.fixes)
    missing = [c.name for c in found if c.status == "missing"]
    lines.append("result: missing " + ", ".join(missing) if missing else "result: ready")
    return "\n".join(lines)


def exit_code(found: list[Check]) -> int:
    return 1 if any(c.status == "missing" for c in found) else 0
