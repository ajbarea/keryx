import errno
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from keryx import __main__ as cli
from keryx import client, version
from keryx.config import Config, cache_dir, config_dir, log_dir, set_stored
from keryx.voices import VoiceSpec, stock


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    # The usual config folder of this test's home, so the daemon has its plain names.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home" / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    for key in ("KERYX_ENABLED", "KERYX_VOICE", "KERYX_MODEL", "KERYX_SPEAK_ONLY"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _no_setup_checks(monkeypatch):
    from keryx import doctor

    monkeypatch.setattr(doctor, "checks", lambda cfg, **_: [])


@pytest.fixture
def sent(monkeypatch):
    calls = {"send": [], "spawn": []}

    def fake_send(req, *a, **k):
        calls["send"].append(req)
        raise FileNotFoundError

    monkeypatch.setattr(client, "send", fake_send)
    monkeypatch.setattr(
        client,
        "send_or_spawn",
        lambda req, *a, **k: calls["spawn"].append(req) or {"ok": True, "version": version()},
    )
    return calls


def run_hook(monkeypatch, event):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    return cli.main(["hook"])


def test_stop_event_spawns_daemon_if_needed(monkeypatch, sent):
    event = {"hook_event_name": "Stop", "session_id": "s", "last_assistant_message": "Done."}
    assert run_hook(monkeypatch, event) == 0
    assert sent["spawn"][0]["op"] == "say"


def test_prompt_submit_spawns_so_the_voice_loads_early(monkeypatch, sent):
    assert run_hook(monkeypatch, {"hook_event_name": "UserPromptSubmit", "session_id": "s"}) == 0
    assert sent["spawn"] == [
        {"op": "prompt", "session": "s", "terminal": "", "source": "", "warm": True}
    ]


def test_session_start_spawns_and_warms(monkeypatch, sent):
    assert run_hook(monkeypatch, {"hook_event_name": "SessionStart", "session_id": "s"}) == 0
    assert sent["spawn"] == [
        {"op": "warm", "version": version(), "session": "s", "terminal": "", "source": ""}
    ]


AGY_FIXTURES = Path(__file__).parent / "fixtures"


def agy_pre_invocation(n: int) -> dict:
    """A real Antigravity PreInvocation payload (captured 11-23, paths scrubbed, the prompt set
    to "say that again"), as the `invocationNum`-th model call of its turn."""
    return json.loads((AGY_FIXTURES / f"agy-pre-invocation-{n}.json").read_text())


def agy_fixture(name: str) -> dict:
    return json.loads((AGY_FIXTURES / f"agy-{name}.json").read_text())


def test_agy_first_pre_invocation_replay_phrase_says_it_again_and_ends_the_turn(
    monkeypatch, capsys
):
    from keryx import client

    sent = []
    monkeypatch.setattr(client, "send", lambda req, *a, **k: sent.append(req) or {"replayed": True})
    event = agy_pre_invocation(0)
    assert run_hook(monkeypatch, event) == 0
    assert [(r["op"], r["session"]) for r in sent] == [("again", event["conversationId"])]
    # The documented way to stop before the model call; no step is left in the conversation.
    assert json.loads(capsys.readouterr().out) == {"terminationBehavior": "terminate"}


def test_agy_replay_with_nothing_to_say_again_reaches_the_model(monkeypatch, sent, capsys):
    from keryx import client

    monkeypatch.setattr(client, "send", lambda req, *a, **k: {"replayed": False})
    assert run_hook(monkeypatch, agy_pre_invocation(0)) == 0
    assert capsys.readouterr().out == ""
    # The model answers: the summarizer loads, as replay-hook does.
    (req,) = sent["spawn"]
    assert req["op"] == "prompt"
    assert req["warm"] is True


def test_agy_later_model_calls_of_a_turn_are_not_prompts(monkeypatch, sent, capsys):
    from keryx import client

    asked = []
    monkeypatch.setattr(
        client, "send", lambda req, *a, **k: asked.append(req) or {"replayed": True}
    )
    assert run_hook(monkeypatch, agy_pre_invocation(1)) == 0
    assert asked == [] and capsys.readouterr().out == ""
    assert sent.get("spawn", []) == []


class ExitedDaemon:
    def __init__(self, status=0):
        self.status = status

    def poll(self):
        return self.status


def test_a_spawned_daemon_that_exits_is_not_waited_on(monkeypatch):
    def no_socket(req, *a, **k):
        raise FileNotFoundError

    monkeypatch.setattr(client, "send", no_socket)
    monkeypatch.setattr(client, "spawn", ExitedDaemon)
    with pytest.raises(FileNotFoundError):
        client.send_or_spawn({"op": "warm"}, wait=30)


def test_a_daemon_that_lost_the_lock_to_a_retiring_one_is_spawned_again(monkeypatch):
    spawned = []
    sends = iter([FileNotFoundError, FileNotFoundError, FileNotFoundError, {"ok": True}])

    def send(req, *a, **k):
        out = next(sends)
        if out is FileNotFoundError:
            raise out
        return out

    def spawn():
        spawned.append(1)
        return ExitedDaemon(client.LOCK_BUSY_EXIT if len(spawned) == 1 else None)

    monkeypatch.setattr(client, "send", send)
    monkeypatch.setattr(client, "spawn", spawn)
    assert client.send_or_spawn({"op": "warm"}, wait=30) == {"ok": True}
    assert len(spawned) == 2


def test_send_or_spawn_spawns_when_lock_file_is_unreadable(monkeypatch):
    lock = client.daemon_lock()
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("123:0")
    lock.chmod(0o000)
    spawned = []

    def send(req, *a, **k):
        if not spawned:
            raise FileNotFoundError
        return {"ok": True}

    monkeypatch.setattr(client, "send", send)
    monkeypatch.setattr(client, "spawn", lambda: spawned.append(1) or ExitedDaemon(None))
    try:
        assert client.send_or_spawn({"op": "warm"}, wait=0.5) == {"ok": True}
        assert len(spawned) == 1
    finally:
        lock.chmod(0o600)


def test_send_or_spawn_spawns_when_filesystem_lacks_flock(monkeypatch):
    import errno
    import fcntl

    lock = client.daemon_lock()
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("123:0")
    real_flock = fcntl.flock

    def flock(fh, op):
        if op & fcntl.LOCK_NB:
            raise OSError(errno.ENOLCK, "no locks available")
        return real_flock(fh, op)

    monkeypatch.setattr(fcntl, "flock", flock)
    spawned = []

    def send(req, *a, **k):
        if not spawned:
            raise FileNotFoundError
        return {"ok": True}

    monkeypatch.setattr(client, "send", send)
    monkeypatch.setattr(client, "spawn", lambda: spawned.append(1) or ExitedDaemon(None))
    assert client.send_or_spawn({"op": "warm"}, wait=0.5) == {"ok": True}
    assert len(spawned) == 1


@pytest.mark.parametrize(
    "reply",
    [
        {"ok": False, "error": "unknown op 'warm'"},  # a 0.1.0 daemon
        {"ok": True, "version": "0.0.9"},
        {"ok": True, "quit": True, "version": "0.0.9"},
    ],
)
def test_session_start_replaces_a_daemon_from_another_version(monkeypatch, reply):
    calls = []
    monkeypatch.setattr(client, "send_or_spawn", lambda req, *a, **k: reply)
    monkeypatch.setattr(client, "replace_daemon", lambda req, rep: calls.append(rep))
    assert run_hook(monkeypatch, {"hook_event_name": "SessionStart", "session_id": "s"}) == 0
    assert calls == [reply]


