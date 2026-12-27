import http.client
import json
import subprocess
import urllib.error

import pytest

from keryx import doctor, version
from keryx.config import Config

TAGS = json.dumps({"models": [{"name": "gemma3:4b"}]}).encode()


def fetch_ok(url: str) -> bytes:
    return TAGS if url.endswith("/api/tags") else b'{"version": "0.12.0"}'


def fetch_down(url: str) -> bytes:
    raise urllib.error.URLError("connection refused")


def which_all(name: str) -> str:
    return f"/usr/bin/{name}"


def env_unset():
    return {}


def env_tuned():
    return {"OLLAMA_KV_CACHE_TYPE": "q8_0", "OLLAMA_FLASH_ATTENTION": "1"}


def env_none():
    return None


def ps_fetch(ps: bytes):
    return lambda url: ps if url.endswith("/api/ps") else fetch_ok(url)


def by_name(found):
    return {c.name: c for c in found}


def lines(found):
    return {c.name: c.status for c in found}


def test_all_present(shipped):
    found = doctor.checks(shipped, which=which_all, fetch=fetch_ok, server_env=env_tuned)
    assert lines(found) == {
        "uv": "ok",
        "powershell.exe": "ok",
        "ollama": "ok",
        "model": "ok",
        "ollama-memory": "ok",
        "ollama-loaded": "ok",
        "audio-dir": "ok",
    }
    assert doctor.render(found).splitlines()[-1] == "result: ready"
    assert doctor.exit_code(found) == 0


def test_missing_uv_and_powershell():
    found = doctor.checks(Config(), which=lambda _n: None, fetch=fetch_ok, server_env=env_none)
    text = doctor.render(found)
    assert "missing uv: not on PATH" in text
    assert "  fix: curl -LsSf https://astral.sh/uv/install.sh | sh" in text.splitlines()
    assert lines(found)["powershell.exe"] == "missing"
    assert doctor.exit_code(found) == 1


def test_ollama_down_names_serve_or_install():
    found = doctor.checks(Config(), which=which_all, fetch=fetch_down)
    assert lines(found)["ollama"] == "missing" and lines(found)["model"] == "n/a"
    assert "  fix: ollama serve" in doctor.render(found).splitlines()
    no_ollama = doctor.checks(Config(), which=lambda n: None, fetch=fetch_down)
    assert "  fix: curl -fsSL https://ollama.com/install.sh | sh" in doctor.render(no_ollama)
    windows_ollama = doctor.checks(
        Config(),
        which=lambda n: "/mnt/c/Ollama/ollama.exe" if n == "ollama.exe" else None,
        fetch=fetch_down,
    )
    assert "  fix: start the Ollama app in Windows" in doctor.render(windows_ollama)


def test_model_not_pulled():
    found = doctor.checks(
        Config(model="qwen3:8b"), which=which_all, fetch=fetch_ok, server_env=env_none
    )
    assert lines(found)["model"] == "missing"
    assert "  fix: ollama pull qwen3:8b" in doctor.render(found).splitlines()


def test_untagged_model_matches_latest():
    tags = json.dumps({"models": [{"name": "gemma3:latest"}]}).encode()
    found = doctor.checks(
        Config(model="gemma3"),
        which=which_all,
        fetch=lambda u: tags if u.endswith("/api/tags") else b"{}",
        server_env=env_none,
    )
    assert lines(found)["model"] == "ok"


def test_no_model_skips_ollama():
    found = doctor.checks(Config(model=""), which=which_all, fetch=fetch_down)
    assert lines(found)["ollama"] == "n/a" and lines(found)["model"] == "n/a"


def test_the_shipped_audio_dir_is_on_a_windows_drive(shipped):
    found = doctor.checks(shipped, which=which_all, fetch=fetch_ok, server_env=env_none)
    assert lines(found)["audio-dir"] == "ok"


def test_audio_dir_off_a_windows_drive():
    found = doctor.checks(
        Config(audio_dir="/tmp/keryx"), which=which_all, fetch=fetch_ok, server_env=env_none
    )
    assert lines(found)["audio-dir"] == "missing"


def test_audio_dir_names_source_and_persistent_fix(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "keryx").mkdir(parents=True)
    (tmp_path / "keryx" / "config.json").write_text('{"audio_dir": "/tmp/custom"}')
    found_cfg = doctor.checks(
        Config(audio_dir="/tmp/custom"), which=which_all, fetch=fetch_ok, server_env=env_none
    )
    cfg_file = tmp_path / "keryx" / "config.json"
    assert str(cfg_file) in by_name(found_cfg)["audio-dir"].detail
    want = f'fix: set "audio_dir": "{doctor.DEFAULT_AUDIO_DIR}" in {cfg_file}'
    assert by_name(found_cfg)["audio-dir"].fixes[0] == want


