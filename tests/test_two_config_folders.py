"""Sessions with two config folders on one PC: each folder's settings are its sessions' alone."""

import fcntl
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from test_local_model import TALE, listen, ping  # noqa: F401 - a fixture

from keryx import __main__ as cli
from keryx import client
from keryx.config import Config, cache_dir, log_dir, own_mark, set_stored, socket_path


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """Be a session with that config folder: "usual" or another."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def be(name: str) -> None:
        if name == "usual":
            monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        else:
            monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / name))

    return be


@pytest.fixture
def start(monkeypatch, tmp_path):
    """Start a daemon as the current session's hook would, with a made-up voice."""
    started = []
    popen = subprocess.Popen

    def go() -> subprocess.Popen:
        seen = {}
        with monkeypatch.context() as m:
            m.setattr(subprocess, "Popen", lambda cmd, **kw: seen.update(kw))
            client.spawn()
        script = Path(__file__).with_name("shortening_daemon.py")
        env = {**seen["env"], "PATH": str(tmp_path)}  # no powershell.exe: nothing can play
        started.append(popen([sys.executable, str(script)], env=env, stderr=subprocess.DEVNULL))
        ping(started[-1])
        return started[-1]

    yield go
    for daemon in started:
        daemon.kill()
        daemon.wait()


def daemon_state(capsys) -> object:
    capsys.readouterr()
    cli.main(["status"])
    out = capsys.readouterr().out
    return json.loads(out[: out.index("\n}\n") + 2])["daemon"]


def test_neither_folders_settings_reach_the_others_sessions(
    folder,
    start,
    listen,  # noqa: F811
    monkeypatch,
    tmp_path,
    capsys,
):
    from keryx import doctor

    monkeypatch.setattr(doctor, "checks", lambda cfg, **_: [])
    daemons, asked, audio = {}, {}, str(tmp_path / "audio")
    for name in ("other", "usual"):  # the other one's daemon is there first
        folder(name)
        host, asked[name] = listen()
        set_stored(
            ollama_host=host, model=name, min_free_ram_mb=0, min_free_vram_mb=0, audio_dir=audio
        )
        daemons[name] = start()
    for name in ("other", "usual"):
        folder(name)
        client.send({"op": "say", "kind": "reply", "text": TALE, "session": name, "source": name})
        for _ in range(200):
            if f"/api/chat {name}" in asked[name]:
                break
            threading.Event().wait(0.05)
    assert "/api/chat usual" in asked["usual"] and "/api/chat other" in asked["other"]
    assert not [line for line in asked["usual"] if "other" in line]
    assert not [line for line in asked["other"] if "usual" in line]
    (others,) = cache_dir().glob("voices-*.json")
    assert '"usual"' in (cache_dir() / "voices.json").read_text()
    assert '"other"' in others.read_text() and '"usual"' not in others.read_text()

    # Off is for the sessions that share its settings, and stays off for them.
    folder("usual")
    assert cli.main(["off"]) == 0
    assert daemons["usual"].wait(5) == 0
    assert daemons["other"].poll() is None
    assert daemon_state(capsys) == "not running"
    folder("other")
    state = daemon_state(capsys)
    assert isinstance(state, dict) and state["model"] == "other"
    assert cli.main(["off"]) == 0
    assert daemons["other"].wait(5) == 0


def test_two_daemons_do_not_write_one_anothers_clips(folder, monkeypatch, tmp_path):
    from keryx import daemon

    monkeypatch.setattr(daemon, "configure_logging", lambda **_: None)
    folders = []
    monkeypatch.setattr(
        daemon,
        "serve",
        lambda cfg: folders.append((cfg.audio_dir, cfg.duck_dir or cfg.audio_dir)) or True,
    )
    for name in ("usual", "other", "third"):
        folder(name)
        set_stored(audio_dir="/mnt/z/a")
        assert cli.main(["daemon"]) == 0
    clips = [clip for clip, _ in folders]
    assert clips[0] == "/mnt/z/a" and len(set(clips)) == 3
    assert all(Path(f).parent == Path("/mnt/z/a") for f in clips[1:])
    # Ducked volumes are noted in one place, or one daemon saves what another has lowered.
    assert {ducked for _, ducked in folders} == {"/mnt/z/a"}


def test_a_new_folders_daemon_starts_from_the_voices_already_given(folder):
    from keryx.daemon import voices_path

    folder("usual")
    cache_dir().mkdir(parents=True)
    assert not voices_path().exists()
    voices_path().write_text("given")
    folder("other")
    assert voices_path().read_text() == "given" and voices_path().name != "voices.json"
    voices_path().write_text("its own")
    assert voices_path().read_text() == "its own"
    folder("usual")
    assert voices_path().read_text() == "given"


@pytest.mark.parametrize("theirs", ["0.13.0", None, "0.14.0", "0.14.1"])
@pytest.mark.parametrize("how", ["a session starts", "off"])
def test_an_older_daemon_for_all_folders_is_ended(folder, monkeypatch, theirs, how):
    """0.13.0 had one daemon at keryx.sock whatever the config folder; from 0.14.0 the one there is
    the usual folder's own, and stays even when this keryx is newer."""
    monkeypatch.setattr("keryx.version", lambda: "0.14.1")
    folder("other")
    assert own_mark()
    set_stored(model="")
    shared, sent = cache_dir() / "keryx.sock", []
    pong = {"ok": True, "version": theirs}

    def send(request, sock_path=None, timeout=5.0):
        if sock_path == shared:
            sent.append(request["op"])
            return pong
        raise FileNotFoundError

    monkeypatch.setattr(client, "send", send)
    monkeypatch.setattr(client, "send_or_spawn", lambda request: {"version": "0.14.1"})
    if how == "off":
        assert cli.main(["off"]) == 0
    else:
        client.current({"op": "warm", "version": "0.14.1"})
    assert sent == (["ping", "quit"] if theirs in ("0.13.0", None) else ["ping"])


def test_off_waits_for_the_older_daemon_too(folder, monkeypatch, capsys):
    folder("other")
    set_stored(model="")
    monkeypatch.setattr(client, "OFF_WAIT_SECONDS", 0.5)
    shared = cache_dir() / "keryx.sock"

    def send(request, sock_path=None, timeout=5.0):
        if sock_path == shared:
            return {"ok": True, "version": "0.0.1"}
        raise FileNotFoundError

    monkeypatch.setattr(client, "send", send)
    cache_dir().mkdir(parents=True)
    with client.daemon_lock(shared).open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert cli.main(["off"]) == 1  # it still speaks
    assert "has not ended" in capsys.readouterr().err
    assert cli.main(["off"]) == 0


def test_each_daemon_has_its_own_file_for_its_last_words(folder, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: None)
    for name in ("usual", "other"):
        folder(name)
        client.spawn()
    names = sorted(p.name for p in log_dir().iterdir())
    assert names == [f"daemon{own_mark()}.stderr", "daemon.stderr"]


def test_the_usual_folder_asks_only_its_own_socket(folder, monkeypatch):
    folder("usual")
    assert socket_path() == cache_dir() / "keryx.sock"
    monkeypatch.setattr(client, "send", lambda *a, **k: pytest.fail("asked twice"))
    assert client.retire_shared() is None
    assert Config.load().problem == ""
