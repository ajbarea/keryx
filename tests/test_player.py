import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from keryx import player as player_mod
from keryx.player import WindowsPlayer, windows_path


def test_windows_path():
    wav = Path("/mnt/c/Windows/Temp/keryx/keryx-0.wav")
    assert windows_path(wav) == "C:\\Windows\\Temp\\keryx\\keryx-0.wav"
    with pytest.raises(ValueError):
        windows_path(Path("/home/aj/x.wav"))


@pytest.fixture
def mute_shell(tmp_path):
    """Stands in for powershell.exe: takes commands, never answers."""
    script = tmp_path / "mute"
    script.write_text("#!/bin/sh\nexec sleep 30\n")
    os.chmod(script, 0o755)
    return str(script)


def test_a_hung_player_times_out_and_close_does_not_deadlock(mute_shell, monkeypatch):
    monkeypatch.setattr(player_mod, "REPLY_TIMEOUT", 0.2)
    p = WindowsPlayer(powershell=mute_shell)
    started = time.time()
    assert p.play(Path("/mnt/c/x.wav"), 5.0, threading.Event()) is False
    assert time.time() - started < 2
    closer = threading.Thread(target=p.close)
    closer.start()
    closer.join(2)
    assert not closer.is_alive()


def test_a_missing_powershell_fails_the_play_instead_of_raising(tmp_path):
    p = WindowsPlayer(powershell=str(tmp_path / "no-such-shell"))
    assert p.play(Path("/mnt/c/x.wav"), 1.0, threading.Event()) is False


@pytest.fixture
def echo_shell(tmp_path):
    """Stands in for powershell.exe: logs each command, answers ok, logs eof on close."""
    log = tmp_path / "commands.log"
    script = tmp_path / "echo"
    loop = f'while read -r line; do echo "$line" >> {log}; echo ok; done'
    script.write_text(f"#!/bin/sh\n{loop}\necho eof >> {log}\n")
    os.chmod(script, 0o755)
    return str(script), log


@pytest.fixture
def on_windows_drive(monkeypatch):
    monkeypatch.setattr(player_mod, "windows_path", lambda p: "C:\\\\k\\\\" + p.name)


def test_duck_and_unduck_send_the_configured_apps(echo_shell, tmp_path, on_windows_drive):
    shell, log = echo_shell
    p = WindowsPlayer(shell, tmp_path, duck_apps=("Spotify", "chrome"), duck_ratio=0.25)
    p.duck()
    p.unduck()
    p.close()
    assert log.read_text().splitlines() == ["duck 0.25 Spotify,chrome", "unduck", "eof"]
    assert (tmp_path / player_mod.DUCKER_SOURCE).read_text().startswith("// Lowers")


def test_close_lets_the_loop_restore_volumes_before_the_kill(
    echo_shell, tmp_path, on_windows_drive
):
    shell, log = echo_shell
    p = WindowsPlayer(shell, tmp_path, duck_apps=("Spotify",), duck_ratio=0.25)
    p.duck()
    p.close()
    assert log.read_text().splitlines()[-1] == "eof"  # stdin closed, so `finally` ran


@pytest.mark.parametrize(("apps", "ratio"), [((), 0.25), (("Spotify",), 1.0), (("Spotify",), 1.5)])
def test_nothing_to_duck_sends_nothing(echo_shell, tmp_path, on_windows_drive, apps, ratio):
    shell, log = echo_shell
    p = WindowsPlayer(shell, tmp_path, duck_apps=apps, duck_ratio=ratio)
    p.duck()
    p.unduck()
    p.close()
    assert not log.exists() or "duck" not in log.read_text()


def test_audio_off_a_windows_drive_disables_ducking(echo_shell, tmp_path):
    shell, log = echo_shell
    p = WindowsPlayer(shell, tmp_path, duck_apps=("Spotify",), duck_ratio=0.25)
    p.duck()
    p.close()
    assert not log.exists() or "duck" not in log.read_text()


