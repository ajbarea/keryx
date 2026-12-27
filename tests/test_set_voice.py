"""What `keryx voice` changes in each case, and that it says just that.

The request handler, `build_speaker` and the voice book are the real ones; Kokoro, the player
and the socket are not.
"""

import json
import time

import numpy as np
import pytest

from keryx import __main__ as cli
from keryx import client, daemon, version
from keryx.config import Config, cache_dir, set_stored

FILES = "`keryx say --out` writes"
SHELL = f"for files {FILES}; no terminal changes now. Run it inside Claude Code to change one."
REFUSED = f"for files {FILES}; this terminal has not changed. Run it again once keryx restarts."
KEEPS = "A repo keeps the voice it has."
BELLA = (
    "Once keryx restarts, bella is the first voice handed out, unless another terminal or repo "
    f"has it. {KEEPS}"
)
NICOLE = f"The pool voices are still handed out before nicole. {KEEPS}"
EVERY = "every terminal speaks in it once keryx restarts."

HEART, MICHAEL = "af_heart", "am_michael"
IN, SHELL_ONLY = "chooser", ""

# Where it is run, distinct_voices, the pick, the home voice of the repo it is run in; then who
# speaks in what: that terminal at once and after a restart, and after a restart `keryx say` in a
# shell, a new terminal in a repo with no voice, and a new one in the first repo.
CASES = [
    (IN, True, "bella", MICHAEL, ("af_bella", "af_bella", HEART, HEART, MICHAEL)),
    (IN, True, "bella", "af_bella", ("af_bella", "af_bella", HEART, HEART, MICHAEL)),
    (IN, True, "nicole", MICHAEL, ("af_nicole", "af_nicole", HEART, HEART, MICHAEL)),
    (IN, True, "nicole", "af_nicole", ("af_nicole", "af_nicole", HEART, HEART, MICHAEL)),
    (SHELL_ONLY, True, "bella", MICHAEL, (None, None, "af_bella", "af_bella", MICHAEL)),
    (SHELL_ONLY, True, "bella", "af_bella", (None, None, "af_bella", HEART, "af_bella")),
    (SHELL_ONLY, True, "nicole", MICHAEL, (None, None, HEART, HEART, MICHAEL)),
    (SHELL_ONLY, True, "nicole", "af_nicole", (None, None, HEART, HEART, "af_nicole")),
    *(
        (where, False, pick, home, (*here, label, label, label))
        for where in (IN, SHELL_ONLY)
        for pick, label in (("bella", "af_bella"), ("nicole", "af_nicole"))
        for home in (MICHAEL, label)
        for here in [(HEART, label) if where else (None, None)]
    ),
]


def told(where, distinct, pick):
    if not distinct:
        return f"voice set to {pick}: {EVERY}\n"
    after = BELLA if pick == "bella" else NICOLE
    return f"voice set to {pick}{': this terminal now.' if where else f' {SHELL}'} {after}\n"


class Kokoro:
    def __init__(self, voice, *_):
        from keryx.voices import VoiceSpec

        self.voice, self.heard = VoiceSpec((voice,)), []

    def has(self, _spec):
        return True

    def synth(self, _text, voice=None):
        self.heard.append((voice or self.voice).label())
        return np.zeros(240, dtype=np.float32), 24000


class Player:
    def __init__(self, **_):
        pass

    def play(self, *_):
        return True

    def duck(self):
        pass

    unduck = duck


class Daemon:
    """`handle` on the speaker `build_speaker` makes from the config file."""

    def __init__(self, monkeypatch, tmp_path):
        self.speaker = None
        monkeypatch.setattr(daemon, "WindowsPlayer", Player)
        monkeypatch.setattr(daemon, "KokoroVoice", self._kokoro)
        monkeypatch.setattr(client, "send", self.send)
        monkeypatch.setattr(client, "send_or_spawn", self.send)
        set_stored(audio_dir=str(tmp_path / "audio"), model="")

    def _kokoro(self, *args):
        self.kokoro = Kokoro(*args)
        return self.kokoro

    def send(self, request, *_, **__):
        assert self.speaker is not None
        return daemon.handle(request, self.speaker)

    def stop(self):
        if self.speaker is not None:
            self.speaker.close()

    def restart(self):
        self.stop()
        self.speaker, _, _ = daemon.build_speaker(Config.load(env=False))

    def voice_of(self, terminal="", source=""):
        """The voice a line from there is said in."""
        assert self.speaker is not None
        said = {"op": "say", "kind": "notice", "text": "Done."}
        assert self.send({**said, "terminal": terminal, "source": source}) == {"ok": True}
        deadline = time.monotonic() + 5
        while not self.speaker.idle():
            assert time.monotonic() < deadline, "the line was never said"
            time.sleep(0.005)
        return self.kokoro.heard[-1]


