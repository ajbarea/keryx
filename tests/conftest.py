import os

import pytest

from keryx.config import Config
from keryx.summarize import OllamaClient

# In CI, a skip that ci-skips.toml does not name fails the run.
pytest_plugins = ["ci_skips"]

# Two defaults are the live daemon's own: the audio folder, where a player writes its ducker, a
# speaker its clips, and an exiting daemon deletes them; and the Ollama server, whose model
# `keryx off` unloads. A test gets others, before any module reads them: a folder on a Windows
# drive, as the doctor wants, that is not there, and a port nothing answers on (at ::1, which
# refuses at once; WSL's mirrored network lets a call to a closed port of 127.0.0.1 hang).
SHIPPED = Config()
NOT_LIVE = {
    SHIPPED.audio_dir: "/mnt/z/keryx-tests",
    SHIPPED.ollama_host: "http://[::1]:9",
    OllamaClient("").host: "http://[::1]:9",  # its own default, the same today
}
Config.audio_dir = NOT_LIVE[Config.audio_dir]
Config.ollama_host = NOT_LIVE[Config.ollama_host]
for _made in (Config.__init__, OllamaClient.__init__):
    _made.__defaults__ = tuple(
        NOT_LIVE.get(d, d) if isinstance(d, str) else d for d in _made.__defaults__ or ()
    )


@pytest.fixture
def shipped():
    """The settings keryx ships with, to check. Nothing is started with them."""
    return SHIPPED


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
