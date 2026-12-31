import http.client
import threading
import time
from collections.abc import Callable

import pytest

from keryx import client
from keryx.config import Config
from keryx.daemon import VERSION, handle, one_at_a_time, request_summary, serve


@pytest.fixture(autouse=True)
def _own_config(tmp_path, monkeypatch):
    """The daemon reads Config.load(); keep the machine's config.json and env out of it."""
    # The usual config folder of this test's home, so the daemon has its plain names.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home" / ".config"))
    monkeypatch.delenv("KERYX_ENABLED", raising=False)


class FakeSpeaker:
    def __init__(self):
        self.submitted = []
        self.stopped = 0
        self.claimed = []
        self.closed = False
        self.fail_render = False

    def submit(self, utt):
        self.submitted.append(utt)

    def stop(self):
        self.stopped += 1

    def claim(self, holder, source, voice=None, face=None):
        self.claimed.append((holder, source, voice) if voice else (holder, source))
        self.faces = [*getattr(self, "faces", []), face]

    def pin(self, holder, label):
        self.pinned = [*getattr(self, "pinned", []), (holder, label)]
        return bool(holder)

    def knows(self, spec):
        return spec.names != ("zz_nope",)

    def again(self, holder):
        self.replays = [*getattr(self, "replays", []), holder]
        return holder == "9:1"

    def render(self, text, path, voice=None):
        self.rendered = [*getattr(self, "rendered", []), (text, path, voice)]
        if getattr(self, "fail_render", False):
            raise RuntimeError("render failed")
        return 2.5

    def close(self, timeout=5.0):
        self.closed = True

    def idle(self):
        return True


def test_handle_say_builds_an_utterance():
    sp = FakeSpeaker()
    reply = handle(
        {"op": "say", "text": "Hi.", "kind": "notice", "session": "s", "source": "r"}, sp
    )
    assert reply == {"ok": True}
    utt = sp.submitted[0]
    assert (utt.text, utt.kind, utt.session, utt.source) == ("Hi.", "notice", "s", "r")


def test_handle_say_carries_an_explicit_voice():
    sp = FakeSpeaker()
    handle({"op": "say", "text": "Hi.", "voice": "af_heart(0.7)+af_bella(0.3)"}, sp)
    assert sp.submitted[0].voice.names == ("af_heart", "af_bella")


@pytest.mark.parametrize("bad", ["af_heart(x)", 5, "a(0)+b(0)", "a(1)+"])
def test_a_bad_voice_is_refused_not_fatal(bad):
    sp = FakeSpeaker()
    assert handle({"op": "say", "text": "Hi.", "voice": bad}, sp)["ok"] is False
    assert sp.submitted == []


def test_a_prompt_and_a_session_start_claim_the_terminals_voice():
    sp = FakeSpeaker()
    handle({"op": "prompt", "session": "s1", "terminal": "9:1", "source": "r"}, sp)
    handle({"op": "prompt", "session": "s3", "source": "r"}, sp)  # outside a terminal
    handle({"op": "warm", "session": "s2", "terminal": "8:1", "source": "q"}, sp, None)
    assert sp.claimed == [("9:1", "r"), ("s3", "r"), ("8:1", "q")]


def test_say_carries_its_terminal():
    sp = FakeSpeaker()
    handle({"op": "say", "text": "Hi.", "session": "s", "terminal": "9:1"}, sp)
    assert sp.submitted[0].terminal == "9:1"


def test_claim_with_requested_voice():
    sp = FakeSpeaker()
    handle(
        {"op": "warm", "session": "s1", "terminal": "9:1", "source": "r", "voice": "bf_alice"},
        sp,
        None,
    )
    handle(
        {"op": "prompt", "session": "s2", "terminal": "9:2", "source": "r", "voice": "am_michael"},
        sp,
    )
    assert sp.claimed == [("9:1", "r", "bf_alice"), ("9:2", "r", "am_michael")]


def test_session_say_with_unknown_voice_falls_back_to_rotation():
    sp = FakeSpeaker()
    reply = handle(
        {"op": "say", "text": "Hi.", "session": "s1", "terminal": "9:1", "voice": "zz_nope"},
        sp,
    )
    assert reply["ok"] is True
    assert sp.submitted[0].voice is None


def test_ping_reports_the_version():
    assert handle({"op": "ping"}, FakeSpeaker())["version"] == VERSION


def test_set_voice_pins_the_requesting_terminal():
    sp = FakeSpeaker()
    reply = handle({"op": "set_voice", "voice": "af_bella", "terminal": "9:1"}, sp)
    assert reply == {"ok": True, "pinned": True}
    assert sp.pinned == [("9:1", "af_bella")]


def test_set_voice_outside_a_terminal_is_ok_but_pins_nothing():
    sp = FakeSpeaker()
    reply = handle({"op": "set_voice", "voice": "af_bella"}, sp)
    assert reply["ok"] is True and reply["pinned"] is False


def test_set_voice_refuses_a_voice_that_is_not_selectable():
    # am_santa is a real Kokoro voice but neither a pool nor a specialty voice, so not a pick.
    reply = handle({"op": "set_voice", "voice": "am_santa", "terminal": "9:1"}, FakeSpeaker())
    assert reply["ok"] is False and "selectable" in reply["error"]


def test_set_voice_accepts_a_specialty_voice():
    reply = handle({"op": "set_voice", "voice": "af_nicole", "terminal": "9:1"}, FakeSpeaker())
    assert reply == {"ok": True, "pinned": True}


@pytest.mark.parametrize("bad", ["zz_nope", ""])
def test_set_voice_refuses_an_unknown_or_malformed_voice(bad):
    assert (
        handle({"op": "set_voice", "voice": bad, "terminal": "9:1"}, FakeSpeaker())["ok"] is False
    )


def test_an_unknown_voice_is_refused_before_it_is_queued():
    sp = FakeSpeaker()
    reply = handle({"op": "say", "text": "Hi.", "voice": "zz_nope"}, sp)
    assert reply["ok"] is False and "zz_nope" in reply["error"]
    assert sp.submitted == []


