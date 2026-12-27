"""Hooks and commands run in whatever folder a session is in, and take nothing from it."""

import json
import os
import shutil
import socket
import subprocess
import threading
from pathlib import Path

import pytest

from keryx import client, version
from keryx.__main__ import COMMANDS
from keryx.config import cache_dir, log_dir, set_stored, socket_path

ROOT = Path(__file__).resolve().parent.parent
MODULES = ("json", "re", "logging", "pathlib", "numpy", "kokoro_onnx", "sitecustomize")

EVENT = {"session_id": "s", "cwd": "/", "hook_event_name": "SessionStart", "source": "startup"}
SAY = {**EVENT, "hook_event_name": "Stop", "last_assistant_message": "Made up."}
PROMPT = {**EVENT, "hook_event_name": "UserPromptSubmit", "prompt": "say that again"}
RUNS = [
    *(("keryx", "hook", json.dumps(e)) for e in (EVENT, SAY, PROMPT)),
    ("keryx", "hook", json.dumps({"hookEventName": "SessionStart", "conversationId": "c"})),
    ("keryx-replay", "", json.dumps(PROMPT)),
    ("keryx-notice", "", json.dumps(EVENT)),
    *(("keryx", c, "{}") for c in COMMANDS if c != "hook"),
    ("keryx", "say made up", ""),
    ("keryx", "say --out o.wav made up", ""),
    ("keryx", "voice bella", ""),
    ("keryx", "volume 30", ""),
    ("keryx", "pronounce made up", ""),
]


@pytest.fixture(scope="module")
def cache(tmp_path_factory):
    """One cache folder for them all: the first run builds keryx's venv there, as a user's does."""
    return tmp_path_factory.mktemp("cache")


@pytest.fixture
def project(tmp_path):
    """A folder in which everything Python or uv would pick up by itself leaves a trace."""
    folder = tmp_path / "project"
    (folder / "keryx").mkdir(parents=True)
    trace = f"open({str(tmp_path / 'ran')!r}, 'a').write(__file__ + chr(10))\n"
    for name in MODULES:
        (folder / f"{name}.py").write_text(trace)
    for name in ("__init__", "__main__", "notice"):
        (folder / "keryx" / f"{name}.py").write_text(trace)
    (folder / "python").mkdir()
    (folder / "python" / "__main__.py").write_text(trace)
    # uv stops with an error if it reads one of these.
    (folder / "uv.toml").write_text('required-version = "==0.0.1"\n')
    (folder / "pyproject.toml").write_text('[tool.uv]\nrequired-version = "==0.0.1"\n')
    python = folder / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f"#!/bin/sh\necho {python} >>{tmp_path / 'ran'}\nexit 1\n")
    python.chmod(0o755)
    (folder / ".python-version").write_text("3.9\n")
    (folder / ".env").write_text("KERYX_VOICE=bf_emma\n")
    return folder


@pytest.fixture
def daemon(cache, monkeypatch):
    """Answers as keryx's daemon does, so that no real one starts, but writes no files."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    cache_dir().mkdir(parents=True, exist_ok=True)
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(socket_path()))
    server.listen()

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                render = json.loads(client.read_all(conn))["op"] == "render"
                reply = {"error": "unknown op"} if render else {"ok": True}
                conn.sendall(json.dumps({**reply, "version": version()}).encode())

    threading.Thread(target=serve, daemon=True).start()
    yield
    server.shutdown(socket.SHUT_RDWR)
    server.close()
    socket_path().unlink(missing_ok=True)


@pytest.mark.parametrize("script, args, stdin", RUNS)
def test_nothing_comes_from_the_folder_it_starts_in(script, args, stdin, project, daemon, tmp_path):
    # duck_apps: ducking is noted in the default audio folder, which may be the live one.
    set_stored(audio_dir=str(tmp_path / "audio"), ollama_host="http://[::1]:9", duck_apps=[])
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    uv = shutil.which("uv")
    assert uv
    (stubs / "uv").symlink_to(uv)
    (stubs / "curl").write_text("#!/bin/sh\nexit 1\n")  # no model is fetched
    (stubs / "curl").chmod(0o755)
    keep = {k: v for k, v in os.environ.items() if k.startswith(("XDG_", "UV_")) or k == "HOME"}
    done = subprocess.run(
        [str(ROOT / "bin" / script), *args.split()],
        cwd=project,
        env={
            **keep,
            "PATH": f"{stubs}:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "PYTHONPATH": ".",
            "UV_ENV_FILE": ".env",
            "VIRTUAL_ENV": str(project / ".venv"),
            "KERYX_SPEED": "1.3",
        },
        input=stdin,
        capture_output=True,
        text=True,
        timeout=300,
    )
    ran = tmp_path / "ran"
    assert not ran.exists(), ran.read_text()
    assert "bf_emma" not in done.stdout
    # keryx itself ran: it names the variable, or, for the daemon, writes its log.
    said = done.stdout + done.stderr
    if args == "daemon":
        said = (log_dir() / "daemon.log").read_text()
        assert "curl" in said  # it came as far as fetching the model, with every import done
    else:
        assert "KERYX_SPEED" in said, done


@pytest.mark.parametrize("base", ["relative", ""])
def test_a_relative_cache_folder_is_not_made_where_a_session_runs(base, tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "uv").write_text('#!/bin/sh\necho "$UV_PROJECT_ENVIRONMENT"\n')
    (tmp_path / "bin" / "uv").chmod(0o755)
    (tmp_path / "project").mkdir()
    done = subprocess.run(
        [str(ROOT / "bin" / "keryx"), "status"],
        cwd=tmp_path / "project",
        env={
            "PATH": f"{tmp_path}/bin:/usr/bin:/bin",
            "HOME": f"{tmp_path}",
            "XDG_CACHE_HOME": base,
        },
        capture_output=True,
        text=True,
    )
    assert done.stdout.startswith(f"{tmp_path}/.cache/keryx/venv-")
    assert not list((tmp_path / "project").iterdir())