@pytest.mark.parametrize(
    "reply",
    [
        {"ok": False, "error": "boom"},  # a current daemon that failed this request
        {"ok": False},
        {},  # a reply cut short
    ],
)
def test_session_start_keeps_a_daemon_whose_reply_says_nothing_of_its_age(monkeypatch, reply):
    calls = []
    monkeypatch.setattr(client, "send_or_spawn", lambda req, *a, **k: reply)
    monkeypatch.setattr(client, "replace_daemon", lambda req, rep: calls.append(rep))
    assert run_hook(monkeypatch, {"hook_event_name": "SessionStart", "session_id": "s"}) == 0
    assert calls == []


def test_session_start_keeps_a_current_daemon(monkeypatch):
    calls = []
    monkeypatch.setattr(
        client, "send_or_spawn", lambda req, *a, **k: {"ok": True, "version": version()}
    )
    monkeypatch.setattr(client, "replace_daemon", lambda req, rep: calls.append(rep))
    assert run_hook(monkeypatch, {"hook_event_name": "SessionStart", "session_id": "s"}) == 0
    assert calls == []


def test_replace_daemon_quits_the_old_one_waits_for_its_socket_then_respawns(tmp_path, monkeypatch):
    sock = tmp_path / "k.sock"
    sock.touch()
    sent, respawned = [], []

    def send(req, path=None, *a, **k):
        sent.append(req)
        sock.unlink()  # the old daemon exits on quit
        return {"ok": True, "quit": True}

    monkeypatch.setattr(client, "send", send)
    monkeypatch.setattr(client, "send_or_spawn", lambda req, *a, **k: respawned.append(req))
    client.replace_daemon({"op": "warm", "version": "v"}, {"ok": False}, sock)
    assert sent == [{"op": "quit"}]
    assert respawned == [{"op": "warm", "version": "v"}]


def test_replace_daemon_does_not_quit_a_daemon_already_retiring(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(client, "send", lambda req, *a, **k: sent.append(req))
    monkeypatch.setattr(client, "send_or_spawn", lambda req, *a, **k: None)
    client.replace_daemon({"op": "warm"}, {"ok": True, "quit": True}, tmp_path / "gone.sock")
    assert sent == []


def test_hook_with_no_daemon_to_answer_exits_quietly(monkeypatch):
    def no_daemon(req, *a, **k):
        raise FileNotFoundError

    monkeypatch.setattr(client, "send_or_spawn", no_daemon)
    event = {"hook_event_name": "Stop", "session_id": "s", "last_assistant_message": "Done."}
    assert run_hook(monkeypatch, event) == 0


def test_disabled_hook_does_nothing(monkeypatch, sent):
    Config(enabled=False).save()
    event = {"hook_event_name": "Stop", "last_assistant_message": "Done."}
    assert run_hook(monkeypatch, event) == 0
    assert sent == {"send": [], "spawn": []}


def test_headless_session_does_nothing(monkeypatch, sent):
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "sdk-cli")
    event = {"hook_event_name": "Stop", "last_assistant_message": "Done."}
    assert run_hook(monkeypatch, event) == 0
    assert sent == {"send": [], "spawn": []}


def test_garbage_stdin_is_ignored(monkeypatch, sent):
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    assert cli.main(["hook"]) == 0
    assert sent == {"send": [], "spawn": []}


def test_off_then_on_persists(sent, capsys, monkeypatch):
    unloaded = []
    monkeypatch.setattr(
        "keryx.summarize.OllamaClient.unload", lambda self: unloaded.append(self.model)
    )
    assert cli.main(["off"]) == 0
    assert Config.load().enabled is False
    assert sent["send"] == [{"op": "quit"}]
    assert unloaded == [Config().model]
    assert cli.main(["on"]) == 0
    assert Config.load().enabled is True
    assert sent["spawn"] == [{"op": "warm"}]
    assert "keryx is on" in capsys.readouterr().out


def test_on_off_never_persists_env_overrides(sent, monkeypatch):
    monkeypatch.setattr("keryx.summarize.OllamaClient.unload", lambda self: None)
    monkeypatch.setenv("KERYX_VOICE", "bf_emma")
    cli.main(["off"])
    assert Config.load(env=False).voice == Config().voice


def test_on_off_write_only_the_enabled_key(sent, monkeypatch):
    monkeypatch.setattr("keryx.summarize.OllamaClient.unload", lambda self: None)
    cli.main(["off"])
    assert json.loads((config_dir() / "config.json").read_text()) == {"enabled": False}
    cli.main(["on"])
    assert json.loads((config_dir() / "config.json").read_text()) == {"enabled": True}


def test_on_and_off_work_when_the_config_file_is_broken(sent, monkeypatch, capsys):
    monkeypatch.setattr("keryx.summarize.OllamaClient.unload", lambda self: None)
    config_dir().mkdir(parents=True)
    (config_dir() / "config.json").write_text("[1, 2]")
    assert cli.main(["off"]) == 0
    assert Config.load().enabled is False
    assert cli.main(["on"]) == 0
    assert Config.load().enabled is True


BROKEN = ["{broken", '{"enabled": "no"}', '{"speak_only": {"a": 1}}', '{"volume": "loud"}']