def test_an_unexpected_error_in_a_request_leaves_the_daemon_serving(running, monkeypatch):
    from keryx import daemon

    sock, _, _ = running

    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(daemon, "handle", boom)
    assert client.send({"op": "ping"}, sock)["ok"] is False
    monkeypatch.undo()
    assert client.send({"op": "ping"}, sock)["ok"] is True


def test_handle_unknown_kind_is_a_reply():
    sp = FakeSpeaker()
    handle({"op": "say", "text": "Hi.", "kind": "shout"}, sp)
    assert sp.submitted[0].kind == "reply"


def test_handle_rejects_empty_text_and_unknown_ops():
    sp = FakeSpeaker()
    assert handle({"op": "say", "text": "  "}, sp)["ok"] is False
    assert handle({"op": "dance"}, sp)["ok"] is False
    assert sp.submitted == []


def test_only_an_asked_for_stop_cuts_speech():
    sp = FakeSpeaker()
    assert handle({"op": "prompt", "session": "s1", "source": "r", "warm": True}, sp) == {
        "ok": True
    }
    assert sp.stopped == 0
    assert handle({"op": "stop"}, sp) == {"ok": True}
    assert sp.stopped == 1


@pytest.mark.parametrize("held_back", [{"prompt": "p1", "warm": True}, {"interrupt": False}])
def test_a_prompt_from_an_older_keryxs_hook_cuts_nothing(held_back):
    from keryx import daemon

    sp = FakeSpeaker()
    warmed = threading.Event()
    old = daemon.current(
        {"op": "stop", "session": "s", "terminal": "9:1", "source": "", **held_back}
    )
    assert isinstance(old, dict)
    # The log names it a prompt too, so a reader does not take it for a cut.
    assert daemon.request_summary(old) == "prompt  0 chars session=s"
    assert handle(old, sp, warmed.set) == {"ok": True}
    assert sp.stopped == 0 and sp.claimed == [("9:1", "")]
    assert warmed.wait(2 if "warm" in held_back else 0.1) is ("warm" in held_back)


def test_only_a_stop_that_names_a_session_is_an_older_hooks_prompt():
    from keryx.daemon import current

    assert current({"op": "stop", "session": "s"}) == {"op": "prompt", "session": "s"}  # 0.1.0
    for other in ({"op": "stop"}, {"op": "say", "session": "s"}, ["stop"], None):
        assert current(other) == other


def test_a_running_daemon_takes_an_older_hooks_stop_for_a_prompt(tmp_path):
    sock = tmp_path / "k.sock"
    sp, t = start_daemon(sock, idle_exit=30)
    client.send({"op": "stop", "session": "s", "terminal": "9:1", "source": "r"}, sock)
    assert sp.stopped == 0
    client.send({"op": "stop"}, sock)
    assert sp.stopped == 1
    client.send({"op": "quit"}, sock)
    t.join(3)


def test_a_prompt_with_warm_loads_the_summarizer():
    warmed = threading.Event()
    handle({"op": "prompt", "session": "s", "warm": True}, FakeSpeaker(), warmed.set)
    assert warmed.wait(2)


def test_a_replay_phrases_prompt_does_not_warm():
    warmed = threading.Event()
    handle({"op": "prompt", "session": "s"}, FakeSpeaker(), warmed.set)
    assert not warmed.wait(0.1)


def test_warm_op_loads_the_summarizer():
    warmed = threading.Event()
    reply = handle({"op": "warm", "version": VERSION}, FakeSpeaker(), warmed.set)
    assert reply == {"ok": True, "version": VERSION}
    assert warmed.wait(2)


def test_warm_without_a_summarizer_is_a_no_op():
    assert handle({"op": "warm"}, FakeSpeaker(), None)["ok"] is True


def test_warm_from_a_newer_version_retires_the_daemon_without_warming():
    warmed = threading.Event()
    sp = FakeSpeaker()
    reply = handle({"op": "warm", "version": "999.0.0"}, sp, warmed.set)
    assert reply["quit"] is True
    assert sp.stopped == 1
    assert not warmed.wait(0.1)


def test_warm_from_an_older_version_does_not_retire_the_daemon():
    reply = handle({"op": "warm", "version": "0.0.1"}, FakeSpeaker(), None)
    assert reply == {"ok": True, "version": VERSION}


def test_one_at_a_time_skips_calls_while_one_runs():
    entered, release = threading.Event(), threading.Event()
    calls = []

    def slow():
        calls.append(1)
        entered.set()
        release.wait(2)

    once = one_at_a_time(slow)
    t = threading.Thread(target=once)
    t.start()
    assert entered.wait(2)
    once()  # skipped: the first call is still running
    release.set()
    t.join(2)
    once()  # runs: the first call finished
    assert calls == [1, 1]


class FakePlayer:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def test_daemon_turned_off_while_starting_exits_before_listening(tmp_path, monkeypatch):
    from keryx import daemon

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("KERYX_ENABLED", raising=False)
    Config(enabled=False).save()
    sp, player = FakeSpeaker(), FakePlayer()
    monkeypatch.setattr(daemon, "build_speaker", lambda cfg, *_: (sp, player, None))
    sock = tmp_path / "k.sock"
    started = time.monotonic()
    serve(Config(audio_dir=str(tmp_path / "audio")), sock, idle_exit=30, poll=0.05)
    assert time.monotonic() - started < 5  # exited, not idled out
    assert not sock.exists()
    assert sp.closed and player.closed


def test_daemon_turned_off_as_it_starts_listening_exits(tmp_path, monkeypatch):
    # `keryx off` saved the setting after the voice loaded but before the socket listened, so
    # its quit found no socket; the check after listen() catches it.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("KERYX_ENABLED", raising=False)
    Config(enabled=False).save()
    sp = FakeSpeaker()
    sock = tmp_path / "k.sock"
    started = time.monotonic()
    serve(Config(), sock, speaker=sp, idle_exit=30, poll=0.05)
    assert time.monotonic() - started < 5  # exited, not idled out
    assert not sock.exists()
    assert sp.closed


