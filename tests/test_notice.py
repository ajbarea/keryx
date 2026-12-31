"""What a user sees when a session starts, through the script the hook runs."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from keryx.config import Config, config_path, set_stored, unread_settings, variable
from keryx.doctor import UV_INSTALL

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bin" / "keryx-notice"


def start(event: object = None, **env: str) -> str:
    """The message a session start shows, or ""."""
    given = {"hook_event_name": "SessionStart", "session_id": "s", "source": "startup"}
    done = subprocess.run(
        [str(SCRIPT)],
        input=json.dumps(given if event is None else event),
        env={**os.environ, "CLAUDE_CODE_ENTRYPOINT": "cli", **env},
        capture_output=True,
        text=True,
    )
    assert (done.returncode, done.stderr) == (0, "")
    if not done.stdout:
        return ""
    said = json.loads(done.stdout)
    assert list(said) == ["systemMessage"]
    return said["systemMessage"]


def test_a_variable_that_kept_no_clips_is_told_with_what_to_do():
    path = config_path()
    clips = (
        " Until then, if you use klepsydra, keryx keeps the sound of every spoken reply on this"
        " PC, up to 500 MB of it."
    )
    assert start(KERYX_REPLY_CLIPS="0") == (
        "keryx no longer reads KERYX_REPLY_CLIPS. To keep that setting, create"
        f' {path} with {{"reply_clips": false}}, then run /keryx off and /keryx on.{clips}'
    )
    set_stored(voice="am_adam")
    assert f'add "reply_clips": false to {path}, then' in start(KERYX_REPLY_CLIPS="0")
    set_stored(reply_clips=False)
    assert start(KERYX_REPLY_CLIPS="0") == ""  # done as it said


@pytest.mark.parametrize(
    ("address", "shown"),
    [
        ("http://box:9", '"http://box:9"'),
        ("https://box/", '"https://box/"'),
        ("box:9", '"box:9"'),
        ("http://box:9/?api_key=hunter2", "..."),
        ("http://box:9/hunter2/v1", "..."),
        ("http://h/?e=a@hunter2", "..."),
        ("http://hunter2@box:9", "..."),
    ],
)
def test_an_address_is_shown_only_when_it_is_a_host_and_port(address, shown):
    assert f'{{"ollama_host": {shown}}}' in start(KERYX_OLLAMA_HOST=address)


def test_every_variable_that_now_counts_for_nothing_is_told_without_a_login():
    said = start(
        KERYX_SPEED="1.3", KERYX_DUCK_APPS="a,b", KERYX_OLLAMA_HOST="http://tester:hunter2@box:9"
    )
    assert "KERYX_SPEED, KERYX_OLLAMA_HOST, KERYX_DUCK_APPS" in said
    assert '"speed": 1.3, "ollama_host": ..., "duck_apps": ["a", "b"]' in said
    assert "hunter2" not in said and "clip" not in said


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"KERYX_VOICE": "bf_emma", "KERYX_LOG_LEVEL": "debug"},
        {"KERYX_SPEED": "1.0"},  # what it is anyway
        {"KERYX_SPEED": "fast"},  # never counted
        {"KERYX_SPEED": "nan"},  # the file refuses it too
        {"KERYX_LOUDNESS": "-inf"},
        {"KERYX_REPLY_CLIPS": "0", "KERYX_ENABLED": "false"},
        {"KERYX_REPLY_CLIPS": "0", "KERYX_SPEAK_ONLY": "another"},
        {"KERYX_REPLY_CLIPS": "0", "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"},
    ],
)
def test_a_session_nothing_changed_for_is_told_nothing(env):
    assert start(**env) == ""
    set_stored(voice="am_adam")
    assert start(**env) == ""


def test_a_broken_file_is_told():
    config_path().parent.mkdir(parents=True)
    config_path().write_text("{broken")
    said = start()
    assert said.startswith(f"keryx is silent: {config_path()} is not valid JSON")
    assert "move it away" in said
    config_path().unlink()
    config_path().symlink_to("gone")
    assert "link to a file that is not there" in start()


@pytest.mark.parametrize("event", [[], "x", {}, {"session_id": 5}])
def test_an_odd_event_is_no_error(event):
    assert "KERYX_REPLY_CLIPS" in start(event, KERYX_REPLY_CLIPS="0")


def test_nothing_the_session_brings_along_runs(tmp_path):
    (tmp_path / "json.py").write_text("raise SystemExit(9)")
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        assert "KERYX_SPEED" in start(KERYX_SPEED="1.3", PYTHONPATH=str(tmp_path))
    finally:
        os.chdir(cwd)


def test_a_relative_config_folder_does_not_hide_a_broken_file(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", "conf")
    config_path().parent.mkdir(parents=True)
    config_path().write_text("{broken")
    assert str(tmp_path / ".config") in start()


def test_uv_settings_where_a_session_runs_do_not_count(monkeypatch, tmp_path):
    (tmp_path / "uv.toml").write_text('required-version = "==0.0.1"')
    monkeypatch.chdir(tmp_path)
    assert "KERYX_SPEED" in start(KERYX_SPEED="1.3")


def test_without_a_python_it_is_quiet_and_fetches_none(tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("bash", "uv", "dirname", "readlink"):
        found = shutil.which(name)
        assert found
        (tools / name).symlink_to(found)
    pythons = tmp_path / "pythons"
    env = {"PATH": str(tools), "UV_PYTHON_INSTALL_DIR": str(pythons), "HOME": str(tmp_path)}
    assert start(KERYX_SPEED="1.3", **env) == ""
    assert not pythons.exists() or not [p for p in pythons.iterdir() if p.is_dir()]


def test_without_uv_the_installer_is_named(tmp_path):
    bash = shutil.which("bash")
    assert bash
    done = subprocess.run(
        [bash, str(SCRIPT)], env={"PATH": str(tmp_path)}, capture_output=True, text=True
    )
    assert json.loads(done.stdout) == {"systemMessage": f"keryx needs uv: {UV_INSTALL}"}


def test_the_hook_that_shows_it_is_waited_for_and_not_run_on_clear():
    hooks = json.loads((ROOT / "hooks" / "hooks.json").read_text())["hooks"]["SessionStart"]
    (entry,) = (h for h in hooks if "keryx-notice" in h["hooks"][0]["command"])
    assert "async" not in entry["hooks"][0]  # an async hook's message is not shown
    assert entry["matcher"] == "startup|resume|fork"
    assert not set(unread_settings())
    assert variable("speed") == "KERYX_SPEED" and Config().speed == 1.0
