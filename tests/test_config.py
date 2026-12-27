import json
import os

import pytest

from keryx.config import Config, config_dir, may_speak, set_stored


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for key in ("KERYX_ENABLED", "KERYX_VOICE", "KERYX_SPEED", "KERYX_MODEL"):
        monkeypatch.delenv(key, raising=False)


def test_defaults_without_a_file():
    assert Config.load() == Config()


def test_round_trip():
    Config(voice="bm_george", speed=1.2).save()
    cfg = Config.load()
    assert (cfg.voice, cfg.speed) == ("bm_george", 1.2)


def test_unknown_keys_are_ignored():
    config_dir().mkdir(parents=True)
    (config_dir() / "config.json").write_text('{"voice": "am_adam", "colour": "red"}')
    cfg = Config.load()
    assert (cfg.voice, cfg.enabled, cfg.problem) == ("am_adam", True, "")


def test_env_overrides_file(monkeypatch):
    Config(voice="am_adam").save()
    monkeypatch.setenv("KERYX_VOICE", "bf_emma")
    monkeypatch.setenv("KERYX_SPEED", "1.3")
    monkeypatch.setenv("KERYX_ENABLED", "off")
    cfg = Config.load()
    assert (cfg.voice, cfg.speed, cfg.enabled) == ("bf_emma", 1.3, False)


def test_a_bad_env_value_keeps_the_default(monkeypatch, caplog):
    monkeypatch.setenv("KERYX_SPEED", "fast")
    assert Config.load().speed == Config().speed
    [record] = caplog.records
    assert record.levelname == "WARNING"
    assert record.getMessage() == f"KERYX_SPEED='fast' is not a float; using {Config().speed!r}"


def test_duck_apps_come_from_a_comma_separated_env_var(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("KERYX_DUCK_APPS", "Spotify, chrome ,")
    assert Config.load().duck_apps == ["Spotify", "chrome"]


def test_ducking_defaults_to_spotify_at_a_quarter(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("KERYX_DUCK_APPS", raising=False)
    cfg = Config.load()
    assert (cfg.duck_apps, cfg.duck_ratio) == (["Spotify"], 0.25)


@pytest.mark.parametrize(
    ("field", "bad"),
    [("duck_apps", "Spotify"), ("duck_apps", [1, 2]), ("duck_ratio", "half"), ("enabled", "yes")],
)
def test_a_value_of_the_wrong_type_turns_speech_off(tmp_path, monkeypatch, caplog, field, bad):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "keryx").mkdir(exist_ok=True)
    (tmp_path / "keryx" / "config.json").write_text(json.dumps({field: bad}))
    cfg = Config.load(env=False)
    if field != "enabled":
        assert getattr(cfg, field) == getattr(Config(), field)
    assert cfg.enabled is False
    [record] = caplog.records
    assert record.levelname == "WARNING"
    assert record.getMessage() == f"speech is off: {cfg.problem}"
    assert f'"{field}" is not ' in cfg.problem and str(tmp_path) in cfg.problem


def test_a_whole_number_speed_is_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "keryx").mkdir(exist_ok=True)
    (tmp_path / "keryx" / "config.json").write_text('{"speed": 1, "duck_ratio": 0}')
    cfg = Config.load(env=False)
    assert (cfg.speed, cfg.duck_ratio) == (1, 0)


def test_an_env_override_follows_the_defaults_type_not_the_files(monkeypatch):
    config_dir().mkdir(parents=True)
    (config_dir() / "config.json").write_text('{"speed": 1}')
    monkeypatch.setenv("KERYX_SPEED", "1.3")
    assert Config.load().speed == 1.3


def _broken_file(kind):
    """Put a config.json nobody can read settings from in place."""
    path = config_dir() / "config.json"
    path.parent.mkdir(parents=True)
    if kind == "a folder":
        path.mkdir()
    elif kind == "a link to nothing":
        path.symlink_to(path.with_name("gone.json"))
    elif kind == "not permitted":
        if os.geteuid() == 0:
            pytest.skip("root reads anything")
        path.write_text("{}")
        path.chmod(0o000)
    elif isinstance(kind, bytes):
        path.write_bytes(kind)
    else:
        path.write_text(kind)