def test_the_loop_compiles_the_ducker_and_restores_on_start_and_exit(tmp_path, on_windows_drive):
    p = WindowsPlayer("x", tmp_path, duck_apps=("Spotify",), duck_ratio=0.25)
    script = p._cmd[-1]
    assert "Add-Type -Path 'C:\\\\k\\\\keryx-ducker.cs'" in script
    assert script.count("[KeryxDucker]::Unduck($state)") == 3  # start, command, finally
    assert "@STATE@" not in script and "@SOURCE@" not in script


def test_unduck_after_the_player_died_starts_one_that_restores(
    echo_shell, tmp_path, on_windows_drive
):
    shell, log = echo_shell
    p = WindowsPlayer(shell, tmp_path, duck_apps=("Spotify",), duck_ratio=0.25)
    p.duck()
    assert p._proc is not None
    p._proc.kill()
    p._proc.wait()
    p.unduck()
    p.close()
    assert log.read_text().splitlines() == ["duck 0.25 Spotify", "unduck", "eof"]


def test_close_kills_a_player_that_will_not_exit(tmp_path, monkeypatch):
    monkeypatch.setattr(player_mod, "CLOSE_GRACE", 0.2)
    script = tmp_path / "stubborn"
    script.write_text("#!/bin/sh\nread -r line; echo ok; trap '' HUP; exec sleep 30\n")
    os.chmod(script, 0o755)
    p = WindowsPlayer(str(script))
    p.stop()  # nothing running yet: no process started
    assert p._send("stop") == "ok"
    proc = p._proc
    assert proc is not None
    p.close()
    assert proc.wait(2) is not None


def test_a_quote_in_the_audio_path_is_escaped(tmp_path, monkeypatch):
    monkeypatch.setattr(player_mod, "windows_path", lambda p: "C:\\Users\\O'Brien\\" + p.name)
    p = WindowsPlayer("x", tmp_path, duck_apps=("Spotify",), duck_ratio=0.25)
    assert "$state = 'C:\\Users\\O''Brien\\keryx-ducked.txt'" in p._cmd[-1]


def test_a_respawned_player_ducks_again_before_playing(echo_shell, tmp_path, on_windows_drive):
    shell, log = echo_shell
    p = WindowsPlayer(shell, tmp_path, duck_apps=("Spotify",), duck_ratio=0.25)
    p.duck()
    assert p._proc is not None
    p._proc.kill()
    p._proc.wait()
    p._send("stop")
    p.close()
    lines = log.read_text().splitlines()
    # The killed shell logs nothing more; its successor ducks before the stop.
    assert lines == ["duck 0.25 Spotify", "duck 0.25 Spotify", "stop", "eof"]


def test_ducking_that_cannot_work_is_logged_once(tmp_path, on_windows_drive, caplog):
    script = tmp_path / "nodeck"
    script.write_text('#!/bin/sh\nwhile read -r line; do echo "ok 0 disabled: no csc"; done\n')
    os.chmod(script, 0o755)
    p = WindowsPlayer(str(script), tmp_path, duck_apps=("Spotify",), duck_ratio=0.25)
    with caplog.at_level("WARNING", logger="keryx"):
        p.duck()
        p.duck()
    p.close()
    assert [r.getMessage() for r in caplog.records] == ["could not duck other apps: no csc"]


@pytest.fixture
def mci_shell(tmp_path):
    """Stands in for powershell.exe: answers `mode` with "playing" twice, then "stopped"."""
    log = tmp_path / "commands.log"
    script = tmp_path / "mci"
    loop = (
        'n=0; while read -r line; do echo "$line" >> ' + str(log) + "; "
        'case "$line" in mode) n=$((n+1)); '
        'if [ $n -le 2 ]; then echo "ok playing"; else echo "ok stopped"; fi ;; '
        "*) echo ok ;; esac; done"
    )
    script.write_text(f"#!/bin/sh\n{loop}\n")
    os.chmod(script, 0o755)
    return str(script), log