@pytest.mark.parametrize("text", BROKEN)
@pytest.mark.parametrize("command", ["hook", "replay-hook", "say", "voices", "voice"])
def test_nothing_speaks_with_a_broken_config_file(monkeypatch, sent, capsys, text, command):
    config_dir().mkdir(parents=True)
    (config_dir() / "config.json").write_text(text)
    event = {"hook_event_name": "Stop", "session_id": "s", "last_assistant_message": "Done."}
    if command == "replay-hook":
        event = {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "say it again"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    code = cli.main([command, *(["hello"] if command == "say" else [])])
    assert sent == {"send": [], "spawn": []}
    if not command.endswith("hook"):
        assert code == 1 and f"keryx is off: {Config.load().problem}" in capsys.readouterr().err


def test_a_hook_silenced_by_a_broken_config_file_says_so_in_the_log(tmp_path):
    # In a process of its own: a hook sets the log up only then, and has no terminal.
    config_dir().mkdir(parents=True)
    (config_dir() / "config.json").write_text("{broken")
    subprocess.run([sys.executable, "-m", "keryx", "hook"], input="{}", text=True, check=True)
    lines = [json.loads(line) for line in (log_dir() / "daemon.log").read_text().splitlines()]
    [said] = [line for line in lines if line["event"] == "config.invalid"]
    assert said["message"] == f"speech is off: {Config.load().problem}"
    assert said["level"] == "WARN"


def test_a_daemon_started_with_a_broken_config_file_says_so_and_ends(sent):
    config_dir().mkdir(parents=True)
    (config_dir() / "config.json").write_text("{broken")
    subprocess.run([sys.executable, "-m", "keryx", "daemon"], check=True, timeout=60)
    assert '"config.invalid"' in (log_dir() / "daemon.log").read_text()
    assert not (cache_dir() / "keryx.lock").exists()  # before the voice loads


def test_on_does_not_say_on_when_a_wrong_value_keeps_speech_off(sent, capsys):
    config_dir().mkdir(parents=True)
    (config_dir() / "config.json").write_text('{"volume": "loud"}')
    assert cli.main(["on"]) == 1
    said = capsys.readouterr()
    assert "keryx is on" not in said.out and '"volume" is not a whole number' in said.err
    assert sent["spawn"] == []
    assert cli.main(["volume", "40"]) == 0
    assert Config.load().enabled is True


def test_say_while_off_says_so_and_starts_nothing(sent, capsys):
    Config(enabled=False).save()
    assert cli.main(["say", "hello"]) == 1
    assert sent["spawn"] == [] and "keryx is off" in capsys.readouterr().err


def test_say_out_writes_via_daemon_when_running(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(
        client, "send", lambda req, *a, **k: calls.append(req) or {"ok": True, "seconds": 1.2}
    )
    out = tmp_path / "out.wav"
    assert cli.main(["say", "--out", str(out), "Hello slide."]) == 0
    assert len(calls) == 1
    assert calls[0]["op"] == "render"
    assert calls[0]["text"] == "Hello slide."
    assert calls[0]["path"] == str(out.resolve())


def test_say_out_passes_explicit_voice_to_daemon(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(
        client, "send", lambda req, *a, **k: calls.append(req) or {"ok": True, "seconds": 1.2}
    )
    out = tmp_path / "out.wav"
    assert cli.main(["say", "--out", str(out), "--voice", "am_michael", "Hello slide."]) == 0
    assert calls[0]["voice"] == "am_michael"


def test_say_out_falls_back_to_in_process_when_no_daemon(monkeypatch, tmp_path):
    monkeypatch.setattr(client, "send", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError))
    rendered = []

    class MockVoice:
        voice = VoiceSpec(("af_heart",))

        def __init__(self, *a, **k):
            pass

        def has(self, spec):
            return True

    monkeypatch.setattr("keryx.voice.KokoroVoice", MockVoice)
    monkeypatch.setattr(
        "keryx.voice.render_wav",
        lambda text, path, voice, engine, lex: rendered.append((text, path, voice)) or 1.5,
    )
    out = tmp_path / "out.wav"
    assert cli.main(["say", "--out", str(out), "Hello in process."]) == 0
    assert len(rendered) == 1
    assert rendered[0][0] == "Hello in process."
    assert rendered[0][1] == out.resolve()


def test_say_out_stdin_dash(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(
        client, "send", lambda req, *a, **k: calls.append(req) or {"ok": True, "seconds": 1.2}
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("Hello from pipe."))
    out = tmp_path / "out.wav"
    assert cli.main(["say", "--out", str(out), "-"]) == 0
    assert calls[0]["text"] == "Hello from pipe."


def test_say_out_empty_text_fails_and_writes_nothing(tmp_path, capsys):
    out = tmp_path / "empty.wav"
    assert cli.main(["say", "--out", str(out), "   "]) == 1
    assert not out.exists()
    assert "empty text" in capsys.readouterr().err


def test_say_out_bad_option_prints_error(capsys):
    assert cli.main(["say", "--unknown", "hi"]) == 2
    assert "unknown option: --unknown" in capsys.readouterr().err


def test_say_out_unknown_voice_fails_and_writes_nothing(tmp_path, capsys):
    out = tmp_path / "out.wav"
    assert cli.main(["say", "--out", str(out), "--voice", "nonexistent_voice_123", "hello"]) != 0
    assert not out.exists()
    err = capsys.readouterr().err
    assert "unknown voice" in err or "no voice matches" in err


def test_say_out_works_when_keryx_is_off(monkeypatch, tmp_path):
    Config(enabled=False).save()
    calls = []
    monkeypatch.setattr(
        client, "send", lambda req, *a, **k: calls.append(req) or {"ok": True, "seconds": 1.2}
    )
    out = tmp_path / "out.wav"
    assert cli.main(["say", "--out", str(out), "Hello while off."]) == 0
    assert len(calls) == 1


def _stand_in_daemon(sock_path: Path, delay: float, reply: dict, stop_event):
    import socket
    import threading

    sock_path.parent.mkdir(parents=True, exist_ok=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    server.listen(4)
    server.settimeout(0.1)

    def serve():
        try:
            while not stop_event.is_set():
                try:
                    conn, _ = server.accept()
                except TimeoutError:
                    continue
                with conn:
                    client.read_all(conn)
                    if not stop_event.wait(delay):
                        conn.sendall((json.dumps(reply) + "\n").encode())
        finally:
            server.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return thread


def test_say_out_waits_for_a_slow_daemon_without_loading_a_second_model(monkeypatch, tmp_path):
    import threading

    from keryx.config import socket_path

    loaded = []

    def fail_second_model(*a, **k):
        loaded.append(True)
        raise AssertionError("a second voice model was loaded")

    monkeypatch.setattr("keryx.voice.KokoroVoice", fail_second_model)
    stop = threading.Event()
    thread = _stand_in_daemon(socket_path(), 5.5, {"ok": True, "seconds": 5.5}, stop)
    try:
        out = tmp_path / "slow.wav"
        assert cli.main(["say", "--out", str(out), "Several slow sentences."]) == 0
        assert not loaded
        assert client.RENDER_WAIT_SECONDS >= 60
    finally:
        stop.set()
        thread.join(2)


def test_say_out_reports_busy_daemon_instead_of_loading_a_second_model(
    monkeypatch, tmp_path, capsys
):
    import threading

    from keryx.config import socket_path

    monkeypatch.setattr(client, "RENDER_WAIT_SECONDS", 0.3)
    loaded = []

    def fail_second_model(*a, **k):
        loaded.append(True)
        raise AssertionError("a second voice model was loaded")

    monkeypatch.setattr("keryx.voice.KokoroVoice", fail_second_model)
    stop = threading.Event()
    thread = _stand_in_daemon(socket_path(), 2.0, {"ok": True, "seconds": 2.0}, stop)
    try:
        out = tmp_path / "busy.wav"
        assert cli.main(["say", "--out", str(out), "Blocked."]) == 1
        assert not loaded
        err = capsys.readouterr().err
        assert "daemon" in err and ("finish" in err or "busy" in err or "timed out" in err)
        assert f"it may still write {out.resolve()} later" in err
    finally:
        stop.set()
        thread.join(2)


def test_say_out_falls_back_when_socket_path_is_too_long(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / ("c" * 120)))
    rendered = []

    class MockVoice:
        voice = VoiceSpec(("af_heart",))

        def __init__(self, *a, **k):
            pass

        def has(self, spec):
            return True

    monkeypatch.setattr("keryx.voice.KokoroVoice", MockVoice)
    monkeypatch.setattr(
        "keryx.voice.render_wav",
        lambda text, path, voice, engine, lex: rendered.append((text, path, voice)) or 1.0,
    )
    out = tmp_path / "long-sock.wav"
    assert cli.main(["say", "--out", str(out), "Long socket path."]) == 0
    assert len(rendered) == 1


def test_say_out_refuses_second_model_while_daemon_holds_lock_without_socket(
    monkeypatch, tmp_path, capsys
):
    import fcntl

    monkeypatch.setattr(client, "RENDER_WAIT_SECONDS", 0.3)
    loaded = []

    def fail_second_model(*a, **k):
        loaded.append(True)
        raise AssertionError("a second voice model was loaded")

    monkeypatch.setattr("keryx.voice.KokoroVoice", fail_second_model)
    lock = client.daemon_lock()
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        out = tmp_path / "starting.wav"
        assert cli.main(["say", "--out", str(out), "Starting."]) == 1
    assert not loaded
    err = capsys.readouterr().err
    assert "daemon" in err and "[Errno" not in err and "No such file" not in err


def test_say_out_waits_for_starting_daemon_then_renders_via_socket(monkeypatch, tmp_path):
    import fcntl
    import threading
    import time

    from keryx.config import socket_path

    monkeypatch.setattr(client, "RENDER_WAIT_SECONDS", 2.0)
    loaded = []

    def fail_second_model(*a, **k):
        loaded.append(True)
        raise AssertionError("a second voice model was loaded")

    monkeypatch.setattr("keryx.voice.KokoroVoice", fail_second_model)
    lock = client.daemon_lock()
    lock.parent.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    locked = threading.Event()
    server_threads = []

    def start_soon():
        with lock.open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            locked.set()
            time.sleep(0.25)
            server_threads.append(
                _stand_in_daemon(socket_path(), 0.05, {"ok": True, "seconds": 0.5}, stop)
            )
            stop.wait(2.0)

    starter = threading.Thread(target=start_soon, daemon=True)
    starter.start()
    assert locked.wait(2)
    try:
        out = tmp_path / "starting.wav"
        assert cli.main(["say", "--out", str(out), "Hello once ready."]) == 0
        assert not loaded
    finally:
        stop.set()
        starter.join(2)
        for t in server_threads:
            t.join(2)


def test_say_out_shares_one_deadline_between_lock_wait_and_render(monkeypatch, tmp_path):
    import fcntl
    import threading
    import time

    from keryx.config import socket_path

    monkeypatch.setattr(client, "RENDER_WAIT_SECONDS", 0.5)
    loaded = []

    def fail_second_model(*a, **k):
        loaded.append(True)
        raise AssertionError("a second voice model was loaded")

    monkeypatch.setattr("keryx.voice.KokoroVoice", fail_second_model)
    lock = client.daemon_lock()
    lock.parent.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    locked = threading.Event()
    server_threads = []

    def slow_start_and_render():
        with lock.open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            locked.set()
            time.sleep(0.25)
            server_threads.append(
                _stand_in_daemon(socket_path(), 0.5, {"ok": True, "seconds": 0.5}, stop)
            )
            stop.wait(2.0)

    starter = threading.Thread(target=slow_start_and_render, daemon=True)
    starter.start()
    assert locked.wait(2)
    try:
        out = tmp_path / "combined-timeout.wav"
        assert cli.main(["say", "--out", str(out), "Combined wait."]) == 1
        assert not loaded
    finally:
        stop.set()
        starter.join(2)
        for t in server_threads:
            t.join(2)


def test_say_out_falls_back_after_retiring_daemon_releases_lock(monkeypatch, tmp_path):
    import fcntl
    import threading
    import time

    monkeypatch.setattr(client, "RENDER_WAIT_SECONDS", 2.0)
    rendered = []

    class MockVoice:
        voice = VoiceSpec(("af_heart",))

        def __init__(self, *a, **k):
            pass

        def has(self, spec):
            return True

    monkeypatch.setattr("keryx.voice.KokoroVoice", MockVoice)
    monkeypatch.setattr(
        "keryx.voice.render_wav",
        lambda text, path, voice, engine, lex: rendered.append((text, path, voice)) or 1.0,
    )
    lock = client.daemon_lock()
    lock.parent.mkdir(parents=True, exist_ok=True)
    locked = threading.Event()

    def retire():
        with lock.open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            locked.set()
            time.sleep(0.25)

    retiring = threading.Thread(target=retire, daemon=True)
    retiring.start()
    assert locked.wait(2)
    try:
        out = tmp_path / "retire.wav"
        assert cli.main(["say", "--out", str(out), "After retire."]) == 0
        assert len(rendered) == 1
    finally:
        retiring.join(2)


@pytest.mark.parametrize(
    "exc",
    [
        ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
        BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"),
    ],
    ids=["econnreset", "eagain"],
)
def test_say_out_retries_then_succeeds_on_reset_or_full_queue(monkeypatch, tmp_path, exc):
    monkeypatch.setattr(client, "RENDER_WAIT_SECONDS", 2.0)
    monkeypatch.setattr(client, "lock_held", lambda *a, **k: True)
    calls = []

    def flaky_send(req, *a, **k):
        calls.append(req)
        if len(calls) == 1:
            raise exc
        return {"ok": True, "seconds": 0.4}

    monkeypatch.setattr(client, "send", flaky_send)
    monkeypatch.setattr(
        "keryx.voice.KokoroVoice",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("a second voice model was loaded")),
    )
    out = tmp_path / "retry.wav"
    assert cli.main(["say", "--out", str(out), "Retry render."]) == 0
    assert len(calls) == 2


@pytest.mark.parametrize(
    "exc",
    [
        ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
        BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"),
    ],
    ids=["econnreset", "eagain"],
)
def test_say_out_falls_back_in_process_after_reset_or_full_queue_when_daemon_gone(
    monkeypatch, tmp_path, exc
):
    monkeypatch.setattr(client, "RENDER_WAIT_SECONDS", 2.0)
    held = iter([True, False])
    monkeypatch.setattr(client, "lock_held", lambda *a, **k: next(held))
    calls = []

    def failing_send(req, *a, **k):
        calls.append(req)
        raise exc

    monkeypatch.setattr(client, "send", failing_send)
    rendered = []

    class MockVoice:
        voice = VoiceSpec(("af_heart",))

        def __init__(self, *a, **k):
            pass

        def has(self, spec):
            return True

    monkeypatch.setattr("keryx.voice.KokoroVoice", MockVoice)
    monkeypatch.setattr(
        "keryx.voice.render_wav",
        lambda text, path, voice, engine, lex: rendered.append((text, path, voice)) or 1.0,
    )
    out = tmp_path / "fallback.wav"
    assert cli.main(["say", "--out", str(out), "Fallback render."]) == 0
    assert len(calls) == 2
    assert len(rendered) == 1


def test_say_out_falls_back_when_cache_path_is_a_file(monkeypatch, tmp_path):
    cache_file = tmp_path / "not_a_dir"
    cache_file.write_text("x")
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_file))
    rendered = []

    class MockVoice:
        voice = VoiceSpec(("af_heart",))

        def __init__(self, *a, **k):
            pass

        def has(self, spec):
            return True

    monkeypatch.setattr("keryx.voice.KokoroVoice", MockVoice)
    monkeypatch.setattr(
        "keryx.voice.render_wav",
        lambda text, path, voice, engine, lex: rendered.append((text, path, voice)) or 1.0,
    )
    out = tmp_path / "file-cache.wav"
    assert cli.main(["say", "--out", str(out), "File cache path."]) == 0
    assert len(rendered) == 1