def test_request_summary_omits_text():
    assert request_summary({"op": "say", "source": "r", "text": "secret words"}) == "say r 12 chars"
    assert request_summary(None) == "bad request"


def start_daemon(sock, idle_exit):
    """Serve on sock in a thread; return once the daemon answers a ping."""
    sp = FakeSpeaker()
    t = threading.Thread(
        target=serve,
        args=(Config(), sock),
        kwargs={"speaker": sp, "idle_exit": idle_exit, "poll": 0.05},
        daemon=True,
    )
    t.start()
    # The socket file appears at bind(), before listen(): wait for a reply, not the file.
    deadline = time.monotonic() + 3
    last: object = "no reply"
    while True:
        try:
            last = client.send({"op": "ping"}, sock)
            if last["ok"]:
                return sp, t
        except OSError as exc:
            last = exc
        assert time.monotonic() < deadline, f"test daemon never answered a ping: {last!r}"
        time.sleep(0.01)


@pytest.fixture
def running(tmp_path):
    sock = tmp_path / "k.sock"
    sp, t = start_daemon(sock, idle_exit=1.0)
    return sock, sp, t


def test_socket_round_trip(running):
    sock, sp, _ = running
    assert client.send({"op": "ping"}, sock)["ok"] is True
    assert client.send({"op": "say", "text": "Hello."}, sock) == {"ok": True}
    assert sp.submitted[0].text == "Hello."


def test_bad_json_gets_an_error_not_a_crash(running):
    sock, _, _ = running
    import socket as s

    with s.socket(s.AF_UNIX, s.SOCK_STREAM) as c:
        c.connect(str(sock))
        c.sendall(b"{nope")
        c.shutdown(s.SHUT_WR)
        assert b'"ok": false' in client.read_all(c)
    assert client.send({"op": "ping"}, sock)["ok"] is True


def test_idle_daemon_exits_and_cleans_up(running):
    sock, sp, t = running
    t.join(3)
    assert not t.is_alive()
    assert not sock.exists()
    assert sp.closed


def test_send_without_daemon_raises(tmp_path):
    with pytest.raises(OSError):
        client.send({"op": "ping"}, tmp_path / "none.sock")


def test_second_daemon_on_the_same_socket_exits_without_stealing_it(running):
    sock, sp, _ = running
    other = FakeSpeaker()
    started = time.time()
    assert serve(Config(), sock, speaker=other, idle_exit=0.2, poll=0.05) is False
    assert time.time() - started < 1
    assert sock.exists()
    assert client.send({"op": "say", "text": "Still mine."}, sock) == {"ok": True}
    assert sp.submitted[-1].text == "Still mine."
    assert other.submitted == []


def test_quit_stops_speech_and_exits(tmp_path):
    sock = tmp_path / "q.sock"
    sp, t = start_daemon(sock, idle_exit=3600)
    time.sleep(0.2)
    assert t.is_alive()
    assert client.send({"op": "quit"}, sock)["quit"] is True
    t.join(2)
    assert not t.is_alive()
    assert not sock.exists()
    assert sp.stopped == 2  # the quit op, then the exit cleanup
    assert sp.closed


def test_exit_cleanup_deletes_only_keryx_slot_files(tmp_path, monkeypatch):
    from keryx import daemon

    audio = tmp_path / "audio"
    audio.mkdir()
    for name in ("keryx-0.wav", "keryx-7.wav", "song.wav", "0.wav"):
        (audio / name).write_bytes(b"x")
    daemon.remove_slots(audio)
    assert sorted(p.name for p in audio.iterdir()) == ["0.wav", "song.wav"]


def test_a_reply_that_lands_after_the_next_prompt_is_spoken():
    sp = FakeSpeaker()
    handle({"op": "prompt", "session": "s", "source": "r"}, sp)
    handle({"op": "prompt", "session": "s", "source": "r"}, sp)
    assert handle({"op": "say", "text": "Turn one, late.", "session": "s"}, sp) == {"ok": True}
    assert [u.text for u in sp.submitted] == ["Turn one, late."]


def test_again_replays_the_terminals_last_line():
    sp = FakeSpeaker()
    assert handle({"op": "again", "terminal": "9:1", "session": "s"}, sp) == {
        "ok": True,
        "replayed": True,
    }
    assert handle({"op": "again", "session": "s"}, sp)["replayed"] is False
    assert sp.replays == ["9:1", "s"]


@pytest.fixture
def clean_logging(monkeypatch):
    """Let one test set the logger up as a fresh daemon does, then take it all down again."""
    import atexit
    import logging
    import sys
    import threading

    from keryx import applog, daemon

    root = logging.getLogger()
    before = root.handlers[:], root.level
    hooks = sys.excepthook, threading.excepthook
    monkeypatch.setattr(applog, "_current", None)
    yield
    sys.excepthook, threading.excepthook = hooks
    if applog._current is not None:
        atexit.unregister(applog._current._goodbye)
    logging.getLogger("phonemizer").removeFilter(daemon.errors_only)
    for h in root.handlers[:]:
        if h not in before[0]:
            root.removeHandler(h)
            h.close()
    root.setLevel(before[1])


def test_the_daemon_log_is_private_and_bounded(tmp_path, monkeypatch, clean_logging):
    import logging
    import stat

    from keryx import daemon

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    log = tmp_path / "keryx" / "log" / "daemon.log"
    log.parent.mkdir(parents=True)
    log.write_text("old\n")
    log.chmod(0o644)  # left by a version that wrote it world-readable
    monkeypatch.setattr(daemon, "LOG_BYTES", 1000)
    daemon.configure_logging(to_terminal=False)
    for i in range(30):
        logging.getLogger("keryx").info("line %d %s", i, "x" * 40)
    kept = [log, *(log.with_name(f"daemon.log.{n}") for n in range(1, 6))]
    for f in kept:
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
        assert f.stat().st_size <= 1000
    assert not log.with_name("daemon.log.6").exists()


def test_in_the_foreground_the_lines_are_plain_and_there_is_no_file(
    tmp_path, monkeypatch, capsys, clean_logging
):
    import logging

    from keryx import daemon

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    daemon.configure_logging(to_terminal=True)
    logging.getLogger("keryx").warning("could not play it")
    assert "WARN  keryx: could not play it" in capsys.readouterr().err
    assert not (tmp_path / "keryx").exists()