BROKEN = [
    *("[1, 2]", '"text"', "null", "42", "{broken", "", "[" * 100_000, b"\xff\xfe\x00"),
    *("a folder", "a link to nothing", "not permitted"),
]


@pytest.mark.parametrize("kind", BROKEN, ids=lambda kind: repr(kind)[:12])
def test_a_config_file_that_cannot_be_read_turns_speech_off(kind, monkeypatch, caplog):
    _broken_file(kind)
    # Neither variable may lift it: the file that cannot be read may hold the user's "off".
    monkeypatch.setenv("KERYX_ENABLED", "true")
    cfg = Config.load()
    assert cfg.enabled is False
    assert not may_speak(cfg, "any-session")
    assert str(config_dir() / "config.json") in cfg.problem
    assert f"speech is off: {cfg.problem}" in caplog.text


@pytest.mark.parametrize("kind", BROKEN, ids=lambda kind: repr(kind)[:12])
def test_setting_one_thing_over_a_broken_file_does_not_turn_speech_on(kind):
    _broken_file(kind)
    set_stored(volume=30)
    cfg = Config.load()
    assert (cfg.enabled, cfg.volume, cfg.problem) == (False, 30, "")


def test_no_config_file_is_no_problem():
    assert Config.load() == Config()
    assert Config.load().problem == ""
    config_dir().mkdir(parents=True)
    assert Config.load() == Config()


def test_a_broken_file_does_not_change_the_volume_of_a_line_being_said():
    from keryx.config import volume_reader

    set_stored(volume=30)
    read = volume_reader()
    assert read() == 30
    (config_dir() / "config.json").write_text('{"volume": 3')
    assert read() == 30


def test_the_model_server_is_set_in_the_file_only(monkeypatch, caplog):
    set_stored(ollama_host="http://127.0.0.1:1")
    monkeypatch.setenv("KERYX_OLLAMA_HOST", "http://tester:hunter2@elsewhere:9")
    monkeypatch.setenv("KERYX_MODEL", "other:1b")
    cfg = Config.load()
    assert (cfg.ollama_host, cfg.model) == ("http://127.0.0.1:1", "other:1b")
    assert "KERYX_OLLAMA_HOST is not read" in caplog.text and "hunter2" not in caplog.text


def test_set_stored_writes_only_what_it_is_given():
    config_dir().mkdir(parents=True)
    (config_dir() / "config.json").write_text('{"voice": "am_adam"}')
    set_stored(enabled=False)
    assert json.loads((config_dir() / "config.json").read_text()) == {
        "voice": "am_adam",
        "enabled": False,
    }


def test_set_stored_keeps_a_file_it_cannot_read_beside_the_new_one():
    config_dir().mkdir(parents=True)
    (config_dir() / "config.json").write_text("{broken")
    set_stored(enabled=False)
    assert json.loads((config_dir() / "config.json").read_text()) == {"enabled": False}
    assert (config_dir() / "config.json.bad").read_text() == "{broken"
    # An empty file has nothing to keep, and must not replace what is kept.
    (config_dir() / "config.json").write_text("")
    set_stored(enabled=False)
    assert (config_dir() / "config.json.bad").read_text() == "{broken"


def test_set_stored_does_not_move_an_empty_object_with_whitespace():
    config_dir().mkdir(parents=True)
    (config_dir() / "config.json").write_text("{ \n}\n")
    set_stored(enabled=False)
    assert not (config_dir() / "config.json.bad").exists()


def test_set_stored_survives_a_file_it_may_not_read():
    if os.geteuid() == 0:
        pytest.skip("root reads anything")
    config_dir().mkdir(parents=True)
    path = config_dir() / "config.json"
    path.write_text('{"voice": "am_adam"}')
    path.chmod(0o000)
    set_stored(enabled=False)
    assert json.loads(path.read_text()) == {"enabled": False}
    assert (config_dir() / "config.json.bad").exists()


def test_speaking_signal_defaults_on_and_has_an_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert Config.load().speaking_signal is True
    monkeypatch.setenv("KERYX_SPEAKING_SIGNAL", "off")
    assert Config.load().speaking_signal is False