def test_say_out_falls_back_when_cache_dir_has_no_access(monkeypatch, tmp_path):
    no_access = tmp_path / "no_access"
    no_access.mkdir(mode=0o000)
    monkeypatch.setenv("XDG_CACHE_HOME", str(no_access))
    rendered = []

    class MockVoice:
        voice = VoiceSpec(("af_heart",))

        def __init__(self, *a, **k):
            pass

        def has(self, spec):
            return True

    monkeypatch.setattr("keryx.voice.KokoroVoice", MockVoice)
    monkeypatch.setattr(
        "keryx.voice.render_wav",
        lambda text, path, voice, engine, lex: rendered.append((text, path, voice)) or 1.0,
    )
    out = tmp_path / "no-access.wav"
    try:
        assert cli.main(["say", "--out", str(out), "No access cache."]) == 0
        assert len(rendered) == 1
    finally:
        no_access.chmod(0o700)


def test_say_out_falls_back_when_daemon_reports_unknown_op(monkeypatch, tmp_path):
    monkeypatch.setattr(
        client, "send", lambda *a, **k: {"ok": False, "error": "unknown op 'render'"}
    )
    rendered = []

    class MockVoice:
        voice = VoiceSpec(("af_heart",))

        def __init__(self, *a, **k):
            pass

        def has(self, spec):
            return True

    monkeypatch.setattr("keryx.voice.KokoroVoice", MockVoice)
    monkeypatch.setattr(
        "keryx.voice.render_wav",
        lambda text, path, voice, engine, lex: rendered.append((text, path, voice)) or 1.0,
    )
    out = tmp_path / "unknown-op.wav"
    assert cli.main(["say", "--out", str(out), "Older daemon."]) == 0
    assert len(rendered) == 1