def test_a_spawned_daemon_repeats_no_line_on_stderr(tmp_path, monkeypatch, capsys, clean_logging):
    import logging

    from keryx import daemon

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    daemon.configure_logging(to_terminal=False)
    logging.getLogger("keryx").warning("could not play it")
    assert capsys.readouterr().err == ""


def test_phonemizer_warnings_stay_out_of_the_log(tmp_path, monkeypatch, clean_logging):
    import logging

    from phonemizer.logger import get_logger

    from keryx import daemon

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    daemon.configure_logging(to_terminal=False)
    get_logger()  # what importing the phonemizer does once Kokoro loads: level back to WARNING
    logging.getLogger("phonemizer").warning("words count mismatch on 1 lines")
    logging.getLogger("phonemizer").error("real failure")
    text = (tmp_path / "keryx" / "log" / "daemon.log").read_text()
    assert "mismatch" not in text and "real failure" in text


def test_what_is_said_stays_out_of_the_log_whatever_a_session_asks_kokoro_to_log(
    tmp_path, monkeypatch, capsys, clean_logging
):
    import importlib
    import logging

    from keryx import daemon

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("KERYX_LOG_LEVEL", "debug")
    daemon.configure_logging(to_terminal=False)
    # A session at work on another program may have LOG_LEVEL set, which Kokoro's package reads
    # when it is imported; its debug lines hold each sentence as phonemes.
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    module = importlib.import_module("kokoro_onnx.log")
    monkeypatch.setattr(module.log, "level", module.log.level)
    module._create_logger()
    assert module.log.isEnabledFor(logging.DEBUG)
    module.log.debug("Phonemes: made-up words")
    module.log.warning("no accelerated onnxruntime")
    text = (tmp_path / "keryx" / "log" / "daemon.log").read_text()
    assert "made-up" not in text + capsys.readouterr().err
    assert "no accelerated" in text


def test_a_spawned_daemon_keeps_what_it_writes_to_stderr_in_a_private_file(tmp_path, monkeypatch):
    import stat
    import subprocess

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    err = tmp_path / "keryx" / "log" / "daemon.stderr"
    err.parent.mkdir(parents=True)
    err.write_text("from the last daemon\n")
    seen = {}
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: seen.update(kw))
    client.spawn()
    assert seen["stdout"] == seen["stderr"] and seen["stderr"] != subprocess.DEVNULL
    assert err.read_text() == "" and stat.S_IMODE(err.stat().st_mode) == 0o600
    # The last daemon's words are kept beside it, not overwritten.
    assert (err.parent / "daemon.stderr.1").read_text() == "from the last daemon\n"
    # A second spawn before anything is written to stderr keeps that backup intact and leaves
    # the empty file in place so a retiring daemon writing on exit does not hit an unlinked one.
    with err.open("a") as old_stderr:
        client.spawn()
        old_stderr.write("late crash from retiring daemon\n")
        old_stderr.flush()
    assert err.read_text() == "late crash from retiring daemon\n"
    assert (err.parent / "daemon.stderr.1").read_text() == "from the last daemon\n"


def test_replacing_a_slow_closing_daemon_keeps_its_last_stderr(tmp_path, monkeypatch):
    import fcntl
    import json
    import socket
    import subprocess

    from keryx.config import log_dir, socket_path

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    err = log_dir() / "daemon.stderr"
    err.parent.mkdir(parents=True)
    err.write_text("last error before closing\n")

    lock_path = client.daemon_lock()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    locked = threading.Event()

    def hold_lock():
        with lock_path.open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            locked.set()
            time.sleep(3.0)

    holder = threading.Thread(target=hold_lock, daemon=True)
    holder.start()
    assert locked.wait(2)

    spawns = []
    server_threads = []
    stop_server = threading.Event()

    def serve_once():
        sock = socket_path()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock))
        srv.listen(4)
        srv.settimeout(0.1)
        try:
            while not stop_server.is_set():
                try:
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                with conn:
                    client.read_all(conn)
                    conn.sendall((json.dumps({"ok": True}) + "\n").encode())
                    return
        finally:
            srv.close()

    class Proc:
        def __init__(self, status):
            self._status = status

        def poll(self):
            return self._status

    def fake_popen(cmd, **kw):
        spawns.append(cmd)
        if client.lock_held():
            return Proc(client.LOCK_BUSY_EXIT)
        t = threading.Thread(target=serve_once, daemon=True)
        t.start()
        server_threads.append(t)
        return Proc(None)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    try:
        reply = client.replace_daemon({"op": "warm", "version": "v"}, {"ok": True, "quit": True})
        assert reply == {"ok": True}
        assert len(spawns) == 1
        assert (err.parent / "daemon.stderr.1").read_text() == "last error before closing\n"
    finally:
        stop_server.set()
        holder.join(5)
        for t in server_threads:
            t.join(2)


def test_send_or_spawn_waits_for_held_lock_before_spawning(tmp_path, monkeypatch):
    import fcntl
    import json
    import socket
    import subprocess

    from keryx.config import socket_path

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    lock_path = client.daemon_lock()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    locked = threading.Event()

    def hold_lock():
        with lock_path.open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            locked.set()
            time.sleep(0.5)

    holder = threading.Thread(target=hold_lock, daemon=True)
    holder.start()
    assert locked.wait(2)

    spawns = []
    server_threads = []
    stop_server = threading.Event()

    def serve_once():
        sock = socket_path()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock))
        srv.listen(4)
        srv.settimeout(0.1)
        try:
            while not stop_server.is_set():
                try:
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                with conn:
                    client.read_all(conn)
                    conn.sendall((json.dumps({"ok": True}) + "\n").encode())
                    return
        finally:
            srv.close()

    class Proc:
        def __init__(self, status):
            self._status = status

        def poll(self):
            return self._status

    def fake_popen(cmd, **kw):
        spawns.append(cmd)
        if client.lock_held():
            return Proc(client.LOCK_BUSY_EXIT)
        t = threading.Thread(target=serve_once, daemon=True)
        t.start()
        server_threads.append(t)
        return Proc(None)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    try:
        assert client.send_or_spawn({"op": "warm"}, wait=5.0) == {"ok": True}
        assert len(spawns) == 1
    finally:
        stop_server.set()
        holder.join(5)
        for t in server_threads:
            t.join(2)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_thread_that_dies_is_logged(tmp_path, monkeypatch, clean_logging):
    import threading

    from keryx import daemon

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    daemon.configure_logging(to_terminal=False)

    def boom():
        raise RuntimeError("synth thread died")

    t = threading.Thread(target=boom, name="synth")
    t.start()
    t.join()
    assert "synth thread died" in (tmp_path / "keryx" / "log" / "daemon.log").read_text()