@pytest.fixture
def live(monkeypatch, tmp_path):
    d = Daemon(monkeypatch, tmp_path)
    yield d
    d.stop()


def run_in(monkeypatch, terminal):
    monkeypatch.setattr("keryx.procs.terminal_id", lambda: terminal)


@pytest.mark.parametrize(("where", "distinct", "pick", "home", "speaks"), CASES)
def test_voice_says_what_it_changed(
    live, monkeypatch, tmp_path, capsys, where, distinct, pick, home, speaks
):
    now, later, shell, new_repo, same_repo = speaks
    set_stored(distinct_voices=distinct)
    book = cache_dir() / "voices.json"
    book.parent.mkdir(parents=True, exist_ok=True)
    book.write_text(json.dumps({"homes": {"repo": {"voice": home, "seen": time.time()}}}))
    live.restart()
    run_in(monkeypatch, where)
    if where:
        assert live.voice_of(where, "repo") == (home if distinct else HEART)

    assert cli.main(["voice", pick]) == 0
    assert capsys.readouterr().out == told(where, distinct, pick)

    if where:
        assert live.voice_of(where, "repo") == now
    assert cli.main(["say", "--out", str(tmp_path / "said.wav"), "Done."]) == 0
    assert live.kokoro.heard[-1] == f"af_{pick}"
    live.restart()
    if where:
        assert live.voice_of(where, "repo") == later
    assert live.voice_of() == shell
    assert live.voice_of("new-1", "fresh") == new_repo
    assert live.voice_of("new-2", "repo") == same_repo


def test_voice_says_when_the_daemon_left_this_terminal_as_it_was(live, monkeypatch, capsys):
    # The daemon still holds bella reserved: `keryx reserve --none` needs a restart too.
    set_stored(reserved_voices=["af_bella"])
    live.restart()
    set_stored(reserved_voices=[])
    run_in(monkeypatch, IN)
    assert live.voice_of(IN, "repo") == HEART
    assert cli.main(["voice", "bella"]) == 0
    assert capsys.readouterr().out == f"voice set to bella {REFUSED} {BELLA}\n"
    assert live.voice_of(IN, "repo") == HEART
    live.restart()
    assert live.voice_of(IN, "repo") == HEART
    assert cli.main(["voice", "bella"]) == 0
    assert live.voice_of(IN, "repo") == "af_bella"


def test_voice_when_distinct_voices_was_turned_off_since_the_daemon_started(
    live, monkeypatch, capsys
):
    live.restart()
    set_stored(distinct_voices=False)
    run_in(monkeypatch, IN)
    assert cli.main(["voice", "nicole"]) == 0
    assert capsys.readouterr().out == f"voice set to nicole: this terminal now, {EVERY}\n"
    assert live.voice_of(IN, "repo") == "af_nicole"
    live.restart()
    assert live.voice_of("new-1", "fresh") == "af_nicole"


@pytest.mark.parametrize(
    ("where", "line"), [(IN, "Now speaking in nicole."), (SHELL_ONLY, "This is nicole.")]
)
def test_the_spoken_line_claims_a_switch_only_where_there_is_one(monkeypatch, where, line):
    sent = []

    def send(request, *_, **__):
        sent.append(request)
        return {"ok": True, "version": version(), "pinned": bool(where)}

    monkeypatch.setattr(client, "send_or_spawn", send)
    run_in(monkeypatch, where)
    assert cli.main(["voice", "nicole"]) == 0
    assert [r["text"] for r in sent if r["op"] == "say"] == [line]
