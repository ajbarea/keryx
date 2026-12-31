"""Talk to the daemon from a hook or the CLI; kept free of heavy imports."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from keryx.config import cache_dir, log_dir, move_old_logs, own_mark, socket_path


def read_all(conn: socket.socket) -> bytes:
    chunks = []
    while chunk := conn.recv(65536):
        chunks.append(chunk)
    return b"".join(chunks)


def send(request: dict, sock_path: Path | None = None, timeout: float = 5.0) -> dict:
    """Send one request; raises OSError if no daemon is listening."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(sock_path or socket_path()))
        s.sendall(json.dumps(request).encode())
        s.shutdown(socket.SHUT_WR)
        return json.loads(read_all(s) or b"{}")


# Variables that belong to the session that starts the daemon, not to the daemon.
ONE_SESSIONS_OWN = {"KERYX_VOICE", "TRACEPARENT", "TRACESTATE"}


def spawn() -> subprocess.Popen:
    """Start a detached daemon that outlives the hook process.

    It logs to `daemon.log` itself. What only a dying process writes to stderr (an import
    error, a native abort) goes to `daemon.stderr`, private to you. A non-empty `daemon.stderr`
    moves to `daemon.stderr.1` so a fresh file opens and a retiring daemon keeps writing its
    last words there; an empty one stays in place for append so any late output on exit still
    lands in `daemon.stderr`.
    """
    # Only the newest: the rotation below would replace a moved `.1` at once, so the old one
    # stays in the cache folder.
    move_old_logs(("daemon.stderr",))
    err = log_dir() / f"daemon{own_mark()}.stderr"
    with contextlib.suppress(OSError):
        if err.stat().st_size > 0:
            os.replace(err, err.with_name(f"{err.name}.1"))
    try:
        fd = os.open(err, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    except OSError:  # no log is no reason for silence; `keryx status` names it
        fd = os.open(os.devnull, os.O_WRONLY)
    try:
        with contextlib.suppress(OSError):  # /dev/null is not ours to change
            os.fchmod(fd, 0o600)  # open's mode applies only to a file it creates
        return subprocess.Popen(
            # -I: a session's PYTHONPATH is for its own project, not for code to run here.
            [sys.executable, "-I", "-m", "keryx", "daemon"],
            stdin=subprocess.DEVNULL,
            stdout=fd,
            stderr=fd,
            start_new_session=True,
            cwd="/",  # don't pin the session's working directory for hours
            # KERYX_VOICE in a session names that session's voice, sent with each request;
            # the daemon serves every session, so its default comes from the config file. It
            # outlives the trace it was started in, whose id would be on every session's lines.
            env={k: v for k, v in os.environ.items() if k not in ONE_SESSIONS_OWN},
        )
    finally:
        os.close(fd)


# The daemon's exit status when another daemon holds the lock (EX_TEMPFAIL); that one may
# be a retiring daemon that has not released it yet.
LOCK_BUSY_EXIT = 75
RETIRE_WAIT_SECONDS = 10.0

# What `keryx off` takes at most, for the daemon and then the model server. Well over what a daemon
# takes to end: 5 s for a client that stalls, then up to 20 s to close.
OFF_WAIT_SECONDS = 30.0

# Rendering a multi-sentence reply on a CPU without a GPU (or behind another sentence) takes
# more than the 5 s control-op timeout.
RENDER_WAIT_SECONDS = 120.0

# A first run downloads ~350 MB of model files before the socket binds; hooks are async,
# so waiting costs the session nothing.
SPAWN_WAIT_SECONDS = 900.0


def send_or_spawn(request: dict, wait: float = SPAWN_WAIT_SECONDS) -> dict:
    """Send, starting the daemon first if none is running."""
    try:
        return send(request)
    except (FileNotFoundError, ConnectionRefusedError):
        pass
    lock = cache_dir() / "spawn.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            return send(request)
        except (FileNotFoundError, ConnectionRefusedError):
            pass
        deadline = time.monotonic() + wait
        daemon = None
        while True:
            if daemon is None and not lock_held():
                daemon = spawn()
            try:
                return send(request)
            except (FileNotFoundError, ConnectionRefusedError):
                if time.monotonic() > deadline:
                    raise
                if daemon is not None:
                    status = daemon.poll()
                    if status == LOCK_BUSY_EXIT:
                        daemon = None  # a retiring daemon still held the lock; try again
                    elif status is not None:
                        raise  # exited for good (turned off, or failed to start)
                time.sleep(0.2)


def quit_daemon(limit: float) -> bool:
    """Ask the daemon to quit; whether it has ended, waiting up to `limit` seconds.

    Its reply proves nothing. One waiting on another client answers late and plays on meanwhile,
    and one still loading its voice has no socket yet, so the request is sent until one takes it.
    """
    deadline = time.monotonic() + limit
    older = retire_shared()
    asked = False
    while True:
        if not asked:
            with contextlib.suppress(OSError, ValueError):
                left = deadline - time.monotonic()
                send({"op": "quit"}, timeout=min(5.0, max(0.1, left)))
                asked = True
        if ended() and (older is None or ended(older)):
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)