def test_the_daemon_log_is_json_lines(tmp_path, monkeypatch, clean_logging):
    import json
    import logging

    from keryx import daemon

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    daemon.configure_logging(to_terminal=False)
    logging.getLogger("keryx").warning("could not play %s: %s", "slot3.wav", "mci error 326")
    try:
        raise ValueError("bad wav")
    except ValueError:
        logging.getLogger("keryx").exception("could not synthesize %r", "Done.")
    lines = (tmp_path / "keryx" / "log" / "daemon.log").read_text().splitlines()
    start, first, second = (json.loads(line) for line in lines)
    assert start["event"] == "process.start"
    assert (start["service"], start["version"]) == ("keryx", daemon.VERSION)
    assert start["run_id"] == first["run_id"] == second["run_id"]
    assert first["level"] == "WARN" and first["target"] == "keryx"
    assert first["message"] == "could not play slot3.wav: mci error 326"
    assert first["ts"].endswith("Z") and "T" in first["ts"]
    assert second["level"] == "ERROR" and second["exception.type"] == "ValueError"
    assert "ValueError: bad wav" in second["exception.stacktrace"]


def test_logs_from_the_old_cache_folder_move_to_the_state_folder(
    tmp_path, monkeypatch, clean_logging
):
    from keryx import daemon

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    old = tmp_path / "cache" / "keryx"
    old.mkdir(parents=True)
    (old / "daemon.log").write_text("kept\n")
    (old / "daemon.log.1").write_text("older\n")
    daemon.configure_logging(to_terminal=False)
    new = tmp_path / "state" / "keryx" / "log"
    assert (new / "daemon.log").read_text().startswith("kept\n")
    assert (new / "daemon.log.1").read_text() == "older\n"
    assert not (old / "daemon.log").exists()


def test_a_log_already_in_the_state_folder_is_never_replaced(tmp_path, monkeypatch, clean_logging):
    from keryx import daemon

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    old, new = tmp_path / "cache" / "keryx", tmp_path / "state" / "keryx" / "log"
    old.mkdir(parents=True)
    new.mkdir(parents=True)
    (old / "daemon.log").write_text("from an old daemon\n")
    (old / "daemon.log.1").write_text("older\n")
    (new / "daemon.log").write_text("current\n")
    daemon.configure_logging(to_terminal=False)
    assert (new / "daemon.log").read_text().startswith("current\n")
    assert (old / "daemon.log").read_text() == "from an old daemon\n"
    # A file the new folder lacks still moves.
    assert (new / "daemon.log.1").read_text() == "older\n" and not (old / "daemon.log.1").exists()


def test_a_line_that_cannot_be_encoded_is_still_written(tmp_path, monkeypatch, clean_logging):
    import json
    import logging

    from keryx import daemon

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    daemon.configure_logging(to_terminal=False)
    logging.getLogger("keryx").warning("odd text %s", "\udcff")
    _, line = (tmp_path / "keryx" / "log" / "daemon.log").read_text().splitlines()
    assert json.loads(line)["message"] == "odd text \\udcff"


def test_a_spawn_brings_the_old_crash_file_over_before_rotating(tmp_path, monkeypatch):
    import subprocess

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    old = tmp_path / "cache" / "keryx"
    old.mkdir(parents=True)
    (old / "daemon.stderr").write_text("last words of an old daemon\n")
    (old / "daemon.stderr.1").write_text("the daemon before it\n")
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: None)
    client.spawn()
    new = tmp_path / "state" / "keryx" / "log"
    # Moved, then rotated beside the new daemon's empty file, as any previous daemon's is.
    assert (new / "daemon.stderr.1").read_text() == "last words of an old daemon\n"
    assert (new / "daemon.stderr").read_text() == ""
    assert not (old / "daemon.stderr").exists()
    # The older one is left where it was rather than replaced by the rotation.
    assert (old / "daemon.stderr.1").read_text() == "the daemon before it\n"


def test_a_log_that_cannot_move_is_named_and_the_daemon_still_logs(
    tmp_path, monkeypatch, caplog, clean_logging
):
    import logging
    import shutil

    from keryx import daemon

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "cache" / "keryx").mkdir(parents=True)
    (tmp_path / "cache" / "keryx" / "daemon.log").write_text("old\n")

    def refuse(src, dst):
        raise PermissionError(13, "Permission denied", str(dst))

    monkeypatch.setattr(shutil, "move", refuse)
    with caplog.at_level(logging.WARNING):
        daemon.configure_logging(to_terminal=False)
    assert any("could not move" in r.getMessage() for r in caplog.records)
    logging.getLogger("keryx").warning("still logging")
    assert "still logging" in (tmp_path / "state" / "keryx" / "log" / "daemon.log").read_text()
    assert (tmp_path / "cache" / "keryx" / "daemon.log").read_text() == "old\n"


def test_a_request_line_names_its_session():
    from keryx import daemon

    request = {"op": "say", "text": "Done.", "source": "stop", "session": "0b1e5b4e"}
    assert daemon.request_summary(request) == "say stop 5 chars session=0b1e5b4e"
    assert daemon.request_summary({"op": "ping"}) == "ping  0 chars"
    assert daemon.request_facts(request) == {
        "op": "say",
        "chars": 5,
        "source": "stop",
        "session_id": "0b1e5b4e",
    }
    assert daemon.request_facts({"op": "ping"}) == {"op": "ping"}
    assert daemon.request_facts(["not", "a", "request"]) == {}