def test_say_out_falls_back_on_enametoolong(monkeypatch, tmp_path):
    monkeypatch.setattr(
        client,
        "send",
        lambda *a, **k: (_ for _ in ()).throw(OSError(errno.ENAMETOOLONG, "File name too long")),
    )
    rendered = []

    class MockVoice:
        voice = VoiceSpec(("af_heart",))

        def __init__(self, *a, **k):
            pass

        def has(self, spec):
            return True

    monkeypatch.setattr("keryx.voice.KokoroVoice", MockVoice)
    monkeypatch.setattr(
        "keryx.voice.render_wav",
        lambda text, path, voice, engine, lex: rendered.append((text, path, voice)) or 1.0,
    )
    out = tmp_path / "enametoolong.wav"
    assert cli.main(["say", "--out", str(out), "Name too long."]) == 0
    assert len(rendered) == 1


def test_say_normal_speech_plays_via_daemon(sent):
    assert cli.main(["say", "Hello", "world"]) == 0
    assert sent["spawn"][0] == {"op": "say", "kind": "notice", "text": "Hello world"}


def test_status_without_daemon(sent, capsys):
    assert cli.main(["status"]) == 0
    assert '"daemon": "starts with the next reply"' in capsys.readouterr().out
    assert cli.main(["off"]) == 0
    assert cli.main(["status"]) == 0
    assert '"daemon": "not running"' in capsys.readouterr().out


@pytest.mark.parametrize("bad", ["", "x", "  "])
def test_status_explains_the_default_for_a_short_voice(bad, sent, capsys, monkeypatch):
    set_stored(voice=bad)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert '"voice": "af_heart"' in out and "using af_heart" in out
    monkeypatch.setenv("KERYX_VOICE", "bf_emma")
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert '"voice": "bf_emma"' in out and "using af_heart" not in out


def test_status_shows_the_server_the_running_daemon_uses(monkeypatch, capsys):
    from keryx import doctor

    pong = {"ok": True, "version": version(), "ollama_host": "127.0.0.1:9"}
    monkeypatch.setattr(client, "send", lambda *a, **k: pong)
    asked = []
    monkeypatch.setattr(doctor, "checks", lambda cfg, daemon: asked.append(daemon) or [])
    assert cli.main(["status"]) == 0
    assert '"ollama_host": "127.0.0.1:9"' in capsys.readouterr().out
    assert asked == [pong]


def test_status_prints_the_keep_alive_setting(sent, capsys):
    assert cli.main(["status"]) == 0
    assert '"keep_alive": "5m"' in capsys.readouterr().out


def test_unknown_command_prints_usage(capsys):
    assert cli.main(["dance"]) == 2
    assert "keryx hook" in capsys.readouterr().err


@pytest.mark.parametrize("arg", ["all", "-1", "0", "\u00b2"])
def test_voices_refuses_a_bad_count(arg, sent, capsys):
    assert cli.main(["voices", arg]) == 2
    assert sent["spawn"] == []
    assert "usage" in capsys.readouterr().err


def test_voices_plays_the_first_n_on_a_current_daemon(sent):
    assert cli.main(["voices", "3"]) == 0
    assert sent["spawn"][0] == {"op": "ping", "version": version()}
    assert [r["voice"] for r in sent["spawn"][1:]] == ["af_heart", "am_michael", "bf_emma"]


def test_voices_reports_a_refused_voice(monkeypatch, capsys):
    monkeypatch.setattr(
        client,
        "send_or_spawn",
        lambda req, *a, **k: (
            {"ok": True, "version": version()}
            if req["op"] == "ping"
            else {"ok": False, "error": "unknown voice"}
        ),
    )
    assert cli.main(["voices", "1"]) == 0
    assert "unknown voice" in capsys.readouterr().err


def test_voices_while_off_says_so_and_starts_nothing(sent, capsys):
    Config(enabled=False).save()
    assert cli.main(["voices"]) == 1
    assert sent == {"send": [], "spawn": []}
    assert "off" in capsys.readouterr().err


def test_voices_without_a_daemon_reports_it(monkeypatch, capsys):
    def no_daemon(req, *a, **k):
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(client, "send_or_spawn", no_daemon)
    assert cli.main(["voices", "1"]) == 1
    assert "did not answer" in capsys.readouterr().err


def test_voices_speaks_readable_names(sent):
    cli.main(["voices", "1"])
    assert sent["spawn"][1]["text"] == "Voice 1, heart."


def test_every_listed_command_is_in_the_usage_text():
    assert cli.__doc__ is not None
    for cmd in cli.COMMANDS:
        assert cmd in cli.__doc__


def test_a_newer_daemon_is_kept(monkeypatch):
    calls = []
    monkeypatch.setattr(
        client, "send_or_spawn", lambda req, *a, **k: {"ok": True, "version": "999.0.0"}
    )
    monkeypatch.setattr(client, "replace_daemon", lambda req, rep: calls.append(rep))
    assert run_hook(monkeypatch, {"hook_event_name": "SessionStart", "session_id": "s"}) == 0
    assert calls == []


@pytest.mark.parametrize(
    ("theirs", "ours", "expected"),
    [
        ("0.1.1", "0.2.0", True),
        ("0.2.0", "0.2.0", False),
        ("0.10.0", "0.9.0", False),
        (None, "0.2.0", True),
        ("garbage", "0.2.0", True),
        ("0.5.1rc1", "0.5.1rc1", False),
        ("0.5.1rc1", "0.5.1", True),
        ("0.5.1", "0.5.1rc1", False),
        ("0.5.1rc1", "0.5.1rc2", True),
        ("0.5", "0.5.0", False),
        ("0.5.1.post1", "0.5.1", False),
        ("0.5.0", "0.5.1rc1", True),
        ("0.5.1rc9", "0.5.1rc10", True),
        ("0.5.1rc10", "0.5.1rc9", False),
        ("0.5.1+g1", "0.5.1", False),
        ("0.5.1", "0.5.1+g1", False),
        ("0.5.1a2", "0.5.1b1", True),
        ("0.5.1.dev3", "0.5.1rc1", True),
        ("0.5.1rc1.dev2", "0.5.1rc1", True),
        ("0.5.1RC1", "0.5.1", True),
        ("0.5.1-1", "0.5.1.post2", True),
        ("0.5.1.post1.dev1", "0.5.1.post1", True),
        ("0.5.0", "garbage", False),  # an unreadable version of our own retires nothing
    ],
)
def test_older(theirs, ours, expected):
    from keryx import older

    assert older(theirs, ours) is expected