def test_play_waits_until_mci_says_the_clip_stopped(mci_shell, on_windows_drive, monkeypatch):
    monkeypatch.setattr(player_mod, "EARLY", 0.05)
    monkeypatch.setattr(player_mod, "POLL", 0.01)
    shell, log = mci_shell
    p = WindowsPlayer(shell)
    assert p.play(Path("/mnt/c/k/keryx-0.wav"), 0.1, threading.Event()) is True
    p.close()
    # Started, then asked until "stopped": the next clip cannot cut this one's tail.
    play, *asks = log.read_text().splitlines()
    assert play.startswith("play ") and play.endswith("keryx-0.wav")
    assert asks == ["mode", "mode", "mode"]


def test_an_interrupt_while_waiting_for_the_end_stops_the_clip(
    mci_shell, on_windows_drive, monkeypatch
):
    monkeypatch.setattr(player_mod, "EARLY", 0.05)
    monkeypatch.setattr(player_mod, "POLL", 0.5)
    shell, log = mci_shell
    p = WindowsPlayer(shell)
    interrupt = threading.Event()
    threading.Timer(0.3, interrupt.set).start()
    assert p.play(Path("/mnt/c/k/keryx-0.wav"), 0.1, interrupt) is False
    p.close()
    assert log.read_text().splitlines()[-1] == "stop"


def test_a_clip_that_never_reports_stopped_is_stopped_after_its_overrun(
    tmp_path, on_windows_drive, monkeypatch, caplog
):
    for name, value in (("EARLY", 0.0), ("POLL", 0.01), ("OVERRUN", 0.1)):
        monkeypatch.setattr(player_mod, name, value)
    log = tmp_path / "commands.log"
    script = tmp_path / "stuck"
    loop = (
        f'while read -r line; do echo "$line" >> {log}; '
        'case "$line" in mode) echo "ok playing" ;; *) echo ok ;; esac; done'
    )
    script.write_text(f"#!/bin/sh\n{loop}\n")
    os.chmod(script, 0o755)
    p = WindowsPlayer(str(script))
    started = time.monotonic()
    assert p.play(Path("/mnt/c/k/keryx-0.wav"), 0.0, threading.Event()) is True
    assert time.monotonic() - started < 2
    p.close()
    assert log.read_text().splitlines()[-1] == "stop"
    assert "still playing" in caplog.text


def test_a_failed_play_is_logged(tmp_path, on_windows_drive, caplog):
    script = tmp_path / "refuses"
    script.write_text("#!/bin/sh\nwhile read -r line; do echo 'err mci error 263'; done\n")
    os.chmod(script, 0o755)
    p = WindowsPlayer(str(script))
    assert p.play(Path("/mnt/c/k/keryx-0.wav"), 1.0, threading.Event()) is False
    p.close()
    assert "could not play keryx-0.wav: err mci error 263" in caplog.text


@pytest.mark.skipif(
    not shutil.which("powershell.exe") or not Path("/mnt/c/Windows/Temp").is_dir(),
    reason="needs Windows PowerShell from WSL",
)
def test_the_real_powershell_loop_plays_a_clip_to_its_end(tmp_path, caplog):
    import numpy as np

    from keryx.voice import write_wav

    audio = Path("/mnt/c/Windows/Temp/keryx-tests")
    wav = audio / f"silence-{os.getpid()}.wav"
    seconds = write_wav(wav, np.zeros(12000, dtype=np.float32), 24000)  # half a second
    p = WindowsPlayer()
    try:
        started = time.monotonic()
        played = p.play(wav, seconds, threading.Event())
        if not played and "mci error 326" in caplog.text:
            pytest.skip("Windows has no audio output device right now")
        assert played is True
        assert time.monotonic() - started >= seconds
        # The loop answers `mode` (the old timer loop never did) and closed the clip at its end.
        assert p._send("mode").startswith("ok mci error")
    finally:
        p.close()
        wav.unlink(missing_ok=True)