def test_a_refused_request_is_a_warning_that_says_why(tmp_path, monkeypatch, clean_logging):
    import json

    from keryx import daemon

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    daemon.configure_logging(to_terminal=False)
    sock = tmp_path / "k.sock"
    _, t = start_daemon(sock, idle_exit=30)
    client.send({"op": "say", "text": "All tests pass.", "session": "s1", "source": "r"}, sock)
    client.send({"op": "say", "text": " ", "session": "s1"}, sock)
    client.send({"op": "quit"}, sock)
    t.join(3)
    text = (tmp_path / "keryx" / "log" / "daemon.log").read_text()
    lines = [json.loads(line) for line in text.splitlines()]
    said, refused = (x for x in lines if x.get("op") == "say")
    assert said["event"] == refused["event"] == "request.handled"
    assert (said["level"], said["outcome"]) == ("INFO", "success")
    assert (said["session_id"], said["source"], said["chars"]) == ("s1", "r", 15)
    assert said["duration_ms"] >= 0 and "error" not in said
    assert (refused["level"], refused["outcome"]) == ("WARN", "failure")
    assert refused["error"] == "empty text"
    assert "All tests pass" not in text
    # klepsydra finds the quit by these exact words, and a say by the start of its message.
    assert lines[-1]["event"] == "daemon.quit" and lines[-1]["message"] == "quit requested"
    assert said["message"] == "say r 15 chars session=s1 -> {'ok': True}"


def say(reply_prompt):
    return {"op": "say", "text": "Done.", "session": "s", "prompt": reply_prompt}


def test_set_voice_refuses_a_selectable_voice_this_kokoro_lacks():
    # af_nicole is selectable, but if this Kokoro build lacks it, set_voice must refuse so the
    # CLI never persists a voice that would fall back to the default on restart.
    class Lacking(FakeSpeaker):
        def knows(self, spec):
            return spec.names != ("af_nicole",)

    reply = handle({"op": "set_voice", "voice": "af_nicole", "terminal": "9:1"}, Lacking())
    assert reply["ok"] is False and "available" in reply["error"]


def test_build_speaker_hands_keep_alive_to_the_summarizer(tmp_path, monkeypatch):
    from keryx import daemon

    seen = {}

    class Recorder:
        def __init__(self, model, host="", **kw):
            seen.update(kw)

    monkeypatch.setattr(daemon, "OllamaClient", Recorder)
    speaker, _player, _warm = daemon.build_speaker(
        Config(keep_alive="90s", audio_dir=str(tmp_path / "audio"))
    )
    speaker.close()
    assert seen["keep_alive"] == "90s"


def test_build_speaker_with_keep_alive_zero_skips_prompt_warm_up(tmp_path, monkeypatch):
    from keryx import daemon

    warmed = []

    class Client:
        def __init__(self, *a, **kw):
            pass

        def warm(self):
            warmed.append(True)

    for name, fake in {
        "OllamaClient": Client,
        "Speaker": lambda *a, **kw: None,
        "WindowsPlayer": lambda **kw: None,
        "KokoroVoice": lambda *a: type(
            "V", (), {"voice": type("N", (), {"names": ["x"]}), "has": lambda self, n: True}
        )(),
    }.items():
        monkeypatch.setattr(daemon, name, fake)
    _speaker, _player, warm = daemon.build_speaker(
        Config(keep_alive="0", distinct_voices=False, audio_dir=str(tmp_path / "audio"))
    )
    assert warm is None
    handle({"op": "prompt", "warm": True}, FakeSpeaker(), warm)
    handle({"op": "warm"}, FakeSpeaker(), warm)
    assert warmed == []


def test_ping_carries_the_last_reply_path_when_a_status_is_given():
    reply = handle({"op": "ping"}, FakeSpeaker(), status=lambda: {"last_reply": "model"})
    assert reply["last_reply"] == "model" and reply["ok"] is True


def test_ping_without_a_status_has_no_last_reply():
    assert "last_reply" not in handle({"op": "ping"}, FakeSpeaker())


LONG_REPLY = "I changed the parser to accept trailing commas. " * 12


class _Built:
    """build_speaker with Kokoro, the player and Ollama replaced by fakes."""

    shorten: Callable[[str], str]
    warm: Callable[[], None]

    def __init__(self, monkeypatch, cfg, loaded=False, ram=None, vram=None):
        from keryx import daemon

        self.generated = []
        self.warmed = []
        self.during_warm = None
        self.player_args = {}
        owner = self

        class Client:
            def __init__(self, *a, **kw):
                pass

            def generate(self, prompt, system):
                owner.generated.append(prompt)
                return "Parser fixed."

            def warm(self):
                owner.warmed.append(True)
                if owner.during_warm:
                    owner.during_warm()

        class Sp:
            def __init__(self, shorten, *a, **kw):
                owner.shorten = shorten

        for name, fake in {
            "OllamaClient": Client,
            "Speaker": Sp,
            "WindowsPlayer": self.player_args.update,
            "KokoroVoice": lambda *a: type(
                "V", (), {"voice": type("N", (), {"names": ["x"]}), "has": lambda self, n: True}
            )(),
            "model_loaded": lambda host, model, fetch=None: loaded,
            "mem_available_mb": lambda: ram,
            "gpu_free_mb": lambda: vram,
        }.items():
            monkeypatch.setattr(daemon, name, fake)
        self.state = {}
        _speaker, _player, warm = daemon.build_speaker(cfg, self.state)
        assert warm is not None
        self.warm = warm


def test_daemons_with_an_audio_folder_each_note_ducked_volumes_in_one_file(monkeypatch, tmp_path):
    from keryx import player

    monkeypatch.setattr(player, "windows_path", str)
    monkeypatch.setattr(Config, "audio_dir", str(tmp_path / "usual"))
    for own in ("a", "b"):
        cfg = Config(audio_dir=str(tmp_path / own), distinct_voices=False)
        made = player.WindowsPlayer(**_Built(monkeypatch, cfg).player_args)
        assert f"$state = '{tmp_path / 'usual' / player.DUCK_STATE}'" in made._cmd[-1]
    assert (tmp_path / "usual").is_dir()  # nothing else makes it when no daemon plays from it


