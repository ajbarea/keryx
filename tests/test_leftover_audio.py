"""Clips a killed daemon left behind go when the next one starts, and nothing else does."""

import fcntl
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from keryx import daemon
from keryx.claim import claim_folder
from keryx.config import Config, set_stored, socket_path
from keryx.speaker import RING, slot_names

SLOT = "keryx-3.wav"


def _file(at: Path, keep: Path) -> None:
    at.write_bytes(b"clip")


def _link_to_file(at: Path, keep: Path) -> None:
    at.symlink_to(keep / "kept.wav")


def _link_to_folder(at: Path, keep: Path) -> None:
    at.symlink_to(keep)


def _link_to_nothing(at: Path, keep: Path) -> None:
    at.symlink_to(keep / "gone.wav")


def _folder(at: Path, keep: Path) -> None:
    at.mkdir()
    (at / SLOT).write_bytes(b"clip")


def _fifo(at: Path, keep: Path) -> None:
    os.mkfifo(at)


def _socket(at: Path, keep: Path) -> None:
    with socket.socket(socket.AF_UNIX) as s:
        here = os.open(at.parent, os.O_PATH)  # the full path is too long for a socket's
        s.bind(f"/proc/self/fd/{here}/{at.name}")
        os.close(here)


KINDS = [_file, _link_to_file, _link_to_folder, _link_to_nothing, _folder, _fifo, _socket]
PLACES = ["the folder", "a folder in it", "beside it", "a link to it", "under a link"]
STATES = ["none", "one with this cache", "one with another cache"]


@pytest.fixture
def quiet_start(monkeypatch):
    """Start and end a daemon in this process, with no voice, player or model."""

    class Nothing:
        def stop(self, *a): ...
        def close(self): ...
        def idle(self):
            return True

    built = []

    def build(cfg, *_):
        built.append(cfg)
        # What it removes on its way out is not what this checks.
        monkeypatch.setattr(daemon, "remove_slots", lambda folder: None)
        return Nothing(), Nothing(), None

    monkeypatch.setattr(daemon, "build_speaker", build)
    set_stored(enabled=False)  # it starts, sees that it is off, and ends

    def start(audio: Path) -> bool:
        daemon.serve(Config(audio_dir=str(audio)))
        return bool(built)

    return start


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("kind", KINDS, ids=lambda f: f.__name__.strip("_"))
def test_only_a_dead_daemons_own_clips_go(kind, place, state, tmp_path, quiet_start):
    root = tmp_path / "r"
    audio, keep = root / "audio", root / "keep"
    audio.mkdir(parents=True)
    keep.mkdir()
    (keep / "kept.wav").write_bytes(b"kept")
    (keep / SLOT).write_bytes(b"kept")
    where, asked = audio, audio
    if place == "a folder in it":
        where = audio / "sub"
        where.mkdir()
    elif place == "beside it":
        where = root
    elif place == "a link to it":
        asked = root / "link"
        asked.symlink_to(audio)
    elif place == "under a link":
        (root / "up").symlink_to(root)
        asked = root / "up" / "audio"
    kind(where / SLOT, keep)

    # What a running daemon holds: the audio folder, and its own cache's lock.
    lock = daemon.daemon_lock()
    lock.parent.mkdir(parents=True, exist_ok=True)
    playing = claim_folder("audio", audio) if state != "none" else None
    with lock.open("a+") as held:
        if state == "one with this cache":
            fcntl.flock(held, fcntl.LOCK_EX)
        started = quiet_start(asked)
    if playing is not None:
        playing.close()

    goes = kind is _file and place == "the folder" and state == "none"
    assert os.path.lexists(where / SLOT) is not goes
    assert started is (state != "one with this cache")
    assert sorted(p.name for p in keep.iterdir()) == ["kept.wav", SLOT]
    assert (keep / SLOT).read_bytes() == (keep / "kept.wav").read_bytes() == b"kept"
    if kind is _folder:
        assert (where / SLOT / SLOT).exists()


def other_daemon(audio: Path, cache: Path | None = None) -> subprocess.Popen:
    """A process that holds what a running daemon holds, with its own cache folder if named."""
    env = {**os.environ, **({"XDG_CACHE_HOME": str(cache)} if cache else {})}
    script = (
        "import fcntl, sys, time; from pathlib import Path; from keryx import client\n"
        "from keryx.claim import claim_folder\n"
        "lock = client.daemon_lock(); lock.parent.mkdir(parents=True, exist_ok=True)\n"
        "held = lock.open('a+'); fcntl.flock(held, fcntl.LOCK_EX)\n"
        "audio = claim_folder('audio', Path(sys.argv[1])); assert audio\n"
        "print('ready', flush=True); time.sleep(60)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(audio)],
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert process.stdout and process.stdout.readline() == "ready\n"
    process.stdout.close()
    return process


def test_a_daemon_that_ends_takes_its_clips_with_it(tmp_path, monkeypatch):
    audio = tmp_path / "audio"

    class Clip:
        def __init__(self):
            audio.mkdir()
            (audio / SLOT).write_bytes(b"x")

        def stop(self, *a): ...
        def close(self): ...

    monkeypatch.setattr(daemon, "build_speaker", lambda *a: (Clip(), Clip.__new__(Clip), None))
    set_stored(enabled=False)
    daemon.serve(Config(audio_dir=str(audio)))
    assert list(audio.iterdir()) == []


def test_a_daemon_that_ends_leaves_the_clips_of_one_that_runs(tmp_path, monkeypatch):
    """Two daemons with one audio folder: only the one that holds it deletes there."""

    class Nothing:
        def stop(self, *a): ...
        def close(self): ...

    audio = tmp_path / "audio"
    audio.mkdir()
    (audio / SLOT).write_bytes(b"playing")
    monkeypatch.setattr(daemon, "build_speaker", lambda *a: (Nothing(), Nothing(), None))
    set_stored(enabled=False)
    running = other_daemon(audio, tmp_path / "its-cache")
    try:
        assert daemon.serve(Config(audio_dir=str(audio))) is True
        assert (audio / SLOT).read_bytes() == b"playing"
    finally:
        running.kill()
        running.wait()


@pytest.mark.parametrize("how", [signal.SIGKILL, signal.SIGTERM])
def test_a_killed_daemons_clips_go_at_the_next_start(how, tmp_path, quiet_start):
    audio = tmp_path / "audio"
    audio.mkdir()
    others = ["song.wav", "keryx-8.wav", "keryx-0.wav.bak", "xkeryx-0.wav", "keryx-ducked.txt"]
    for name in [*slot_names(), *others]:
        (audio / name).write_bytes(b"x")
    dead = other_daemon(audio)
    dead.send_signal(how)
    dead.wait()
    assert len(list(audio.iterdir())) == RING + len(others)
    quiet_start(audio)
    assert sorted(p.name for p in audio.iterdir()) == sorted(others)


def test_the_folder_is_one_folder_however_a_windows_drive_spells_it(tmp_path):
    held = claim_folder("audio", tmp_path / "Audio")
    assert held is not None
    assert claim_folder("audio", tmp_path / "audio") is None
    held.close()
    again = claim_folder("audio", tmp_path / "audio")
    assert again is not None
    again.close()


@pytest.mark.parametrize("audio", ["", ".", "gone"])
def test_a_folder_that_is_not_a_full_path_is_left_alone(audio, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / SLOT).write_bytes(b"x")
    daemon.remove_slots(Path(audio))
    assert (tmp_path / SLOT).exists()
    assert not socket_path().exists()