def run_replay(monkeypatch, prompt, reply=None, fail=False):
    sent = []

    def send(req, *a, **k):
        sent.append(req)
        if fail:
            raise FileNotFoundError
        return reply or {}

    monkeypatch.setattr(client, "send", send)
    monkeypatch.setattr("keryx.procs.terminal_id", lambda: "9:1")
    event = {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": prompt}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    return cli.main(["replay-hook"]), sent


def test_a_replay_prompt_that_user_input_carries_is_replayed(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(client, "send", lambda req, *a, **k: sent.append(req) or {"replayed": True})
    monkeypatch.setattr("keryx.procs.terminal_id", lambda: "9:1")
    event = {"hook_event_name": "UserPromptSubmit", "session_id": "s", "user_input": "pardon?"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    assert cli.main(["replay-hook"]) == 0
    assert sent[0]["op"] == "again"
    assert json.loads(capsys.readouterr().out)["decision"] == "block"


def test_a_truncated_daemon_reply_lets_claude_answer(monkeypatch, capsys):
    def send(req, *a, **k):
        raise json.JSONDecodeError("Expecting value", "", 0)

    monkeypatch.setattr(client, "send", send)
    event = {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "say that again"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    assert cli.main(["replay-hook"]) == 0
    assert capsys.readouterr().out == ""


def test_stop_says_what_it_did(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(client, "send", lambda req, *a, **k: sent.append(req) or {"ok": True})
    assert cli.main(["stop"]) == 0
    assert sent == [{"op": "stop"}]
    assert capsys.readouterr().out == "speech stopped\n"


@pytest.mark.parametrize(
    ("failure", "code", "said"),
    [
        (FileNotFoundError(), 0, "keryx is not running"),
        (ConnectionRefusedError(), 0, "keryx is not running"),
        (TimeoutError(), 0, "keryx is busy; speech stops as soon as it is free"),
        (PermissionError("denied"), 1, "could not reach keryx: denied"),
        (json.JSONDecodeError("Expecting value", "", 0), 1, "could not reach keryx: Expecting"),
    ],
)
def test_a_stop_that_gets_no_answer_says_why(monkeypatch, capsys, failure, code, said):
    def send(req, *a, **k):
        raise failure

    monkeypatch.setattr(client, "send", send)
    assert cli.main(["stop"]) == code
    printed = capsys.readouterr()
    assert (printed.err if code else printed.out).startswith(said)


def test_a_truncated_daemon_reply_does_not_fail_the_other_commands(monkeypatch, capsys):
    def send(req, *a, **k):
        raise json.JSONDecodeError("Expecting value", "", 0)

    monkeypatch.setattr(client, "send", send)
    monkeypatch.setattr(client, "send_or_spawn", send)
    assert cli.main(["status"]) == 0
    assert cli.main(["again"]) == 0
    event = {"hook_event_name": "Stop", "session_id": "s", "last_assistant_message": "Done."}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    assert cli.main(["hook"]) == 0


def test_a_replay_nobody_answers_sends_the_prompts_full_request(monkeypatch, capsys):
    rc, sent = run_replay(monkeypatch, "say that again", {"ok": True, "replayed": False})
    assert rc == 0
    again, prompt = sent
    assert again["op"] == "again"
    assert prompt["op"] == "prompt" and prompt["session"] == "s" and prompt["warm"] is True


def test_an_answered_replay_sends_no_prompt_to_record(monkeypatch, capsys):
    _, sent = run_replay(monkeypatch, "say that again", {"ok": True, "replayed": True})
    assert [r["op"] for r in sent] == ["again"]


def test_say_that_again_replays_and_keeps_the_prompt_from_claude(monkeypatch, capsys):
    rc, sent = run_replay(monkeypatch, "say that again", {"ok": True, "replayed": True})
    assert rc == 0
    assert sent == [{"op": "again", "terminal": "9:1", "session": "s"}]
    assert json.loads(capsys.readouterr().out)["decision"] == "block"


@pytest.mark.parametrize(
    ("reply", "fail"), [({"ok": True, "replayed": False}, False), (None, True)]
)
def test_nothing_to_replay_lets_claude_answer(monkeypatch, capsys, reply, fail):
    rc, _ = run_replay(monkeypatch, "say that again", reply, fail)
    assert rc == 0
    assert capsys.readouterr().out == ""


def test_other_prompts_never_reach_the_daemon(monkeypatch, capsys):
    rc, sent = run_replay(monkeypatch, "say that again in Spanish")
    assert (rc, sent, capsys.readouterr().out) == (0, [], "")


def test_replay_is_off_when_keryx_is(monkeypatch, capsys):
    Config(enabled=False).save()
    rc, sent = run_replay(monkeypatch, "say that again", {"ok": True, "replayed": True})
    assert (rc, sent, capsys.readouterr().out) == (0, [], "")


def test_pronounce_sets_lists_and_forgets(monkeypatch, capsys):
    said = []
    monkeypatch.setattr(client, "send", lambda req, *a, **k: said.append(req))
    assert cli.main(["pronounce", "ajsoftworks", "AJ", "soft", "works"]) == 0
    assert said == [{"op": "say", "kind": "notice", "text": "ajsoftworks"}]
    cli.main(["pronounce"])
    assert "ajsoftworks -> AJ soft works" in capsys.readouterr().out
    cli.main(["pronounce", "ajsoftworks"])
    assert "forgot ajsoftworks" in capsys.readouterr().out
    cli.main(["pronounce"])
    assert "no pronunciations yet" in capsys.readouterr().out


def test_again_reports_when_there_is_nothing(monkeypatch, capsys):
    monkeypatch.setattr(client, "send", lambda req, *a, **k: {"ok": True, "replayed": False})
    assert cli.main(["again"]) == 0
    assert "nothing to say again" in capsys.readouterr().out


def test_pronounce_will_not_overwrite_a_file_it_cannot_read(monkeypatch, capsys):
    from keryx.pronounce import lexicon_path

    path = lexicon_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"ajsoftworks": "AJ soft works",}')  # a hand edit with a trailing comma
    monkeypatch.setattr(client, "send", lambda req, *a, **k: None)
    assert cli.main(["pronounce", "keryx", "KEH", "rix"]) == 1
    assert "fix or remove" in capsys.readouterr().err
    assert path.read_text() == '{"ajsoftworks": "AJ soft works",}'


def test_pronounce_treats_case_variants_as_one_word(monkeypatch, capsys):
    from keryx.pronounce import load

    monkeypatch.setattr(client, "send", lambda req, *a, **k: None)
    cli.main(["pronounce", "ajsoftworks", "AJ", "soft", "works"])
    cli.main(["pronounce", "Ajsoftworks", "A", "J", "soft", "works"])
    assert load() == {"Ajsoftworks": "A J soft works"}
    cli.main(["pronounce", "AJSOFTWORKS"])
    assert "forgot Ajsoftworks" in capsys.readouterr().out
    assert load() == {}


def test_the_loudness_default_matches_the_leveler():
    from keryx.loudness import TARGET_LUFS

    assert Config().loudness == TARGET_LUFS


def test_pronounce_refuses_phonemes_kokoro_cannot_voice(monkeypatch, capsys):
    from keryx.pronounce import load

    monkeypatch.setattr(cli.client, "send", lambda request: {"ok": True})
    assert cli.main(["pronounce", "zz", "/t€x/"]) == 1
    assert "no sound for €" in capsys.readouterr().err
    assert "zz" not in load()
    assert cli.main(["pronounce", "techne", "/t\u02c8exni/"]) == 0
    assert load()["techne"] == "/t\u02c8exni/"


def test_status_exits_1_when_a_check_is_missing(monkeypatch, capsys):
    from keryx import doctor

    monkeypatch.setattr(
        doctor, "checks", lambda cfg, **_: [doctor.Check("missing", "uv", "not on PATH")]
    )
    assert cli.main(["status"]) == 1
    assert "missing uv: not on PATH" in capsys.readouterr().out


class _TTY(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture
def voice_daemon(monkeypatch):
    """Record requests; answer ping with our version, set_voice as a successful pin."""
    calls = []

    def spawn(req, *a, **k):
        calls.append(req)
        if req["op"] == "ping":
            return {"ok": True, "version": version()}
        if req["op"] == "set_voice":
            return {"ok": True, "pinned": True}
        return {"ok": True}

    monkeypatch.setattr(client, "send_or_spawn", spawn)
    return calls


def test_voice_sets_the_named_voice(voice_daemon):
    assert cli.main(["voice", "bella"]) == 0
    assert Config.load().voice == "af_bella"
    pinned = [c for c in voice_daemon if c["op"] == "set_voice"]
    assert pinned and pinned[0]["voice"] == "af_bella"


def test_voice_accepts_a_catalogue_number(voice_daemon):
    assert cli.main(["voice", "1"]) == 0
    assert Config.load().voice == "af_heart"


def test_voice_rejects_an_unknown_name(voice_daemon, capsys):
    assert cli.main(["voice", "nope"]) == 2
    assert Config.load().voice == "af_heart"
    assert not any(c["op"] == "set_voice" for c in voice_daemon)
    assert "no voice matches" in capsys.readouterr().err


def test_voice_no_arg_previews_then_waits_for_a_pick(monkeypatch, voice_daemon, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(""))  # not a TTY
    assert cli.main(["voice"]) == 0
    said = [c for c in voice_daemon if c["op"] == "say"]
    assert len(said) == len(stock("af_heart"))
    assert "keryx voice" in capsys.readouterr().out
    assert not any(c["op"] == "set_voice" for c in voice_daemon)


@pytest.mark.parametrize("bad", ["", "x"])
def test_short_voice_falls_back_for_the_catalogue(bad, voice_daemon):
    set_stored(voice=bad)
    assert cli.main(["voices", "1"]) == 0
    assert [c["voice"] for c in voice_daemon if c["op"] == "say"] == ["af_heart"]


@pytest.mark.parametrize("bad", ["", "x"])
def test_short_voice_falls_back_for_the_prompt(bad, monkeypatch, voice_daemon):
    set_stored(voice=bad)
    monkeypatch.setattr("sys.stdin", _TTY(""))
    prompts = []
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "")
    assert cli.main(["voice"]) == 0
    assert "Enter keeps heart" in prompts[0]
    assert json.loads((config_dir() / "config.json").read_text())["voice"] == bad


def test_voice_interactive_pick_sets_it(monkeypatch, voice_daemon):
    monkeypatch.setattr("sys.stdin", _TTY(""))
    monkeypatch.setattr("builtins.input", lambda prompt="": "bella")
    assert cli.main(["voice"]) == 0
    assert Config.load().voice == "af_bella"


def test_voice_blank_pick_keeps_the_current_voice(monkeypatch, voice_daemon):
    monkeypatch.setattr("sys.stdin", _TTY(""))
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    assert cli.main(["voice"]) == 0
    assert Config.load().voice == "af_heart"
    assert not any(c["op"] == "set_voice" for c in voice_daemon)


def test_voice_while_off_says_so(capsys):
    Config(enabled=False).save()
    assert cli.main(["voice"]) == 1
    assert "keryx is off" in capsys.readouterr().err


def test_voice_does_not_persist_a_voice_the_daemon_refuses(monkeypatch):
    """A set_voice rejection must leave config pointing at the old voice (not the refused one)."""

    def spawn(req, *a, **k):
        if req["op"] == "ping":
            return {"ok": True, "version": version()}
        if req["op"] == "set_voice":
            return {"ok": False, "error": "not a selectable voice"}
        return {"ok": True}

    monkeypatch.setattr(client, "send_or_spawn", spawn)
    assert cli.main(["voice", "bella"]) == 1
    assert Config.load().voice == "af_heart"  # unchanged


def test_voice_survives_a_failed_confirmation_line(monkeypatch):
    """The voice is set once set_voice succeeds; a failing confirmation say must not crash."""

    def spawn(req, *a, **k):
        if req["op"] == "ping":
            return {"ok": True, "version": version()}
        if req["op"] == "set_voice":
            return {"ok": True, "pinned": True}
        raise OSError("daemon vanished")  # the confirmation say

    monkeypatch.setattr(client, "send_or_spawn", spawn)
    assert cli.main(["voice", "bella"]) == 0
    assert Config.load().voice == "af_bella"


def test_main_import_does_not_pull_in_voices():
    """The hook path imports __main__; voices.py must stay lazy, off that latency-sensitive path."""
    import subprocess
    import sys

    code = "import keryx.__main__, sys; sys.exit(0 if 'keryx.voices' not in sys.modules else 1)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


def test_speak_only_lets_listed_sessions_speak_and_stops_the_rest(monkeypatch, sent, tmp_path):
    allowed = tmp_path / "orchestrator.session"
    allowed.write_text("heph-1\n")
    assert cli.main(["speak-only", str(allowed), "s-direct"]) == 0
    stop = {"hook_event_name": "Stop", "last_assistant_message": "Done."}
    for session in ("heph-1", "s-direct", "worker", ""):
        run_hook(monkeypatch, {**stop, "session_id": session})
    assert [r["session"] for r in sent["spawn"]] == ["heph-1", "s-direct"]
    # The file is read at each event, so a new id in it speaks at once.
    allowed.write_text("worker\n")
    run_hook(monkeypatch, {**stop, "session_id": "worker"})
    run_hook(monkeypatch, {**stop, "session_id": "heph-1"})
    assert [r["session"] for r in sent["spawn"]][2:] == ["worker"]


def test_speak_only_with_an_unreadable_file_lets_nobody_speak(monkeypatch, sent, tmp_path):
    assert cli.main(["speak-only", str(tmp_path / "missing")]) == 0
    run_hook(
        monkeypatch, {"hook_event_name": "Stop", "session_id": "s", "last_assistant_message": "Hi."}
    )
    assert sent["spawn"] == []


def test_speak_only_everyone_clears_it_and_no_argument_shows_it(monkeypatch, sent, capsys):
    cli.main(["speak-only", "a", "b"])
    capsys.readouterr()
    cli.main(["speak-only"])
    assert capsys.readouterr().out.split() == ["a", "b"]
    cli.main(["speak-only", "--everyone"])
    assert Config.load().speak_only == []
    run_hook(
        monkeypatch, {"hook_event_name": "Stop", "session_id": "z", "last_assistant_message": "Hi."}
    )
    assert sent["spawn"][0]["session"] == "z"
    assert cli.main(["speak-only", "--bogus"]) == 2


def test_a_session_speak_only_leaves_out_never_replays(monkeypatch, sent):
    cli.main(["speak-only", "heph"])
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "worker",
                    "prompt": "say that again",
                }
            )
        ),
    )
    assert cli.main(["replay-hook"]) == 0
    assert sent["send"] == []