def test_non_object_tags_payload_is_not_a_traceback():
    found = doctor.checks(
        Config(),
        which=which_all,
        fetch=lambda u: b"[]" if u.endswith("/api/tags") else b"{}",
        server_env=env_none,
    )
    assert lines(found)["ollama"] == "missing"
    assert doctor.exit_code(found) == 1


def test_http_errors_are_a_missing_ollama_not_a_traceback():
    def bad_status(url: str) -> bytes:
        raise http.client.BadStatusLine("SSH-2.0")

    def bad_port(url: str) -> bytes:
        raise http.client.InvalidURL("nonnumeric port: 'abc'")

    for fetch in (bad_status, bad_port):
        found = doctor.checks(Config(), which=which_all, fetch=fetch)
        assert lines(found)["ollama"] == "missing"
        assert "  fix: ollama serve" in doctor.render(found).splitlines()


def run_memory(env, ps=b'{"models": []}', model="gemma3:4b"):
    found = doctor.checks(Config(model=model), which=which_all, fetch=ps_fetch(ps), server_env=env)
    return found, by_name(found)


def test_unset_server_env_is_optional_with_the_drop_in_fix():
    found, got = run_memory(env_unset)
    assert got["ollama-memory"].status == "optional"
    assert got["ollama-memory"].detail == (
        "kv_cache=f16 (unset), flash_attention=auto (unset), keep_alive=5m (unset)"
    )
    text = doctor.render(found).splitlines()
    assert (
        "optional ollama-memory: kv_cache=f16 (unset), flash_attention=auto (unset),"
        " keep_alive=5m (unset)" in text
    )
    assert (
        "  fix: sudo systemctl edit ollama  # add OLLAMA_KV_CACHE_TYPE=q8_0 and"
        " OLLAMA_FLASH_ATTENTION=1; see docs/troubleshooting.md#ollama-server-memory"
    ) in text
    assert text[-1] == "result: ready"
    assert doctor.exit_code(found) == 0


def test_kv_cache_without_flash_attention_is_still_optional():
    _, got = run_memory(lambda: {"OLLAMA_KV_CACHE_TYPE": "q8_0"})
    assert got["ollama-memory"].status == "optional"


def test_tuned_server_env_is_ok_and_shows_values():
    env = {**env_tuned(), "OLLAMA_KEEP_ALIVE": "30m"}
    found, got = run_memory(lambda: env)
    assert got["ollama-memory"].status == "ok"
    assert got["ollama-memory"].detail == "kv_cache=q8_0, flash_attention=1, keep_alive=30m"
    assert got["ollama-memory"].fixes == ()
    assert "ok ollama-memory: kv_cache=q8_0, flash_attention=1, keep_alive=30m" in doctor.render(
        found
    )


def test_q4_0_counts_as_tuned():
    _, got = run_memory(lambda: {"OLLAMA_KV_CACHE_TYPE": "q4_0", "OLLAMA_FLASH_ATTENTION": "1"})
    assert got["ollama-memory"].status == "ok"


def test_not_a_systemd_service_is_na():
    _, got = run_memory(env_none)
    assert got["ollama-memory"].status == "n/a"
    assert got["ollama-memory"].detail == (
        "not a systemd service; see the docs for its memory settings"
    )


def test_loaded_models_show_context_and_gpu_gb():
    ps = json.dumps(
        {
            "models": [
                {"name": "gemma3:4b", "context_length": 4096, "size_vram": 3 * 1024**3},
                {"name": "qwen3:8b", "context_length": 8192, "size_vram": int(5.5 * 1024**3)},
            ]
        }
    ).encode()
    found, got = run_memory(env_tuned, ps)
    assert got["ollama-loaded"].status == "ok"
    assert got["ollama-loaded"].detail == (
        "gemma3:4b (context 4096, 3.0 GB GPU), qwen3:8b (context 8192, 5.5 GB GPU)"
    )
    assert "ok ollama-loaded: gemma3:4b (context 4096, 3.0 GB GPU), qwen3:8b" in doctor.render(
        found
    )


def test_no_loaded_models_reads_none():
    _, got = run_memory(env_tuned, b'{"models": []}')
    assert got["ollama-loaded"] == doctor.Check("ok", "ollama-loaded", "none")


