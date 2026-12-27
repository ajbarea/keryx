"""keryx speaks without its log when the log's folder cannot be written, and says so."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from keryx import client, doctor
from keryx.config import Config, cache_dir, log_dir, set_stored


def _no_folder_allowed():
    log_dir().parent.parent.mkdir(parents=True)
    log_dir().parent.parent.chmod(0o500)
    return log_dir().parent.parent


def _folder_read_only():
    log_dir().mkdir(parents=True)
    (log_dir() / "daemon.stderr").write_text("old")
    log_dir().chmod(0o500)
    return log_dir()


def _folder_closed_to_all():
    log_dir().mkdir(parents=True)
    log_dir().parent.chmod(0o000)
    return log_dir().parent


def _a_file_in_its_place():
    log_dir().parent.mkdir(parents=True)
    log_dir().write_text("")
    return None


def _log_read_only():
    log_dir().mkdir(parents=True)
    (log_dir() / "daemon.log").mkdir()
    return None


@pytest.fixture(
    params=[_no_folder_allowed, _folder_read_only, _folder_closed_to_all, _a_file_in_its_place]
)
def closed(request):
    if os.geteuid() == 0:
        pytest.skip("root writes anything")
    folder = request.param()
    yield
    if folder is not None:
        folder.chmod(0o700)


def test_a_daemon_starts_and_serves_without_a_log(closed, tmp_path, monkeypatch):
    cache_dir().mkdir(parents=True)
    for old in ("daemon.log", "daemon.stderr"):  # an upgrade moves these to the log folder
        (cache_dir() / old).write_text("old")
    set_stored(audio_dir=str(tmp_path / "audio"))
    popen, seen = subprocess.Popen, {}
    with monkeypatch.context() as m:
        m.setattr(subprocess, "Popen", lambda cmd, **kw: seen.update(kw))
        client.spawn()
    script = Path(__file__).with_name("shortening_daemon.py")
    env = {**seen["env"], "PATH": str(tmp_path)}  # no powershell.exe: nothing can play
    daemon = popen([sys.executable, str(script)], env=env, stderr=subprocess.DEVNULL)
    try:
        for _ in range(200):
            assert daemon.poll() is None, "the daemon ended"
            try:
                assert client.send({"op": "ping"})["ok"]
                break
            except OSError:
                time.sleep(0.05)
        else:
            raise AssertionError("the daemon never answered")
    finally:
        client.quit_daemon(client.OFF_WAIT_SECONDS)
        daemon.wait(20)


def checked() -> dict:
    found = doctor.checks(
        Config(model=""), which=lambda n: n, fetch=lambda u: b"{}", server_env=lambda: None
    )
    return {c.name: c for c in found}


def test_status_says_the_log_cannot_be_written(closed):
    line = checked()["log"]
    assert line.status == "optional" and str(log_dir().parent.parent) in line.detail
    assert "without a log" in line.detail


def test_status_names_a_log_that_is_not_a_file():
    _log_read_only()
    assert "log" in checked()


def test_status_is_silent_about_a_log_that_works():
    assert "log" not in checked()
    assert not log_dir().exists()  # a check writes nothing
    log_dir().mkdir(parents=True)
    (log_dir() / "daemon.log").write_text(json.dumps({}))
    assert "log" not in checked()