def _write(tmp_path, monkeypatch, data):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "keryx").mkdir(exist_ok=True)
    (tmp_path / "keryx" / "config.json").write_text(json.dumps(data))


def test_keep_alive_defaults_to_five_minutes():
    assert Config().keep_alive == "5m"
    assert Config.load().keep_alive == "5m"


@pytest.mark.parametrize(
    ("raw", "expected"), [(0, "0"), (300, "300"), (90.5, "90.5"), ("10m", "10m")]
)
def test_keep_alive_from_the_file_is_kept_as_a_string(tmp_path, monkeypatch, raw, expected):
    _write(tmp_path, monkeypatch, {"keep_alive": raw})
    assert Config.load(env=False).keep_alive == expected


def test_keep_alive_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("KERYX_KEEP_ALIVE", "0")
    assert Config.load().keep_alive == "0"


def test_a_keep_alive_env_value_that_is_not_a_duration_is_not_used(tmp_path, monkeypatch, caplog):
    # `keryx status` prints the loaded config, so it must hold the value actually in use.
    monkeypatch.setenv("KERYX_KEEP_ALIVE", "abc")
    with caplog.at_level("WARNING", logger="keryx"):
        assert Config.load().keep_alive == "5m"
    assert "abc" in caplog.text


@pytest.mark.parametrize("bad", [True, False, ["5m"], None, "soon", "5M", "", "nan"])
def test_keep_alive_of_the_wrong_type_falls_back_to_the_default(tmp_path, monkeypatch, bad):
    _write(tmp_path, monkeypatch, {"keep_alive": bad})
    assert Config.load(env=False).keep_alive == "5m"


def test_memory_thresholds_default_to_2048_and_4096():
    cfg = Config.load()
    assert (cfg.min_free_ram_mb, cfg.min_free_vram_mb) == (2048, 4096)


def test_memory_thresholds_load_from_the_file(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch, {"min_free_ram_mb": 1024, "min_free_vram_mb": 0})
    cfg = Config.load(env=False)
    assert (cfg.min_free_ram_mb, cfg.min_free_vram_mb) == (1024, 0)


@pytest.mark.parametrize("bad", [True, 1.5, "2048", None])
def test_a_memory_threshold_of_the_wrong_type_falls_back(tmp_path, monkeypatch, bad):
    _write(tmp_path, monkeypatch, {"min_free_ram_mb": bad})
    assert Config.load(env=False).min_free_ram_mb == 2048


def test_memory_threshold_env_override(monkeypatch):
    monkeypatch.setenv("KERYX_MIN_FREE_RAM_MB", "0")
    assert Config.load().min_free_ram_mb == 0


def test_reply_clips_default_on_and_have_an_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert Config.load().reply_clips is True
    monkeypatch.setenv("KERYX_REPLY_CLIPS", "off")
    assert Config.load().reply_clips is False


def test_reserved_voices_defaults_to_empty_and_loads_from_config(tmp_path, monkeypatch):
    assert Config.load().reserved_voices == []
    _write(tmp_path, monkeypatch, {"reserved_voices": ["am_michael", "bf_emma"]})
    assert Config.load(env=False).reserved_voices == ["am_michael", "bf_emma"]


def test_reserved_voices_env_override(monkeypatch):
    monkeypatch.setenv("KERYX_RESERVED_VOICES", "am_michael,bf_emma")
    assert Config.load().reserved_voices == ["am_michael", "bf_emma"]


@pytest.mark.parametrize("bad", [True, 123, "am_michael", None])
def test_reserved_voices_of_the_wrong_type_falls_back(tmp_path, monkeypatch, bad):
    _write(tmp_path, monkeypatch, {"reserved_voices": bad})
    assert Config.load(env=False).reserved_voices == []


def test_volume_defaults_to_100_and_loads_from_file(tmp_path, monkeypatch):
    assert Config().volume == 100
    assert Config.load().volume == 100
    _write(tmp_path, monkeypatch, {"volume": 50})
    assert Config.load(env=False).volume == 50
    _write(tmp_path, monkeypatch, {"volume": 0})
    assert Config.load(env=False).volume == 0


def test_volume_env_override(monkeypatch):
    monkeypatch.setenv("KERYX_VOLUME", "40")
    assert Config.load().volume == 40


