import os
from pathlib import Path

import pytest

from keryx import daemon
from keryx.config import Config
from keryx.player import WindowsPlayer
from keryx.speaker import Speaker

LIVE_AUDIO = Path(Config().audio_dir)  # where the user's own daemon keeps its clips


@pytest.fixture(autouse=True, scope="session")
def no_inherited_git():
    """Git exports GIT_DIR and more to the hooks it runs; from one, a test's `git init` or
    `git commit` in its own folder would act on the repository being committed to."""
    kept = {k: v for k, v in os.environ.items() if k.startswith("GIT_")}
    for key in kept:
        del os.environ[key]
    yield
    os.environ.update(kept)


@pytest.fixture(autouse=True)
def live_audio_is_never_touched(monkeypatch):
    """`audio_dir` is by default the live daemon's: a player writes its ducker there, a speaker its
    clips, and a daemon that exits deletes them. The check stands here, not in the code under test,
    where it would break along with it."""

    def guard(owner, name):
        real = getattr(owner, name)

        def checked(*args, **kwargs):
            if any(isinstance(a, Path) and a == LIVE_AUDIO for a in (*args, *kwargs.values())):
                pytest.fail(f"{name} was given the live audio folder, {LIVE_AUDIO}")
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, checked)

    guard(daemon, "remove_slots")
    guard(WindowsPlayer, "__init__")
    guard(Speaker, "__init__")


@pytest.fixture(autouse=True)
def outside_a_terminal(monkeypatch):
    """Tests run under a real Claude Code process; keep its pid out of hook requests."""
    monkeypatch.setattr("keryx.hook.terminal_id", lambda: "")


@pytest.fixture(autouse=True)
def private_folders(tmp_path_factory, monkeypatch):
    """Keep every test out of the real cache, state and config folders (the user's logs and
    settings), and out of klepsydra's live records."""
    root = tmp_path_factory.mktemp("xdg")
    monkeypatch.setenv("XDG_CACHE_HOME", str(root / "cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(root / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "config"))
    monkeypatch.setenv("KLEPSYDRA_DIR", str(root / "klepsydra"))


@pytest.fixture(autouse=True)
def no_keryx_env(monkeypatch):
    """Settings come from the test's own config file: no KERYX_* variable from the shell
    (a fleet session exports KERYX_ENABLED, a user may export KERYX_SPEAK_ONLY)."""
    for key in [k for k in os.environ if k.startswith("KERYX_")]:
        monkeypatch.delenv(key)