def test_ps_failure_is_na():
    def fetch(url: str) -> bytes:
        if url.endswith("/api/ps"):
            raise urllib.error.URLError("boom")
        return fetch_ok(url)

    found = doctor.checks(Config(), which=which_all, fetch=fetch, server_env=env_tuned)
    assert by_name(found)["ollama-loaded"].status == "n/a"
    for bad in (b"not json", b"[]", b'{"models": [1]}'):
        _, got = run_memory(env_tuned, bad)
        assert got["ollama-loaded"].status == "n/a"


def test_memory_checks_skipped_without_a_model_or_ollama():
    for cfg, fetch in ((Config(model=""), fetch_ok), (Config(), fetch_down)):
        found = doctor.checks(cfg, which=which_all, fetch=fetch, server_env=env_unset)
        assert "ollama-memory" not in lines(found)
        assert "ollama-loaded" not in lines(found)


RUNNING = {"ActiveState": "active\n", "EnvironmentFiles": "\n"}


def fake_run(outputs, calls=None):
    """Answer `systemctl show ollama -p <prop> --value` from a dict of prop -> stdout."""

    def run(cmd, **kwargs):
        if calls is not None:
            calls.append((cmd, kwargs))
        prop = cmd[cmd.index("-p") + 1]
        out = outputs[prop] if prop in outputs else RUNNING[prop]
        if isinstance(out, BaseException):
            raise out
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    return run


def test_systemd_env_parses_quoted_values_and_ignores_other_vars():
    calls = []
    run = fake_run(
        {
            "LoadState": "loaded\n",
            "Environment": (
                'PATH=/usr/local/bin:/my dir/bin "OLLAMA_KV_CACHE_TYPE=q8_0" '
                "OLLAMA_FLASH_ATTENTION=1 'OLLAMA_KEEP_ALIVE=10m' OLLAMAX=no\n"
            ),
        },
        calls,
    )
    assert doctor._systemd_env(run) == {
        "OLLAMA_KV_CACHE_TYPE": "q8_0",
        "OLLAMA_FLASH_ATTENTION": "1",
        "OLLAMA_KEEP_ALIVE": "10m",
    }
    assert all(kw["timeout"] == 2 for _, kw in calls)
    assert calls[0][0][:3] == ["systemctl", "show", "ollama"]


def test_systemd_env_unit_with_no_environment_is_empty_dict():
    run = fake_run({"LoadState": "loaded\n", "Environment": "\n"})
    assert doctor._systemd_env(run) == {}


def test_systemd_env_missing_unit_is_none():
    run = fake_run({"LoadState": "not-found\n", "Environment": "\n"})
    assert doctor._systemd_env(run) is None