def test_speak_only_as_a_plain_string_is_a_list_of_one_not_everyone(monkeypatch, sent, tmp_path):
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "config.json").write_text(json.dumps({"speak_only": "heph"}))
    for session in ("heph", "worker"):
        run_hook(
            monkeypatch,
            {"hook_event_name": "Stop", "session_id": session, "last_assistant_message": "Hi."},
        )
    assert [r["session"] for r in sent["spawn"]] == ["heph"]


def test_speak_only_file_reads_one_id_a_line_and_skips_comments(monkeypatch, sent, tmp_path):
    f = tmp_path / "ids"
    f.write_text("# worker is quiet\n heph # the orchestrator\r\n\n")
    cli.main(["speak-only", str(f)])
    for session in ("heph", "worker", "#"):
        run_hook(
            monkeypatch,
            {"hook_event_name": "Stop", "session_id": session, "last_assistant_message": "Hi."},
        )
    assert [r["session"] for r in sent["spawn"]] == ["heph"]


def test_speak_only_never_reads_a_directory_or_an_oversized_file(monkeypatch, sent, tmp_path):
    from keryx.config import SPEAK_ONLY_FILE_MAX

    big = tmp_path / "big"
    big.write_text("heph\n" + "x" * SPEAK_ONLY_FILE_MAX)
    # A folder in the file (the CLI refuses one) still names nobody.
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "config.json").write_text(json.dumps({"speak_only": [str(tmp_path), str(big)]}))
    run_hook(
        monkeypatch,
        {"hook_event_name": "Stop", "session_id": "heph", "last_assistant_message": "Hi."},
    )
    assert sent["spawn"] == []