def ended(sock_path: Path | None = None) -> bool:
    """Whether no daemon runs. One holds its lock until its speech has stopped; the process it
    names there is gone, and its memory free, a moment later."""
    from keryx.procs import is_alive

    try:
        with open(daemon_lock(sock_path)) as fh:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return not is_alive(fh.read())
    except FileNotFoundError:
        return True
    except OSError:  # held, or not ours to read
        return False


def lock_held(sock_path: Path | None = None) -> bool:
    """Whether a daemon currently holds its lock."""
    try:
        with open(daemon_lock(sock_path)) as fh:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
    except BlockingIOError:
        return True
    except OSError:
        return False


def daemon_pid() -> str:
    """The process that last held the daemon's lock; "" when unknown."""
    try:
        return daemon_lock().read_text().partition(":")[0]
    except OSError:
        return ""


def daemon_lock(sock_path: Path | None = None) -> Path:
    return (sock_path or socket_path()).with_suffix(".lock")


# The first keryx with a daemon for each config folder.
FOLDERS_SINCE = "0.14.0"


def retire_shared() -> Path | None:
    """Tell a daemon from before `FOLDERS_SINCE` to quit, and return its socket. It was the one
    daemon for every config folder, and a session with a folder of its own no longer finds it at
    its own socket. A later one there is the usual folder's own, whatever its version."""
    shared = cache_dir() / "keryx.sock"
    if shared != socket_path():
        with contextlib.suppress(OSError, ValueError):
            if predates(send({"op": "ping"}, shared), FOLDERS_SINCE):
                send({"op": "quit"}, shared)
                return shared
    return None


def current(request: dict) -> dict:
    """Send a `warm` or `ping`, replacing a daemon from an older keryx first."""
    retire_shared()
    reply = send_or_spawn(request)
    if predates(reply, request["version"]):
        return replace_daemon(request, reply)
    return reply


def predates(reply: dict, ours: str) -> bool:
    """Whether the daemon that sent `reply` runs an older keryx than `ours`.

    Only a daemon from before versions are reported leaves the version out of a good reply
    or refuses `warm` as an unknown op. A current one that failed this request, or an empty
    reply, says nothing about its age and is left running.
    """
    from keryx import older

    if reply.get("version"):
        return older(reply["version"], ours)
    return reply.get("ok") is True or str(reply.get("error", "")).startswith("unknown op")


def replace_daemon(request: dict, reply: dict, sock_path: Path | None = None) -> dict:
    """Retire a daemon from another keryx version and send `request` to a fresh one.

    A daemon keeps the code it started with. One from 0.1.0 has no `warm` op and answers
    without a version (see `predates`).
    """
    sock_path = sock_path or socket_path()
    if not reply.get("quit"):
        with contextlib.suppress(OSError):
            send({"op": "quit"}, sock_path)
    deadline = time.monotonic() + RETIRE_WAIT_SECONDS
    while sock_path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    return send_or_spawn(request)