def test_systemd_env_failures_are_none():
    for exc in (
        FileNotFoundError("systemctl"),
        subprocess.TimeoutExpired("systemctl", 2),
        PermissionError("denied"),
    ):
        assert doctor._systemd_env(fake_run({"LoadState": exc, "Environment": exc})) is None

    def failing(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no bus")

    assert doctor._systemd_env(failing) is None


def test_systemd_env_unparseable_quoting_is_none():
    run = fake_run({"LoadState": "loaded\n", "Environment": 'OLLAMA_X="unterminated\n'})
    assert doctor._systemd_env(run) is None


@pytest.mark.parametrize("off", ["0", "false", "False", "f"])
def test_a_quantized_cache_with_flash_attention_off_is_missing(off):
    # llama.cpp refuses a quantized V cache without flash attention, so no model loads.
    found, got = run_memory(lambda: {"OLLAMA_KV_CACHE_TYPE": "q8_0", "OLLAMA_FLASH_ATTENTION": off})
    assert got["ollama-memory"].status == "missing"
    assert "no model can load" in got["ollama-memory"].detail
    assert doctor.exit_code(found) == 1


@pytest.mark.parametrize("on", ["1", "true", "t", "yes"])
def test_flash_attention_is_on_for_anything_ollama_does_not_read_as_false(on):
    _, got = run_memory(lambda: {"OLLAMA_KV_CACHE_TYPE": "Q8_0", "OLLAMA_FLASH_ATTENTION": on})
    assert got["ollama-memory"].status == "ok"


def test_a_remote_ollama_is_not_judged_by_the_local_unit():
    def env():
        raise AssertionError("read the local unit for a remote server")

    found = doctor.checks(
        Config(ollama_host="http://gpubox.lan:11434"),
        which=which_all,
        fetch=fetch_ok,
        server_env=env,
    )
    assert by_name(found)["ollama-memory"].status == "n/a"


def test_a_stopped_unit_is_not_the_server_that_answered():
    run = fake_run({"LoadState": "loaded\n", "ActiveState": "inactive\n", "Environment": "\n"})
    assert doctor._systemd_env(run) is None


def test_environment_files_override_environment(tmp_path):
    env_file = tmp_path / "ollama.env"
    env_file.write_text('# tuned\nOLLAMA_KV_CACHE_TYPE="q8_0"\n\nOLLAMA_FLASH_ATTENTION=1\n')
    run = fake_run(
        {
            "LoadState": "loaded\n",
            "Environment": "OLLAMA_KV_CACHE_TYPE=f16\n",
            "EnvironmentFiles": f"{env_file} (ignore_errors=no) /missing.env (ignore_errors=yes)\n",
        }
    )
    assert doctor._systemd_env(run) == {
        "OLLAMA_KV_CACHE_TYPE": "q8_0",
        "OLLAMA_FLASH_ATTENTION": "1",
    }


def test_an_unreadable_environment_file_is_named(tmp_path):
    hidden = tmp_path / "root-only.env"
    hidden.write_text("OLLAMA_KV_CACHE_TYPE=q8_0\n")
    hidden.chmod(0)
    run = fake_run(
        {
            "LoadState": "loaded\n",
            "Environment": "\n",
            "EnvironmentFiles": f"{hidden} (ignore_errors=no)\n",
        }
    )
    try:
        env = doctor._systemd_env(run)
    finally:
        hidden.chmod(0o600)
    _, got = run_memory(lambda: env)
    assert str(hidden) in got["ollama-memory"].detail


@pytest.mark.parametrize(
    ("host", "local"),
    [
        ("http://localhost:11434", True),
        ("http://LOCALHOST.:11434", True),
        ("http://127.0.0.2:11434", True),
        ("http://0.0.0.0:11434", True),
        ("http://[::1]:11434", True),
        ("http://gpubox.lan:11434", False),
        ("http://10.0.0.5:11434", False),
    ],
)
def test_only_a_local_host_reads_the_local_unit(host, local):
    found = doctor.checks(
        Config(ollama_host=host), which=which_all, fetch=fetch_ok, server_env=env_tuned
    )
    assert (by_name(found)["ollama-memory"].status == "ok") is local


def test_environment_file_paths_may_hold_spaces(tmp_path):
    spaced = tmp_path / "my env.conf"
    spaced.write_text("OLLAMA_KV_CACHE_TYPE=q8_0\n")
    other = tmp_path / "b.env"
    other.write_text("OLLAMA_FLASH_ATTENTION=1\n")
    run = fake_run(
        {
            "LoadState": "loaded\n",
            "Environment": "\n",
            "EnvironmentFiles": f"{spaced} (ignore_errors=yes) {other} (ignore_errors=no)\n",
        }
    )
    assert doctor._systemd_env(run) == {
        "OLLAMA_KV_CACHE_TYPE": "q8_0",
        "OLLAMA_FLASH_ATTENTION": "1",
    }


def test_a_broken_config_file_is_missing_with_its_reason():
    from keryx.config import config_path

    config_path().parent.mkdir(parents=True)
    config_path().write_text('{"voice": 5}')
    cfg = Config.load()
    found = doctor.checks(cfg, which=which_all, fetch=fetch_ok, server_env=env_none)
    assert lines(found)["config"] == "missing"
    assert '"voice" is not text' in by_name(found)["config"].detail
    assert "speech is off" in by_name(found)["config"].detail
    assert str(config_path()) in by_name(found)["config"].fixes[0]


@pytest.mark.parametrize("address", ["http://tester:hunter2@box.lan:9", "http://127.0.0.1:hunter2"])
@pytest.mark.parametrize("answer", ["up", "refused", "cannot be read"])
def test_no_line_holds_the_login_of_an_address(address, answer):
    def fetch(url):
        if answer == "refused":
            raise urllib.error.URLError(f"no route to {address}")
        if answer == "cannot be read":
            raise http.client.InvalidURL(f"nonnumeric port: {address}")
        return fetch_ok(url)

    found = doctor.checks(
        Config(ollama_host=address), which=which_all, fetch=fetch, server_env=env_none
    )
    assert "hunter2" not in doctor.render(found)
    assert "ollama" in by_name(found)


def test_an_older_daemon_is_told_since_it_reads_the_variables():
    def told(daemon):
        found = doctor.checks(
            Config(), daemon=daemon, which=which_all, fetch=fetch_ok, server_env=env_none
        )
        return by_name(found).get("daemon-version")

    old = told({"ok": True, "version": "0.0.1"})
    assert old and "0.0.1" in old.detail and "KERYX_ variables" in old.detail
    assert told({"ok": True, "version": version()}) is None
    assert told(None) is None


def test_variables_that_are_not_read_are_named(monkeypatch):
    def line():
        found = doctor.checks(Config.load(), which=which_all, fetch=fetch_ok, server_env=env_none)
        return by_name(found).get("environment")

    for own in ("KERYX_VOICE", "KERYX_SPEAK_ONLY", "KERYX_ENABLED", "KERYX_LOG_LEVEL"):
        monkeypatch.setenv(own, "x")
    assert line() is None
    monkeypatch.setenv("KERYX_OLLAMA_HOST", "http://tester:hunter2@127.0.0.1:9")
    monkeypatch.setenv("KERYX_SPEED", "")
    named = line()
    assert named and named.status == "optional"
    assert "KERYX_SPEED, KERYX_OLLAMA_HOST are not read" in named.detail
    assert '"speed", "ollama_host" in ' in named.fixes[0] and "config.json" in named.fixes[0]
    assert "hunter2" not in str(named)


CLOUD = ["gemma4:cloud", "gpt-oss:120b-cloud", "me/x:Cloud", "x:7b-CLOUD", " x:cloud "]
HERE = ["gemma3:4b", "cloud", "x-cloud", "gemma4:cloudy", "host-cloud/x", "h:1/x-cloud", ""]


@pytest.mark.parametrize("fetch", [fetch_ok, fetch_down], ids=["up", "down"])
@pytest.mark.parametrize("model", [*CLOUD, *HERE])
def test_a_model_on_ollamas_servers_is_told(model, fetch):
    found = doctor.checks(Config(model=model), which=which_all, fetch=fetch, server_env=env_none)
    line = by_name(found).get("cloud-model")
    assert (line is not None) is (model in CLOUD)
    if line:
        assert line.status == "optional"
        assert model in line.detail and "sent to Ollama's servers" in line.detail


def test_a_cloud_model_under_another_name_is_told():
    """`ollama cp` gives one a name of the user's choice; /api/tags still says where it runs."""
    tags = {"models": [{"name": "mine:latest", "remote_host": "https://ollama.com:443"}]}

    def fetch(url):
        return json.dumps(tags).encode() if url.endswith("/api/tags") else b"{}"

    found = doctor.checks(Config(model="mine"), which=which_all, fetch=fetch, server_env=env_none)
    assert "sent to ollama.com:443" in by_name(found)["cloud-model"].detail
    found = doctor.checks(Config(model="other"), which=which_all, fetch=fetch, server_env=env_none)
    assert "cloud-model" not in by_name(found)


def test_a_daemon_on_another_server_than_the_settings_name_is_told():
    cfg = Config(ollama_host="http://127.0.0.1:1")

    def names(daemon):
        found = doctor.checks(
            cfg, daemon=daemon, which=which_all, fetch=fetch_ok, server_env=env_none
        )
        return by_name(found).get("daemon")

    other = names({"ok": True, "ollama_host": "127.0.0.1:2"})
    assert other and "127.0.0.1:2" in other.detail and "keryx off" in other.fixes[0]
    assert names({"ok": True, "ollama_host": "127.0.0.1:1"}) is None
    assert names({"ok": True}) is None  # a daemon from before it was reported
    assert names(None) is None


def test_a_daemon_on_another_model_than_the_settings_name_is_told():
    def names(daemon, **settings):
        found = doctor.checks(
            Config(**settings), daemon=daemon, which=which_all, fetch=fetch_ok, server_env=env_none
        )
        return by_name(found)

    found = names({"ok": True, "model": "gemma4:cloud"})
    assert "gemma4:cloud" in found["daemon"].detail and "keryx off" in found["daemon"].fixes[0]
    assert "gemma4:cloud" in found["cloud-model"].detail  # still where replies go
    assert "daemon" not in names({"ok": True, "model": Config().model})
    assert "no model" in names({"ok": True, "model": "", "ollama_host": None})["daemon"].detail
    assert "daemon" not in names({"ok": True, "model": "", "ollama_host": None}, model="")
