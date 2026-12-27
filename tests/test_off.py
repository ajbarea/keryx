"""`keryx off` against a daemon in a process of its own, playing to a file."""

import fcntl
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from keryx import __main__ as cli
from keryx import client
from keryx.config import Config, config_dir, set_stored, socket_path

TALKING = Path(__file__).with_name("talking_daemon.py")
LONG_LINE = " ".join(f"This is made-up sentence number {n}." for n in range(400))


@pytest.fixture
def talking(tmp_path):
    """Start a daemon that is saying a long line; returns its process and its list of plays."""
    set_stored(model="")  # nothing to unload
    started = []

    def start(*lingers: str) -> tuple[subprocess.Popen, Path]:
        plays = tmp_path / "plays"
        plays.touch()
        daemon = subprocess.Popen(
            [sys.executable, str(TALKING), str(tmp_path / "audio"), str(plays), *lingers]
        )
        started.append(daemon)
        until(answers, "the daemon never answered")
        client.send({"op": "say", "kind": "notice", "text": LONG_LINE})
        until(lambda: plays.read_text(), "nothing was played")
        return daemon, plays

    yield start
    for daemon in started:
        daemon.kill()
        daemon.wait()


def answers() -> bool:
    try:
        return bool(client.send({"op": "ping"}).get("ok"))
    except OSError:
        return False


def until(done, why: str, limit: float = 20.0) -> None:
    deadline = time.monotonic() + limit
    while not done():
        assert time.monotonic() < deadline, why
        time.sleep(0.02)


def stalled_client() -> socket.socket:
    """Connected, half a request sent, and then nothing: the daemon waits on it."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(str(socket_path()))
    s.sendall(b'{"op":')
    return s


def test_off_says_off_only_once_nothing_more_plays(talking, capsys):
    daemon, plays = talking()
    with stalled_client():
        assert cli.main(["off"]) == 0
        heard = plays.read_text()
        assert "keryx is off" in capsys.readouterr().out
        assert daemon.wait(0.2) == 0
        time.sleep(1)
        assert plays.read_text() == heard, "a clip played after it said off"


def test_off_says_so_when_the_daemon_does_not_end(talking, monkeypatch, capsys):
    daemon, _ = talking()
    monkeypatch.setattr(client, "OFF_WAIT_SECONDS", 0.5, raising=False)
    with stalled_client():
        began = time.monotonic()
        assert cli.main(["off"]) == 1
        assert time.monotonic() - began < 15
    said = capsys.readouterr()
    assert "keryx is off" not in said.out
    assert "has not ended" in said.err and str(daemon.pid) in said.err
    assert Config.load().enabled is False  # no session starts it again


def test_off_waits_for_the_process_not_only_for_its_lock(talking, capsys):
    daemon, _ = talking("1.5")
    assert cli.main(["off"]) == 0
    assert daemon.wait(0.2) == 0  # its last threads may be a moment from gone


def test_off_waits_for_a_daemon_that_has_no_socket_yet(tmp_path, capsys, monkeypatch):
    # One still loading its voice holds the lock and cannot be asked to quit.
    set_stored(model="")
    monkeypatch.setattr(client, "OFF_WAIT_SECONDS", 0.5, raising=False)
    lock = socket_path().with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert cli.main(["off"]) == 1
    assert cli.main(["off"]) == 0


def test_status_does_not_call_a_silent_daemon_stopped(talking, monkeypatch, capsys):
    from keryx import doctor

    monkeypatch.setattr(doctor, "checks", lambda cfg, **_: [])
    talking()
    with stalled_client():
        real = client.send
        monkeypatch.setattr(client, "send", lambda request: real(request, timeout=0.2))
        cli.main(["status"])
    assert '"daemon": "running, but not answering"' in capsys.readouterr().out


def test_a_daemon_that_finds_another_leaves_its_name_in_the_lock(talking):
    from keryx.daemon import serve

    daemon, _ = talking()
    assert serve(Config()) is False
    assert client.daemon_pid() == str(daemon.pid)


def test_the_lock_of_a_dead_daemon_is_no_daemon(tmp_path):
    lock = socket_path().with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(f"{os.getpid()}:1")  # this pid, started at another time: reused
    assert client.ended()


def test_off_does_not_wait_long_for_a_model_server_that_never_answers(monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as silent:
        set_stored(model="m", ollama_host=f"http://127.0.0.1:{silent.getsockname()[1]}")
        monkeypatch.setattr(client, "OFF_WAIT_SECONDS", 0.5)
        began = time.monotonic()
        assert cli.main(["off"]) == 0
        assert time.monotonic() - began < 10


def test_off_has_one_limit_for_the_daemon_and_the_model_server(monkeypatch):
    lock = socket_path().with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as held, socket.create_server(("127.0.0.1", 0)) as silent:
        fcntl.flock(held, fcntl.LOCK_EX)
        set_stored(model="m", ollama_host=f"http://127.0.0.1:{silent.getsockname()[1]}")
        monkeypatch.setattr(client, "OFF_WAIT_SECONDS", 4.0)
        began = time.monotonic()
        assert cli.main(["off"]) == 1
        assert time.monotonic() - began < 6


def test_a_daemon_that_takes_a_request_and_says_nothing_does_not_stretch_the_limit(monkeypatch):
    set_stored(model="")
    lock = socket_path().with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as held, socket.socket(socket.AF_UNIX) as frozen:
        fcntl.flock(held, fcntl.LOCK_EX)
        frozen.bind(str(socket_path()))
        frozen.listen(16)
        monkeypatch.setattr(client, "OFF_WAIT_SECONDS", 1.0)
        began = time.monotonic()
        assert cli.main(["off"]) == 1
        assert time.monotonic() - began < 3


@pytest.mark.parametrize("address", ["", "http://127.0.0.1:port", "http://[::1", "nothing", "a b"])
def test_off_works_whatever_the_model_servers_address_is(address, capsys):
    set_stored(ollama_host=address)
    assert cli.main(["off"]) == 0
    assert "keryx is off" in capsys.readouterr().out


@pytest.fixture
def closed_settings():
    if os.geteuid() == 0:
        pytest.skip("root writes anything")
    set_stored(model="")
    config_dir().chmod(0o500)
    yield
    config_dir().chmod(0o700)


def test_off_ends_the_daemon_even_when_it_cannot_save_that(talking, capsys):
    daemon, _ = talking()
    config_dir().chmod(0o500)
    try:
        assert cli.main(["off"]) == 1
    finally:
        config_dir().chmod(0o700)
    assert daemon.wait(0.2) == 0
    said = capsys.readouterr()
    assert "keryx is off" not in said.out
    assert f"could not write {config_dir() / 'config.json'}" in said.err
    assert "the next reply starts it again" in said.err


@pytest.mark.parametrize(
    "command", [["on"], ["volume", "3"], ["speak-only", "a"], ["reserve", "bella"]]
)
def test_a_setting_that_cannot_be_saved_is_told(closed_settings, command, monkeypatch, capsys):
    monkeypatch.setattr(client, "send_or_spawn", lambda *a: pytest.fail("a daemon was started"))
    assert cli.main(command) == 1
    said = capsys.readouterr()
    assert "could not write" in said.err and said.out == ""