def scripted_shell(tmp_path, name: str, modes: list[str]):
    """A stand-in loop that answers successive `mode` asks from `modes`, the last repeating."""
    log = tmp_path / f"{name}.log"
    answers = " ".join(f"'{m}'" for m in modes)
    script = tmp_path / name
    script.write_text(
        "#!/bin/bash\n"
        f"answers=({answers}); n=0\n"
        f'while read -r line; do echo "$line" >> {log}; case "$line" in\n'
        "  mode) last=$(( ${#answers[@]} - 1 )); i=$(( n < last ? n : last ))\n"
        '        echo "${answers[$i]}"; n=$((n+1)) ;;\n'
        "  *) echo ok ;;\n"
        "esac; done\n"
    )
    os.chmod(script, 0o755)
    return str(script), log


def test_a_transient_mode_is_not_taken_for_the_end(tmp_path, on_windows_drive, monkeypatch):
    for name, value in (("EARLY", 0.0), ("POLL", 0.01)):
        monkeypatch.setattr(player_mod, name, value)
    shell, log = scripted_shell(tmp_path, "transient", ["ok not ready", "ok playing", "ok stopped"])
    p = WindowsPlayer(shell)
    assert p.play(Path("/mnt/c/k/keryx-0.wav"), 0.0, threading.Event()) is True
    p.close()
    assert log.read_text().splitlines()[1:] == ["mode", "mode", "mode"]


def test_a_clip_stopped_from_elsewhere_counts_as_interrupted(
    tmp_path, on_windows_drive, monkeypatch, caplog
):
    for name, value in (("EARLY", 0.0), ("POLL", 0.01)):
        monkeypatch.setattr(player_mod, name, value)
    shell, _ = scripted_shell(tmp_path, "closed", ["ok playing", "ok mci error 263"])
    p = WindowsPlayer(shell)
    interrupt = threading.Event()
    threading.Timer(0.0, interrupt.set).start()
    time.sleep(0.05)
    assert p.play(Path("/mnt/c/k/keryx-0.wav"), 0.0, interrupt) is False
    p.close()
    assert "could not ask" not in caplog.text


def test_the_loop_answers_every_play_at_once_when_mci_will_not_compile():
    script = WindowsPlayer("x")._cmd[-1]
    assert "catch { $mciError" in script
    assert "'err MCI unavailable: '" in script