def test_the_speaker_voice_book_keeps_the_configured_reserved_voices(monkeypatch):
    # keryx reserve writes reserved_voices; the daemon's book is what hands voices out (#95).
    from keryx import daemon

    books = []
    monkeypatch.setattr(daemon, "VoiceBook", lambda *a, **kw: books.append(kw))
    _Built(monkeypatch, Config(distinct_voices=True, reserved_voices=["am_michael", "bf_emma"]))
    assert [kw.get("reserved") for kw in books] == [["am_michael", "bf_emma"]]


def test_shorten_trims_when_memory_is_low_and_records_the_path(monkeypatch):
    built = _Built(monkeypatch, Config(distinct_voices=False), ram=500, vram=9000)
    line = built.shorten(LONG_REPLY)
    assert line.startswith("I changed the parser")
    assert built.generated == []
    assert built.state["last_reply"] == "trimmed: RAM 500 MiB free < 2048"


def test_shorten_uses_the_model_when_it_is_already_loaded(monkeypatch):
    built = _Built(monkeypatch, Config(distinct_voices=False), loaded=True, ram=1, vram=1)
    assert built.shorten(LONG_REPLY) == "Parser fixed."
    assert built.state["last_reply"] == "model"


def test_shorten_uses_the_model_when_there_is_room(monkeypatch):
    built = _Built(monkeypatch, Config(distinct_voices=False), ram=9000, vram=9000)
    assert built.shorten(LONG_REPLY) == "Parser fixed."


def test_a_short_reply_is_logged_by_length_and_path_only(monkeypatch, caplog):
    # A reply this short is spoken as written, so logging the spoken words logs it whole (#143).
    built = _Built(monkeypatch, Config(distinct_voices=False), loaded=True)
    with caplog.at_level("INFO", logger="keryx"):
        line = built.shorten("The password reset for **Dana** is done.")
    assert line == "The password reset for Dana is done."
    assert "shortened 40 chars to 36 (direct)" in caplog.text
    # The fields go to daemon.log too, not only the message.
    assert "Dana" not in caplog.text + repr([vars(r) for r in caplog.records])


def test_warm_does_not_load_the_model_when_memory_is_low(monkeypatch, caplog):
    built = _Built(monkeypatch, Config(distinct_voices=False), ram=9000, vram=1000)
    with caplog.at_level("INFO", logger="keryx"):
        built.warm()
    assert built.warmed == []
    assert "GPU 1000 MiB free < 4096" in caplog.text


def test_warm_loads_the_model_when_there_is_room(monkeypatch):
    built = _Built(monkeypatch, Config(distinct_voices=False), ram=9000, vram=9000)
    built.warm()
    assert built.warmed == [True]


def test_a_reply_during_the_preload_waits_for_the_model(monkeypatch):
    # Ollama lists a model in /api/ps only once it has loaded, and the load is what eats the
    # free memory, so the probes would read low for the model keryx is loading itself.
    from keryx import daemon

    built = _Built(monkeypatch, Config(distinct_voices=False), ram=9000, vram=9000)
    lines = []

    def reply_mid_load():
        monkeypatch.setattr(daemon, "gpu_free_mb", lambda: 1000)
        lines.append(built.shorten(LONG_REPLY))

    built.during_warm = reply_mid_load
    built.warm()
    assert lines == ["Parser fixed."]
    assert built.state["last_reply"] == "model"


def test_thresholds_of_zero_run_no_probes(monkeypatch):
    from keryx import daemon

    built = _Built(
        monkeypatch, Config(distinct_voices=False, min_free_ram_mb=0, min_free_vram_mb=0)
    )

    def probed(*a, **k):
        raise AssertionError("probe ran")

    for name in ("model_loaded", "mem_available_mb", "gpu_free_mb"):
        monkeypatch.setattr(daemon, name, probed)
    assert built.shorten(LONG_REPLY) == "Parser fixed."
    built.warm()
    assert built.warmed == [True]


def test_handle_render_success():
    sp = FakeSpeaker()
    reply = handle(
        {"op": "render", "text": "Slide content.", "path": "/tmp/s1.wav", "voice": "am_michael"},
        sp,
    )
    assert reply == {"ok": True, "seconds": 2.5}
    assert len(sp.rendered) == 1
    assert sp.rendered[0][0] == "Slide content."
    assert str(sp.rendered[0][1]) == "/tmp/s1.wav"
    assert sp.rendered[0][2] is not None and sp.rendered[0][2].names == ("am_michael",)


@pytest.mark.parametrize(
    "payload",
    [
        {"op": "render", "text": "", "path": "/tmp/s1.wav"},
        {"op": "render", "text": "   ", "path": "/tmp/s1.wav"},
        {"op": "render", "text": "Slide.", "path": ""},
    ],
)
def test_handle_render_empty_text_or_path(payload):
    sp = FakeSpeaker()
    reply = handle(payload, sp)
    assert reply == {"ok": False, "error": "empty text or path"}


def test_handle_render_bad_voice():
    sp = FakeSpeaker()
    reply = handle({"op": "render", "text": "Slide.", "path": "/tmp/s1.wav", "voice": "bad(x)"}, sp)
    assert reply["ok"] is False


def test_handle_render_unknown_voice():
    sp = FakeSpeaker()
    reply = handle(
        {"op": "render", "text": "Slide.", "path": "/tmp/s1.wav", "voice": "zz_nope"},
        sp,
    )
    assert reply == {"ok": False, "error": "unknown voice 'zz_nope'"}