def test_speak_only_cli_stores_paths_absolute_and_says_when_a_file_is_missing(
    monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "orchestrator.session").write_text("heph\n")
    assert cli.main(["speak-only", "orchestrator.session", "sub/later", "s-id"]) == 0
    out = capsys.readouterr().out
    assert Config.load().speak_only == [
        str(tmp_path / "orchestrator.session"),
        str(tmp_path / "sub/later"),
        "s-id",
    ]
    assert f"note: {tmp_path / 'sub/later'} is not a file yet" in out
    assert cli.main(["speak-only", ""]) == 2
    assert cli.main(["speak-only", "a", "--everyone"]) == 2


def test_speak_only_says_when_the_environment_overrides_it(monkeypatch, capsys):
    monkeypatch.setenv("KERYX_SPEAK_ONLY", "zzz")
    cli.main(["speak-only", "heph"])
    assert "KERYX_SPEAK_ONLY in the environment overrides this" in capsys.readouterr().out


@pytest.mark.parametrize("value", [5, None, {"a": 1}, ["heph", 5]])
def test_a_malformed_speak_only_lets_nobody_speak(monkeypatch, sent, value):
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "config.json").write_text(json.dumps({"speak_only": value}))
    run_hook(
        monkeypatch,
        {"hook_event_name": "Stop", "session_id": "heph", "last_assistant_message": "Hi."},
    )
    assert sent["spawn"] == []


def test_speak_only_refuses_a_folder_and_strips_spaces(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["speak-only", "."]) == 2
    assert cli.main(["speak-only", " heph "]) == 0
    assert Config.load().speak_only == ["heph"]


def test_a_speak_only_file_of_exactly_the_limit_is_read(monkeypatch, sent, tmp_path):
    from keryx.config import SPEAK_ONLY_FILE_MAX

    f = tmp_path / "ids"
    f.write_bytes(b"heph\n" + b"#" * (SPEAK_ONLY_FILE_MAX - 5))
    assert f.stat().st_size == SPEAK_ONLY_FILE_MAX
    cli.main(["speak-only", str(f)])
    run_hook(
        monkeypatch,
        {"hook_event_name": "Stop", "session_id": "heph", "last_assistant_message": "Hi."},
    )
    assert [r["session"] for r in sent["spawn"]] == ["heph"]


def test_agy_stop_after_keryx_ended_the_turn_says_nothing_again(monkeypatch, sent, tmp_path):
    # agy fires Stop after a PreInvocation terminate (captured 11-23): its transcript's last
    # reply is the previous one, already said, so nothing is sent to be spoken.
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps({"type": "PLANNER_RESPONSE", "content": "The previous reply."})
    )
    event = {**agy_fixture("stop-after-terminate"), "transcriptPath": str(transcript)}
    assert event["terminationReason"] == "TERMINAL_CUSTOM_HOOK"
    assert run_hook(monkeypatch, event) == 0
    assert not [r for r in sent["spawn"] if r.get("text")]


def test_agy_second_turn_starts_again_at_invocation_zero(monkeypatch):
    from keryx import hook

    event = agy_fixture("pre-invocation-turn-2")
    assert event["invocationNum"] == 0
    assert hook.normalize(event)["hook_event_name"] == "UserPromptSubmit"


def test_claude_code_prompt_hook_never_replays_from_the_async_hook(monkeypatch, capsys):
    from keryx import client

    asked = []
    monkeypatch.setattr(
        client, "send", lambda req, *a, **k: asked.append(req) or {"replayed": True}
    )
    monkeypatch.setattr(client, "send_or_spawn", lambda req, *a, **k: {"ok": True})
    event = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "cc-1",
        "prompt": "say that again",
    }
    assert run_hook(monkeypatch, event) == 0
    assert [r for r in asked if r.get("op") == "again"] == []
    assert capsys.readouterr().out == ""


def test_reserve_shows_sets_and_clears_the_reserved_voices(capsys):
    assert cli.main(["reserve"]) == 0
    assert capsys.readouterr().out.strip() == "no voice is reserved"
    assert cli.main(["reserve", "michael", "bf_emma", "am_michael"]) == 0
    out = capsys.readouterr().out
    assert Config.load().reserved_voices == ["am_michael", "bf_emma"]
    assert "reserved: am_michael, bf_emma" in out and "keryx off, then keryx on" in out
    assert "klepsydra gave it that face" in out
    assert cli.main(["reserve"]) == 0
    assert capsys.readouterr().out.strip() == "am_michael, bf_emma"
    assert cli.main(["reserve", "--none"]) == 0
    assert Config.load().reserved_voices == []


def test_reserve_refuses_a_name_that_is_no_voice_and_writes_nothing(capsys):
    cli.main(["reserve", "am_michael"])
    capsys.readouterr()
    assert cli.main(["reserve", "am_michael", "not_a_voice"]) == 2
    assert "not_a_voice is not a voice" in capsys.readouterr().err
    assert Config.load().reserved_voices == ["am_michael"]
    assert cli.main(["reserve", "--bogus"]) == 2


def test_voice_refuses_a_reserved_voice(capsys):
    cli.main(["reserve", "am_michael"])
    capsys.readouterr()
    assert cli.main(["voice", "michael"]) == 2
    assert "am_michael is reserved" in capsys.readouterr().err


def test_status_prints_the_volume_setting(sent, capsys):
    assert cli.main(["status"]) == 0
    assert '"volume": 100' in capsys.readouterr().out


def test_volume_prints_sets_and_persists(capsys):
    assert cli.main(["volume"]) == 0
    assert capsys.readouterr().out.strip() == "100"
    assert cli.main(["volume", "50"]) == 0
    assert "50" in capsys.readouterr().out
    assert Config.load().volume == 50
    assert cli.main(["volume"]) == 0
    assert capsys.readouterr().out.strip() == "50"
    assert cli.main(["volume", "0"]) == 0
    assert Config.load().volume == 0
    assert cli.main(["volume", "100"]) == 0
    assert Config.load().volume == 100


@pytest.mark.parametrize("bad", ["-1", "101", "loud", "50.5", "\u00b2", "", "1_0", "\u0665\u0660"])
def test_volume_refuses_invalid_values(capsys, bad):
    cli.main(["volume", "60"])
    capsys.readouterr()
    assert cli.main(["volume", bad]) == 2
    assert Config.load().volume == 60
    assert capsys.readouterr().err


def test_volume_refuses_extra_arguments(capsys):
    assert cli.main(["volume", "50", "60"]) == 2
    assert "usage" in capsys.readouterr().err


def test_status_prints_no_login(monkeypatch, capsys):
    monkeypatch.setattr(client, "send", lambda *a, **k: {"ok": True, "version": version()})
    set_stored(ollama_host="http://tester:hunter2@box.lan:9")
    cli.main(["status"])
    said = capsys.readouterr().out
    assert "hunter2" not in said and '"ollama_host": "box.lan:9"' in said


def test_volume_holds_whatever_one_session_says(monkeypatch, capsys):
    monkeypatch.setenv("KERYX_VOLUME", "25")
    assert cli.main(["volume", "50"]) == 0
    assert Config.load().volume == 50
    assert "overrides" not in capsys.readouterr().out


def test_the_daemon_takes_no_setting_from_the_session_that_starts_it(monkeypatch):
    from keryx import daemon

    set_stored(voice="am_adam")
    monkeypatch.setenv("KERYX_VOICE", "bf_emma")
    monkeypatch.setenv("KERYX_ENABLED", "false")
    served = []
    monkeypatch.setattr(daemon, "configure_logging", lambda **_: None)
    monkeypatch.setattr(daemon, "serve", lambda cfg: served.append(cfg) or True)
    assert cli.main(["daemon"]) == 0
    assert (served[0].voice, served[0].enabled) == ("am_adam", True)