def test_an_audio_dir_too_long_for_mci_is_reported_at_start(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(player_mod, "windows_path", lambda p: "C:\\" + "x" * 130)
    WindowsPlayer("x", tmp_path)
    assert "too long for Windows' MCI" in caplog.text


def test_the_default_audio_dir_fits_mci(shipped):
    default = player_mod.windows_path(Path(shipped.audio_dir) / "keryx-0.wav")
    assert len(default) < player_mod.MCI_PATH_LIMIT


def test_players_with_a_clip_folder_each_note_volumes_in_one_file(tmp_path, monkeypatch):
    monkeypatch.setattr(player_mod, "windows_path", str)
    alone = WindowsPlayer("x", tmp_path, ("Spotify",), 0.25)
    other = WindowsPlayer("x", tmp_path / "config-1", ("Spotify",), 0.25, duck_dir=tmp_path)
    note = f"$state = '{tmp_path / player_mod.DUCK_STATE}'"
    assert note in alone._cmd[-1] and note in other._cmd[-1]


def test_no_place_to_note_volumes_means_no_ducking(echo_shell, tmp_path, on_windows_drive):
    shell, log = echo_shell
    (tmp_path / "file").write_text("")
    p = WindowsPlayer(shell, tmp_path, ("Spotify",), 0.25, duck_dir=tmp_path / "file" / "keryx")
    p.duck()
    p.unduck()
    p.play(tmp_path / "a.wav", 0, threading.Event())
    p.close()
    assert "duck" not in log.read_text() and "play" in log.read_text()


# One app whose volume is `Level`, in place of Windows' audio sessions.
ONE_APP = """
    public static float Level = 1f;
    class App : IKeryxSimpleVolume {
        public int SetMasterVolume(float level, ref Guid ctx) { Level = level; return 0; }
        public int GetMasterVolume(out float level) {
            level = Level; Thread.Sleep(1); return 0;  // time for another daemon to act
        }
    }
    static List<Session> Sessions(ICollection<string> apps) {
        return new List<Session> { new Session { Id = "app", Volume = new App() } };
    }
    static void Release(List<Session> sessions) {}
    // A daemon ends while it changes the volume.
    public static void Die() {
        var thread = new Thread(() => { Held = new Mutex(false, "KeryxDucker"); Held.WaitOne(); });
        thread.Start(); thread.Join();
    }
    static Mutex Held;
    // Each thread is a daemon that speaks `lines` times; a Mutex is held by a thread.
    public static void Speak(string state, int daemons, int lines) {
        var all = new List<Thread>();
        for (int d = 0; d < daemons; d++) {
            var thread = new Thread(() => {
                for (int i = 0; i < lines; i++) { Duck(state, "app", 0.25f); Unduck(state); }
            });
            thread.Start(); all.Add(thread);
        }
        foreach (var thread in all) thread.Join();
    }
"""


@pytest.mark.skipif(not shutil.which("pwsh"), reason="needs PowerShell")
def test_daemons_that_speak_at_once_put_the_music_back(tmp_path):
    source = (Path(player_mod.__file__).parent / "ducker.cs").read_text()
    start, end = source.index("    // Audio sessions on every"), source.index("    // One process")
    (tmp_path / "ducker.cs").write_text(source[:start] + ONE_APP + source[end:])
    (tmp_path / "run.ps1").write_text("""
        $ErrorActionPreference = 'Stop'
        Add-Type -Path "$PSScriptRoot/ducker.cs"
        $s = "$PSScriptRoot/state"
        function Say($what) { "$what $([KeryxDucker]::Level) $(Test-Path $s)" }
        function Duck { [void][KeryxDucker]::Duck($s, 'app', 0.25) }
        function Unduck { [void][KeryxDucker]::Unduck($s) }
        Duck; Duck; Duck; Say 'three speak'
        Unduck; Unduck; Unduck; Say 'three done'
        Duck; Duck; Say 'one of two crashes'
        Unduck; Say 'the other is done'
        Duck; Say 'the only one crashes'
        Unduck; Say 'the next one starts'
        Duck; [KeryxDucker]::Die(); Unduck; Say 'one ends halfway'
        try { [void][KeryxDucker]::Duck("$PSScriptRoot/none/state", 'app', 0.25) } catch {}
        Say 'the note cannot be written'
        [KeryxDucker]::Speak($s, 3, 300); Say 'all at once'
    """)
    home = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "POWERSHELL_TELEMETRY_OPTOUT": "1"}
    done = subprocess.run(
        ["pwsh", "-NoProfile", "-File", str(tmp_path / "run.ps1")],
        capture_output=True,
        text=True,
        env=home,
        timeout=120,
    )
    assert done.stdout.splitlines() == [
        "three speak 0.25 True",
        "three done 1 False",
        "one of two crashes 0.25 True",
        "the other is done 1 False",
        "the only one crashes 0.25 True",
        "the next one starts 1 False",
        "one ends halfway 1 False",
        "the note cannot be written 1 False",
        "all at once 1 False",
    ], done.stderr


def test_the_ducker_releases_a_devices_objects_on_every_path_out_of_it():
    """No Windows here to run it: check that no `continue` can skip the releases."""
    source = (Path(player_mod.__file__).parent / "ducker.cs").read_text()
    body = source[source.index("static List<Session> Sessions") :]
    body = body[: body.index("static void Release")]
    loop = body[body.index("for (uint d") : body.index("Marshal.ReleaseComObject(devices)")]
    tried, finally_ = loop.split("} finally {")
    assert "continue" in tried
    for held in ("sessions", "manager", "dev"):
        assert f"Marshal.ReleaseComObject({held})" in finally_
    # Sessions the loop did not keep are released where they are skipped.
    assert source.count("static void AddSession") == 1
    assert "if (!keep) Marshal.ReleaseComObject(control)" in source