@pytest.mark.parametrize("bad", [True, False, "50", None, float("nan")])
def test_volume_of_the_wrong_type_in_file_falls_back_and_logs(tmp_path, monkeypatch, caplog, bad):
    _write(tmp_path, monkeypatch, {"volume": bad})
    with caplog.at_level("WARNING", logger="keryx"):
        assert Config.load(env=False).volume == 100
    assert "volume" in caplog.text


@pytest.mark.parametrize(("value", "want"), [(-1, 0), (101, 100), (-5.0, 0), (250.7, 100)])
def test_volume_out_of_range_in_file_clamps_and_logs(tmp_path, monkeypatch, caplog, value, want):
    _write(tmp_path, monkeypatch, {"volume": value})
    with caplog.at_level("WARNING", logger="keryx"):
        assert Config.load(env=False).volume == want
    assert "volume" in caplog.text


@pytest.mark.parametrize(("value", "want"), [(50.0, 50), (49.6, 50), (0.0, 0), (100.0, 100)])
def test_volume_as_a_float_in_file_rounds(tmp_path, monkeypatch, caplog, value, want):
    _write(tmp_path, monkeypatch, {"volume": value})
    with caplog.at_level("WARNING", logger="keryx"):
        assert Config.load(env=False).volume == want
    assert caplog.text == ""


@pytest.mark.parametrize(("bad", "want"), [("-1", 0), ("101", 100), ("loud", 100), ("50.5", 100)])
def test_volume_invalid_in_env_falls_back_and_logs(monkeypatch, caplog, bad, want):
    monkeypatch.setenv("KERYX_VOLUME", bad)
    with caplog.at_level("WARNING", logger="keryx"):
        assert Config.load().volume == want
    assert "volume" in caplog.text.lower()


def test_write_raw_replaces_the_file_whole(tmp_path, monkeypatch):
    from keryx.config import config_path, write_raw

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    write_raw({"volume": 10})
    before = config_path().stat().st_ino
    write_raw({"volume": 20})
    # A new file swapped in (os.replace), never the old one emptied and rewritten in place.
    assert config_path().stat().st_ino != before
    assert Config.load(env=False).volume == 20
    assert [p.name for p in config_path().parent.iterdir()] == ["config.json"]


def test_volume_reader_loads_again_only_when_the_file_changes(tmp_path, monkeypatch, caplog):
    from keryx.config import set_stored, volume_reader

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    read = volume_reader()
    assert read() == 100
    set_stored(volume=30, keep_alive="soon")
    with caplog.at_level("WARNING", logger="keryx"):
        assert [read() for _ in range(5)] == [30] * 5
    assert caplog.text.count("keep_alive") == 1
    set_stored(volume=70)
    assert read() == 70


@pytest.mark.parametrize(("value", "want"), [(float("-inf"), 0), (float("inf"), 100)])
def test_volume_infinite_in_file_clamps(tmp_path, monkeypatch, value, want):
    _write(tmp_path, monkeypatch, {"volume": value})
    assert Config.load(env=False).volume == want


def test_write_raw_keeps_a_symlinked_config_and_its_mode(tmp_path, monkeypatch):
    from keryx.config import config_path, write_raw

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    real = tmp_path / "dotfiles" / "keryx.json"
    real.parent.mkdir()
    real.write_text("{}")
    real.chmod(0o644)
    config_path().parent.mkdir(parents=True)
    config_path().symlink_to(real)
    write_raw({"volume": 30})
    assert config_path().is_symlink()
    assert Config.load(env=False).volume == 30
    assert real.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize(
    ("stored", "session", "speaks"),
    [
        (False, "1", False),  # `keryx off` holds for a session that says otherwise
        (False, "0", False),
        (True, "1", True),
        (True, "0", False),  # one session silenced
        (None, "1", True),
        (None, "0", False),
    ],
)
def test_a_sessions_environment_can_turn_speech_off_but_not_on(
    monkeypatch, stored, session, speaks
):
    if stored is not None:
        set_stored(enabled=stored)
    monkeypatch.setenv("KERYX_ENABLED", session)
    assert Config.load().enabled is speaks