@pytest.mark.parametrize(
    ("address", "host"),
    [
        ("http://tester:hunter2@localhost", "localhost"),
        ("tester/hunter2@localhost", "an address that is not a plain host"),
        ("http://tester:hunter2@localhost:x", "an address that is not a plain host"),
        ("http://tester:hunter2", "an address that is not a plain host"),
    ],
)
def test_a_failed_warm_names_the_server_and_no_login(address, host):
    from keryx.config import address_failure
    from keryx.summarize import OllamaClient

    with pytest.raises((OSError, http.client.HTTPException, ValueError)) as failed:
        OllamaClient("m", address).warm()
    said = address_failure(address, failed.value)
    assert said == (host, type(failed.value).__name__)


@pytest.mark.parametrize(
    ("address", "said"),
    [
        ("http://localhost:11434/", ("localhost:11434", "refused")),
        ("http://[::1]:11434", ("[::1]:11434", "refused")),
        ("http://tester:hunter2@localhost:1", ("localhost:1", "OSError")),
        ("http://localhost:1/hunter2", ("an address that is not a plain host", "OSError")),
    ],
)
def test_a_failed_warm_says_why_when_the_address_is_plain(address, said):
    from keryx.config import address_failure

    assert address_failure(address, OSError("refused")) == said


def test_an_address_nobody_can_read_counts_as_no_loaded_model():
    from keryx.headroom import model_loaded

    # Raised, its text would reach the log with the login in it.
    assert model_loaded("http://tester:hunter2@localhost", "m") is False


def test_handle_render_failure_logged():
    sp = FakeSpeaker()
    sp.fail_render = True
    reply = handle(
        {"op": "render", "text": "Slide.", "path": "/tmp/s1.wav"},
        sp,
    )
    assert reply == {"ok": False, "error": "render failed"}


def test_the_daemon_never_takes_a_sessions_voice_as_its_default(tmp_path, monkeypatch):
    import subprocess

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("KERYX_VOICE", "bf_emma")
    monkeypatch.setenv("TRACEPARENT", f"00-{'a' * 32}-{'b' * 16}-01")
    monkeypatch.setenv("TRACESTATE", "vendor=1")
    seen = {}
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: seen.update(kw))
    client.spawn()
    assert "KERYX_VOICE" not in seen["env"]
    # Or every later session's lines would carry this one's trace id.
    assert not {"TRACEPARENT", "TRACESTATE"} & seen["env"].keys()


def test_the_daemon_runs_no_code_from_a_sessions_python_path(tmp_path, monkeypatch):
    import subprocess

    (tmp_path / "json.py").write_text("raise SystemExit(9)")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    seen = {}
    with monkeypatch.context() as m:
        m.setattr(subprocess, "Popen", lambda cmd, **kw: seen.update(kw, cmd=cmd))
        client.spawn()
    assert seen["cmd"][-1] == "daemon"
    done = subprocess.run([*seen["cmd"][:-1], "no such command"], env=seen["env"], cwd="/")
    assert done.returncode == 2  # its usage, not the session's json.py


def test_a_hooks_say_speaks_in_the_voice_its_terminal_holds():
    from keryx.voices import VoiceSpec

    class Holding(FakeSpeaker):
        def claim(self, holder, source, voice=None, face=None):
            super().claim(holder, source, voice, face)
            return VoiceSpec(("am_michael",))  # a `keryx voice` pick outranks the session's

    sp = Holding()
    reply = handle(
        {"op": "say", "text": "Hi.", "session": "s1", "terminal": "9:1", "voice": "bf_emma"}, sp
    )
    assert reply["ok"] is True
    assert sp.claimed == [("9:1", "", "bf_emma")]
    assert sp.submitted[0].voice == VoiceSpec(("am_michael",))


def test_a_say_with_no_terminal_keeps_its_own_voice_and_claims_nothing():
    sp = FakeSpeaker()
    handle({"op": "say", "text": "Hi.", "voice": "am_adam"}, sp)
    assert sp.claimed == [] and sp.submitted[0].voice.names == ("am_adam",)


def test_with_no_voice_book_a_hooks_say_still_speaks_in_the_asked_for_voice():
    sp = FakeSpeaker()  # its claim returns None, as Speaker does with distinct_voices off
    handle({"op": "say", "text": "Hi.", "session": "s1", "terminal": "9:1", "voice": "bf_emma"}, sp)
    handle({"op": "say", "text": "Hi.", "session": "s1", "terminal": "9:1", "voice": "zz_nope"}, sp)
    assert sp.submitted[0].voice.names == ("bf_emma",)
    assert sp.submitted[1].voice is None


def test_every_line_of_a_session_is_in_the_face_its_record_names(tmp_path, monkeypatch):
    """Through the real reader and voice book: a prompt, its reply, then a /clear."""
    from keryx.voices import VoiceBook

    monkeypatch.setenv("KLEPSYDRA_DIR", str(tmp_path))
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    one, two = "3f1c0a52-7b1e-4c0e-9a55-2f6f0d1d7a10", "3f1c0a52-7b1e-4c0e-9a55-2f6f0d1d7a11"
    book = VoiceBook(tmp_path / "v.json", alive=lambda _h: True)

    class Real(FakeSpeaker):
        def claim(self, holder, source, voice=None, face=None):
            return book.assign(holder, source, requested=voice, face=face)

    sp = Real()

    def say(session, **more):
        handle({"op": "say", "text": "Hi.", "session": session, "terminal": "9:1"} | more, sp)
        return sp.submitted[-1].voice.label()

    first = say(one)  # keryx's hook can come before the record
    assert first != "bm_george"
    (fleet / f"{one}.json").write_text('{"face": "bm_george"}')
    assert say(one) == "bm_george"
    assert say(one, voice="am_michael") == "bm_george"
    (fleet / f"{two}.json").write_text('{"face": "af_nova"}')
    assert say(two) == "af_nova", "the same terminal after /clear"


def test_no_default_names_the_live_daemons_folder_or_server(shipped):
    from keryx import doctor
    from keryx.summarize import OllamaClient

    folders = (Config().audio_dir, Config.load().audio_dir, doctor.DEFAULT_AUDIO_DIR)
    assert shipped.audio_dir not in folders
    hosts = (Config().ollama_host, Config.load().ollama_host, OllamaClient("m").host)
    assert set(hosts) == {"http://[::1]:9"}
