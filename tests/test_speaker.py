import dataclasses
import gc
import threading
import time
import weakref

import numpy as np
import pytest

from keryx.speaker import Speaker, Utterance
from keryx.voices import VoiceSpec


class FakeVoice:
    def __init__(self):
        self.voices = []

    def synth(self, text, voice=None):
        self.voices.append(voice)
        return np.zeros(240, dtype=np.float32), 24000

    def has(self, spec):
        return True


class FakePlayer:
    """Records plays; a play lasts until released or interrupted."""

    def __init__(self, hold=False):
        self.played: list[str] = []
        self.events: list[str] = []  # duck and unduck, in order
        self.started = threading.Event()
        self.release = threading.Event()
        if not hold:
            self.release.set()

    def play(self, wav, seconds, interrupt):
        self.played.append(wav.name)
        self.started.set()
        while not self.release.is_set():
            if interrupt.wait(0.01):
                return False
        return True

    def stop(self):
        pass

    def duck(self):
        self.events.append("duck")

    def unduck(self):
        self.events.append("unduck")


def wait_idle(sp, timeout=3.0):
    deadline = time.time() + timeout
    while not sp.idle():
        if time.time() > deadline:
            raise AssertionError("speaker never went idle")
        time.sleep(0.01)


def wait_queued(sp, timeout=3.0):
    """Wait until synthesis is blocked on a full play queue with nothing left to start."""
    deadline = time.time() + timeout
    while not (sp._play_q.full() and not sp._pending):
        if time.time() > deadline:
            raise AssertionError("play queue never filled")
        time.sleep(0.01)


@pytest.fixture
def make(tmp_path):
    made = []

    def _make(player=None, shorten=lambda t: t):
        sp = Speaker(shorten, FakeVoice(), player or FakePlayer(), tmp_path)
        made.append(sp)
        return sp

    yield _make
    for sp in made:
        sp.stop()
        sp.close()


def test_reply_is_shortened_and_split_into_sentences(make):
    player = FakePlayer()
    sp = make(player, shorten=lambda t: "First. Second.")
    sp.submit(Utterance("a long reply", session="s1"))
    wait_idle(sp)
    assert list(sp.spoken) == ["First.", "Second."]
    assert len(player.played) == 2


def test_notice_is_not_shortened(make):
    sp = make(shorten=lambda t: "WRONG")
    sp.submit(Utterance("I need your permission.", kind="notice"))
    wait_idle(sp)
    assert list(sp.spoken) == ["I need your permission."]


def test_source_announced_only_when_it_changes(make):
    sp = make()
    for src in ["ariadne", "ariadne", "pharos"]:
        sp.submit(Utterance("Done.", source=src))
    wait_idle(sp)
    assert list(sp.spoken) == ["ariadne:", "Done.", "Done.", "pharos:", "Done."]


def test_empty_line_is_silent(make):
    player = FakePlayer()
    sp = make(player, shorten=lambda t: "")
    sp.submit(Utterance("```code```"))
    wait_idle(sp)
    assert player.played == []


def cut(sp, session):
    """Cancel one session's speech, as a replay does."""
    sp._cancel(lambda u: u.session == session)


def test_a_cut_takes_the_playing_and_the_queued_lines_of_one_session(make):
    player = FakePlayer(hold=True)
    sp = make(player)
    sp.submit(Utterance("Playing now.", session="a"))
    assert player.started.wait(2)
    sp.submit(Utterance("Queued for a.", session="a"))
    sp.submit(Utterance("Queued for b.", session="b"))
    cut(sp, "a")
    player.release.set()
    wait_idle(sp)
    assert "Queued for a." not in sp.spoken
    assert sp.spoken[-1] == "Queued for b."


def test_stop_all(make):
    player = FakePlayer(hold=True)
    sp = make(player)
    sp.submit(Utterance("One.", session="a"))
    assert player.started.wait(2)
    sp.submit(Utterance("Two.", session="b"))
    sp.stop()
    wait_idle(sp)
    assert list(sp.spoken) == ["One."]


def test_wav_slots_rotate(make, tmp_path):
    player = FakePlayer()
    sp = make(player)
    sp.submit(Utterance(" ".join(f"S{i}." for i in range(10))))
    wait_idle(sp)
    assert player.played[:3] == ["keryx-0.wav", "keryx-1.wav", "keryx-2.wav"]
    assert player.played[8] == "keryx-0.wav"


class BrokenVoice:
    def __init__(self):
        self.calls = 0

    def synth(self, text, voice=None):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("kokoro choked")
        return np.zeros(240, dtype=np.float32), 24000

    def has(self, spec):
        return True


class FlakyPlayer(FakePlayer):
    def play(self, wav, seconds, interrupt):
        if not self.played:
            self.played.append("boom")
            raise BrokenPipeError("powershell died")
        return super().play(wav, seconds, interrupt)


def test_a_line_that_cannot_be_said_is_logged_with_whose_it_was(tmp_path, caplog):
    sp = Speaker(lambda t: t, BrokenVoice(), FakePlayer(), tmp_path)
    sp.submit(Utterance("First.", session="s1", terminal="9:1", source="demo"))
    wait_idle(sp)
    sp.close()
    [record] = [r for r in caplog.records if getattr(r, "event", None) == "clip.synth_failed"]
    assert record.exc_info
    assert record.fields == {
        "kind": "reply",
        "source": "demo",
        "session_id": "s1",
        "terminal": "9:1",
    }


def test_a_line_that_fails_is_logged_by_length_not_by_its_words(tmp_path, caplog):
    # A short reply fits in any excerpt, so the failure lines give a length only (#143).
    def cannot(_text):
        raise RuntimeError("no summary")

    class Mute(FakeVoice):
        def synth(self, text, voice=None):
            raise RuntimeError("no audio")

    class NoText(Speaker):
        @staticmethod
        def _text(utt):
            raise RuntimeError("no line")

    for speaker, shorten in ((Speaker, cannot), (Speaker, lambda t: t), (NoText, lambda t: t)):
        sp = speaker(shorten, Mute(), FakePlayer(), tmp_path)
        sp.submit(Utterance("Dana is done.", session="s1"))
        wait_idle(sp)
        sp.close()
    said = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert "could not shorten 13 chars" in said
    assert said.count("could not synthesize 13 chars") >= 2
    assert "Dana" not in caplog.text + repr([vars(r) for r in caplog.records])


def test_a_synthesis_error_does_not_silence_later_speech(tmp_path):
    player = FakePlayer()
    sp = Speaker(lambda t: t, BrokenVoice(), player, tmp_path)
    sp.submit(Utterance("First."))
    sp.submit(Utterance("Second."))
    wait_idle(sp)
    assert list(sp.spoken) == ["Second."]
    sp.close()


def test_a_playback_error_does_not_silence_later_speech(tmp_path):
    player = FlakyPlayer()
    sp = Speaker(lambda t: t, FakeVoice(), player, tmp_path)
    sp.submit(Utterance("First."))
    sp.submit(Utterance("Second."))
    wait_idle(sp)
    assert len(player.played) == 2
    sp.close()


def test_a_cut_takes_audio_already_queued_behind_another_session(make):
    player = FakePlayer(hold=True)
    sp = make(player)
    sp.submit(Utterance("B speaks first.", session="b"))
    assert player.started.wait(2)
    sp.submit(Utterance("A is queued.", session="a"))
    wait_queued(sp)  # synthesized, waiting for playback
    cut(sp, "a")
    player.release.set()
    wait_idle(sp)
    assert len(player.played) == 1


def test_slot_files_carry_a_keryx_prefix(make):
    player = FakePlayer()
    sp = make(player)
    sp.submit(Utterance("One."))
    wait_idle(sp)
    assert player.played == ["keryx-0.wav"]


def test_a_cancelled_announcement_is_repeated_next_time(make):
    player = FakePlayer(hold=True)
    sp = make(player)
    sp.submit(Utterance("First.", session="x", source="other"))
    assert player.started.wait(2)
    sp.submit(Utterance("Never heard.", session="a", source="ariadne"))
    wait_queued(sp)  # it is synthesizing, blocked
    cut(sp, "a")
    player.release.set()
    wait_idle(sp)
    sp.submit(Utterance("Heard.", session="a", source="ariadne"))
    wait_idle(sp)
    assert list(sp.spoken)[-2:] == ["ariadne:", "Heard."]


def test_a_notice_is_spoken_while_a_reply_waits_on_the_summarizer(make):
    loaded = threading.Event()

    def slow_shorten(text):
        loaded.wait(5)
        return "The reply."

    sp = make(shorten=slow_shorten)
    sp.submit(Utterance("a long reply", session="a"))
    sp.submit(Utterance("I need your permission.", kind="notice", session="b"))
    deadline = time.time() + 2
    while "I need your permission." not in sp.spoken:
        assert time.time() < deadline
        time.sleep(0.01)
    loaded.set()
    wait_idle(sp)
    assert list(sp.spoken) == ["I need your permission.", "The reply."]


def test_a_reply_cancelled_while_shortening_is_never_spoken(make):
    started, loaded = threading.Event(), threading.Event()

    def slow_shorten(text):
        started.set()
        loaded.wait(5)
        return text

    sp = make(shorten=slow_shorten)
    sp.submit(Utterance("Stale.", session="a"))
    assert started.wait(2)
    sp.submit(Utterance("Also stale.", session="a"))
    cut(sp, "a")
    loaded.set()
    wait_idle(sp)
    sp.submit(Utterance("Fresh.", session="a"))
    wait_idle(sp)
    assert list(sp.spoken) == ["Fresh."]


def test_a_shortening_error_does_not_silence_later_speech(make):
    calls = []

    def flaky(text):
        calls.append(text)
        if len(calls) == 1:
            raise RuntimeError("ollama choked")
        return text

    sp = make(shorten=flaky)
    sp.submit(Utterance("First."))
    sp.submit(Utterance("Second."))
    wait_idle(sp)
    assert list(sp.spoken) == ["Second."]


class FakeVoices:
    def __init__(self, picked):
        self.picked = picked
        self.claimed = []

    def assign(self, holder, source, requested=None, face=None):
        self.claimed.append((holder, source, requested) if requested else (holder, source))
        return self.picked.get(holder)

    def pin(self, holder, label):
        self.pinned = [*getattr(self, "pinned", []), (holder, label)]
        return bool(holder)


def test_each_utterance_is_spoken_in_the_voice_picked_for_its_session(tmp_path):
    voice = FakeVoice()
    picked = {"a": VoiceSpec(("af_heart",)), "b": VoiceSpec(("bm_george",))}
    sp = Speaker(lambda t: t, voice, FakePlayer(), tmp_path, FakeVoices(picked))
    sp.submit(Utterance("One.", kind="notice", session="a"))
    wait_idle(sp)
    sp.submit(Utterance("Two.", kind="notice", session="b"))
    wait_idle(sp)
    assert voice.voices == [picked["a"], picked["b"]]
    sp.close()


def test_an_explicit_voice_is_kept(tmp_path):
    voice = FakeVoice()
    chosen = VoiceSpec(("bf_emma",))
    sp = Speaker(lambda t: t, voice, FakePlayer(), tmp_path, FakeVoices({}))
    sp.submit(Utterance("Hi.", kind="notice", voice=chosen))
    wait_idle(sp)
    assert voice.voices == [chosen]
    sp.close()


def test_claim_reaches_the_voices(tmp_path):
    voices = FakeVoices({})
    sp = Speaker(lambda t: t, FakeVoice(), FakePlayer(), tmp_path, voices)
    sp.claim("a", "repo")
    sp.claim("", "repo")  # no holder: nothing to hold
    assert voices.claimed == [("a", "repo")]
    sp.close()


def test_a_claim_names_the_sessions_voice_and_returns_the_hold(tmp_path):
    voices = FakeVoices({"9:1": VoiceSpec(("am_michael",))})
    sp = Speaker(lambda t: t, FakeVoice(), FakePlayer(), tmp_path, voices)
    assert sp.claim("9:1", "repo", voice="bf_emma") == VoiceSpec(("am_michael",))
    assert voices.claimed == [("9:1", "repo", "bf_emma")]
    assert not hasattr(voices, "pinned")  # the hold decides; nothing is pinned over it
    sp.close()


def test_the_terminal_holds_the_voice_when_there_is_one(tmp_path):
    voices = FakeVoices({"9:1": VoiceSpec(("bm_george",)), "s": VoiceSpec(("af_heart",))})
    sp = Speaker(lambda t: t, FakeVoice(), FakePlayer(), tmp_path, voices)
    sp.submit(Utterance("Hi.", kind="notice", session="s", terminal="9:1"))
    sp.submit(Utterance("Hi.", kind="notice", session="s"))
    wait_idle(sp)
    assert voices.claimed == [("9:1", ""), ("s", "")]
    sp.close()


@pytest.fixture
def quick_unduck(monkeypatch):
    from keryx import speaker as speaker_mod

    monkeypatch.setattr(speaker_mod, "UNDUCK_AFTER", 0.05)


def wait_for(cond, timeout=3.0):
    deadline = time.time() + timeout
    while not cond():
        assert time.time() < deadline
        time.sleep(0.01)


def test_other_apps_duck_once_for_a_run_of_lines_then_come_back(make, quick_unduck):
    player = FakePlayer()
    sp = make(player)
    sp.submit(Utterance("One. Two. Three.", kind="notice"))
    sp.submit(Utterance("Four.", kind="notice"))
    wait_idle(sp)
    wait_for(lambda: player.events[-1:] == ["unduck"])
    assert player.events == ["duck", "unduck"]
    assert len(player.played) == 4


def test_ducking_starts_only_when_audio_plays(make, quick_unduck):
    player = FakePlayer()
    sp = make(player, shorten=lambda t: "")
    sp.submit(Utterance("```code```"))  # nothing to say
    wait_idle(sp)
    time.sleep(0.2)
    assert player.events == []


def test_a_reply_waiting_on_the_summarizer_does_not_hold_the_music_down(make, quick_unduck):
    player = FakePlayer()
    loaded = threading.Event()

    def slow(text):
        loaded.wait(5)
        return "Later."

    sp = make(player, shorten=slow)
    sp.submit(Utterance("Now.", kind="notice"))
    sp.submit(Utterance("a long reply"))
    wait_for(lambda: player.events == ["duck", "unduck"])  # back up while the model loads
    loaded.set()
    wait_idle(sp)
    wait_for(lambda: player.events == ["duck", "unduck", "duck", "unduck"])


def test_cutting_speech_off_brings_the_music_back(make, quick_unduck):
    player = FakePlayer(hold=True)
    sp = make(player)
    sp.submit(Utterance("Long line.", session="a"))
    assert player.started.wait(2)
    cut(sp, "a")
    wait_idle(sp)
    wait_for(lambda: player.events == ["duck", "unduck"])


def test_a_ducking_error_does_not_silence_speech(tmp_path, quick_unduck):
    class BrokenDuck(FakePlayer):
        def duck(self):
            raise OSError("powershell died")

    player = BrokenDuck()
    sp = Speaker(lambda t: t, FakeVoice(), player, tmp_path)
    sp.submit(Utterance("Still heard.", kind="notice"))
    wait_idle(sp)
    assert len(player.played) == 1
    sp.close()


def test_closing_while_ducked_brings_the_music_back(tmp_path):
    player = FakePlayer()
    sp = Speaker(lambda t: t, FakeVoice(), player, tmp_path)
    sp.submit(Utterance("Hi.", kind="notice"))
    wait_idle(sp)
    sp.close()
    assert player.events == ["duck", "unduck"]


def test_again_says_a_holders_last_line_in_the_same_voice(tmp_path):
    voice = FakeVoice()
    picked = {"9:1": VoiceSpec(("bm_george",)), "8:1": VoiceSpec(("af_heart",))}
    sp = Speaker(lambda t: "The gist.", voice, FakePlayer(), tmp_path, FakeVoices(picked))
    sp.submit(Utterance("a long reply", session="s", terminal="9:1"))
    sp.submit(Utterance("Other.", kind="notice", session="t", terminal="8:1"))
    wait_idle(sp)
    assert sp.again("9:1") is True
    wait_idle(sp)
    assert list(sp.spoken)[-1] == "The gist."
    assert voice.voices[-1] == picked["9:1"]
    sp.close()


def test_again_with_nothing_said_yet_reports_it(make):
    sp = make()
    assert sp.again("9:1") is False
    assert sp.again("") is False


def test_again_without_a_holder_says_the_latest_line(make):
    sp = make()
    sp.submit(Utterance("First.", kind="notice", session="a"))
    wait_idle(sp)
    sp.submit(Utterance("Second.", kind="notice", session="b"))
    wait_idle(sp)
    assert sp.again("") is True
    wait_idle(sp)
    assert list(sp.spoken)[-1] == "Second."


def test_again_keeps_the_repo_announcement(make):
    sp = make()
    sp.submit(Utterance("Done.", kind="notice", session="a", source="ariadne"))
    wait_idle(sp)
    sp.again("a")
    wait_idle(sp)
    assert list(sp.spoken)[-4:] == ["ariadne:", "Done.", "ariadne:", "Done."]


def test_spoken_keeps_announcement_before_sentence_when_playback_lags(make):
    announce_started = threading.Event()
    release_announce = threading.Event()

    class LaggingAnnouncePlayer(FakePlayer):
        def play(self, wav, seconds, interrupt):
            # Hold each round's first clip, the announcement, until the body is synthesized.
            if not announce_started.is_set():
                announce_started.set()
                release_announce.wait(2)
            return super().play(wav, seconds, interrupt)

    sp = make(LaggingAnnouncePlayer())
    sp.submit(Utterance("Done.", kind="notice", session="a", source="ariadne"))
    assert announce_started.wait(2)
    wait_queued(sp)
    release_announce.set()
    wait_idle(sp)

    announce_started.clear()
    release_announce.clear()
    sp.again("a")
    assert announce_started.wait(2)
    wait_queued(sp)
    release_announce.set()
    wait_idle(sp)
    assert list(sp.spoken)[-4:] == ["ariadne:", "Done.", "ariadne:", "Done."]


def test_a_cut_off_announcement_is_not_recorded_as_heard(make):
    player = FakePlayer(hold=True)
    sp = make(player)
    sp.submit(Utterance("Done.", kind="notice", session="a", source="ariadne"))
    assert player.started.wait(2)
    cut(sp, "a")  # cuts off the repo name partway
    player.release.set()
    wait_idle(sp)
    assert "ariadne:" not in sp.spoken


def test_a_clip_that_fails_to_play_is_not_recorded(make):
    class BrokenPlayer(FakePlayer):
        def play(self, wav, seconds, interrupt):
            raise OSError("no audio device")

    sp = make(BrokenPlayer())
    sp.submit(Utterance("Done.", kind="notice", session="a", source="ariadne"))
    wait_idle(sp)
    assert list(sp.spoken) == []


def test_pronunciations_change_what_is_synthesized_not_what_is_logged(tmp_path):
    said = []

    class Ears(FakeVoice):
        def synth(self, text, voice=None):
            said.append(text)
            return super().synth(text, voice)

    sp = Speaker(lambda t: t, Ears(), FakePlayer(), tmp_path, pronounce=str.upper)
    sp.submit(Utterance("ajsoftworks is done.", kind="notice"))
    wait_idle(sp)
    assert said == ["AJSOFTWORKS IS DONE."]
    assert list(sp.spoken) == ["ajsoftworks is done."]
    sp.close()


def test_again_cuts_off_the_line_it_repeats(tmp_path):
    player = FakePlayer(hold=True)
    sp = Speaker(lambda t: t, FakeVoice(), player, tmp_path)
    sp.submit(Utterance("One. Two. Three.", kind="notice", session="s"))
    assert player.started.wait(2)
    assert sp.again("s") is True
    player.release.set()
    wait_idle(sp)
    # "One." was cut off, then the whole line played again; "Two." and "Three." never twice.
    assert player.played.count("keryx-0.wav") == 1
    assert list(sp.spoken)[-3:] == ["One.", "Two.", "Three."]


def test_again_keeps_a_new_reply_still_with_the_summarizer(tmp_path):
    loaded = threading.Event()

    def slow(text):
        loaded.wait(5)
        return "New gist."

    sp = Speaker(slow, FakeVoice(), FakePlayer(), tmp_path)
    sp.submit(Utterance("Old line.", kind="notice", session="s"))
    wait_idle(sp)
    sp.submit(Utterance("a new reply", session="s"))
    assert sp.again("s") is True
    loaded.set()
    wait_idle(sp)
    assert list(sp.spoken)[-2:] == ["Old line.", "New gist."]
    sp.close()


def test_the_name_is_announced_when_the_line_before_it_was_cut_off_unheard(make):
    player = FakePlayer(hold=True)
    sp = make(player)
    sp.submit(Utterance("X.", session="a", source="ariadne"))
    assert player.started.wait(2)
    sp.submit(Utterance("Y.", session="b", source="ariadne"))
    wait_queued(sp)  # Y is synthesizing, blocked
    cut(sp, "a")
    player.release.set()
    wait_idle(sp)
    assert list(sp.spoken)[-2:] == ["ariadne:", "Y."]


def test_again_keeps_a_reply_waiting_behind_the_line_being_said(make):
    player = FakePlayer(hold=True)
    sp = make(player)
    sp.submit(Utterance("One. Two. Three. Four. Five.", kind="notice", session="s"))
    assert player.started.wait(2)
    sp.submit(Utterance("Later.", kind="notice", session="s"))
    wait_for(lambda: len(sp._pending) == 1)  # shortened, not yet synthesizing
    assert sp.again("s") is True
    player.release.set()
    wait_idle(sp)
    assert "Later." in sp.spoken
    assert list(sp.spoken)[-6:] == ["Later.", "One.", "Two.", "Three.", "Four.", "Five."]


def test_a_line_not_yet_playing_cannot_be_said_again(make):
    player = FakePlayer(hold=True)
    sp = make(player)
    sp.submit(Utterance("Heard.", kind="notice", session="a"))
    assert player.started.wait(2)
    sp.submit(Utterance("Not yet.", kind="notice", session="b"))
    wait_queued(sp)  # synthesized, queued behind the first
    assert sp.again("b") is False
    player.release.set()
    wait_idle(sp)
    assert sp.again("b") is True


def test_a_replayed_line_is_announced_even_when_its_name_was_just_heard(make):
    sp = make()
    sp.submit(Utterance("Done.", kind="notice", session="a", source="ariadne"))
    wait_idle(sp)
    sp.submit(Utterance("More.", kind="notice", session="b", source="ariadne"))
    wait_idle(sp)
    sp.again("a")
    wait_idle(sp)
    assert list(sp.spoken)[-2:] == ["ariadne:", "Done."]


def test_a_replay_cuts_no_line_that_was_not_heard_yet(make):
    player = FakePlayer(hold=True)
    sp = make(player)
    sp.submit(Utterance("Old.", kind="notice", session="a"))
    player.release.set()
    wait_idle(sp)
    player.release.clear()
    player.started.clear()
    sp.submit(Utterance("Playing.", kind="notice", session="b"))
    assert player.started.wait(2)
    sp.submit(Utterance("New.", kind="notice", session="a"))
    wait_queued(sp)  # synthesized, waiting for playback
    assert sp.again("a") is True
    player.release.set()
    wait_idle(sp)
    assert list(sp.spoken) == ["Old.", "Playing.", "New.", "Old."]


def heard_to_the_end(player):
    """Wrap `player.play` to list the clips that were not cut off."""
    whole, play = [], player.play

    def recorded(wav, seconds, interrupt):
        done = play(wav, seconds, interrupt)
        if done:
            whole.append(wav.name)
        return done

    player.play = recorded
    return whole


def test_a_replay_leaves_another_sessions_line_playing(make):
    player = FakePlayer()
    whole = heard_to_the_end(player)
    sp = make(player)
    sp.submit(Utterance("Old.", kind="notice", session="a", terminal="9:1"))
    wait_idle(sp)
    player.release.clear()
    player.started.clear()
    sp.submit(Utterance("Elsewhere.", kind="notice", session="b", terminal="8:1"))
    assert player.started.wait(2)
    assert sp.again("9:1") is True
    time.sleep(0.05)  # a wrong cut lands within one 10 ms poll
    player.release.set()
    wait_idle(sp)
    assert len(whole) == 3


def test_a_replay_cuts_the_line_its_terminal_is_saying_under_another_session(make):
    player = FakePlayer(hold=True)
    whole = heard_to_the_end(player)
    sp = make(player)
    sp.submit(Utterance("Before the clear.", kind="notice", session="old", terminal="9:1"))
    assert player.started.wait(2)
    with sp._cond:  # as after a `/clear`: the terminal's last line is under its new session
        sp._last["9:1"] = dataclasses.replace(sp._last["9:1"], session="new")
    assert sp.again("9:1") is True
    wait_for(lambda: len(player.played) == 2)  # the first was cut, or the second would wait
    player.release.set()
    wait_idle(sp)
    assert len(whole) == 1


def test_asking_again_twice_says_the_line_once(make):
    player = FakePlayer()
    sp = make(player)
    sp.submit(Utterance("Old.", kind="notice", session="a"))
    wait_idle(sp)
    player.release.clear()
    player.started.clear()
    sp.submit(Utterance("Playing.", kind="notice", session="b"))
    assert player.started.wait(2)
    for _ in range(3):
        assert sp.again("a") is True
    player.release.set()
    wait_idle(sp)
    assert list(sp.spoken) == ["Old.", "Playing.", "Old."]


def test_asking_again_keeps_a_waiting_replay_of_another_line(make):
    class StepPlayer(FakePlayer):
        """Holds each clip until `step` lets one through."""

        def __init__(self):
            super().__init__()
            self.step = threading.Semaphore(0)

        def play(self, wav, seconds, interrupt):
            self.played.append(wav.name)
            while not self.step.acquire(timeout=0.01):
                if interrupt.is_set():
                    return False
            return True

    player = StepPlayer()
    sp = make(player)
    sp.submit(Utterance("One. Two.", kind="notice", session="a"))
    wait_for(lambda: len(player.played) == 1)
    sp.submit(Utterance("Other.", kind="notice", session="a"))
    assert sp.again("a") is True  # cuts "One.", and its replay waits behind "Other."
    wait_for(lambda: len(player.played) == 2)
    assert sp.again("a") is True  # cuts "Other.", and must leave that replay alone
    wait_for(lambda: len(player.played) == 3)  # the cut has landed
    for _ in range(3):
        player.step.release()
    wait_idle(sp)
    assert list(sp.spoken) == ["One.", "Other.", "One.", "Two.", "Other."]


def test_a_line_becomes_the_last_one_in_the_same_step_as_it_is_heard(make):
    sp = make()
    seen = []
    remember = sp._remember

    def try_lock():
        if got := sp._cond.acquire(timeout=0.05):
            sp._cond.release()
        seen.append(got)

    def spy(utt):
        other = threading.Thread(target=try_lock)
        other.start()
        other.join()
        remember(utt)

    sp._remember = spy
    sp.submit(Utterance("New.", kind="notice", session="a"))
    wait_idle(sp)
    assert seen == [False]  # no replay can get in between


def test_a_replayed_line_keeps_its_repo_when_the_name_was_not_said_the_first_time(make):
    sp = make()
    sp.submit(Utterance("One.", kind="notice", session="a", source="ariadne"))
    sp.submit(Utterance("Two.", kind="notice", session="b", source="ariadne"))
    wait_idle(sp)  # Two. was not announced: ariadne had just been named
    sp.submit(Utterance("Other.", kind="notice", session="c", source="pharos"))
    wait_idle(sp)
    sp.again("b")
    wait_idle(sp)
    assert list(sp.spoken)[-2:] == ["ariadne:", "Two."]


def test_speaker_render_writes_wav_and_plays_nothing(tmp_path):
    player = FakePlayer()
    voice = FakeVoice()
    sp = Speaker(lambda t: t, voice, player, tmp_path / "audio")
    out = tmp_path / "out.wav"
    dur = sp.render("Slide one. Slide two.", out, VoiceSpec(("am_michael",)))
    assert dur > 0
    assert out.exists()
    assert player.played == []
    assert voice.voices == [VoiceSpec(("am_michael",)), VoiceSpec(("am_michael",))]
    sp.close()


def test_speaker_render_applies_pronounce(tmp_path):
    player = FakePlayer()

    class CapturingVoice(FakeVoice):
        def __init__(self):
            super().__init__()
            self.texts = []

        def synth(self, text, voice=None):
            self.texts.append(text)
            return super().synth(text, voice)

    capturing = CapturingVoice()
    sp = Speaker(
        lambda t: t,
        capturing,
        player,
        tmp_path / "audio",
        pronounce=lambda s: s.replace("Klepsydra", "clepsydra"),
    )
    out = tmp_path / "out.wav"
    sp.render("Look at Klepsydra.", out)
    assert capturing.texts == ["Look at clepsydra."]
    assert player.played == []
    sp.close()


def test_volume_is_read_at_each_clip_and_applies_to_the_next_sentence(tmp_path):
    import soundfile as sf

    from keryx.config import Config

    class ToneVoice:
        def synth(self, text, voice=None):
            return np.full(240, 0.5, dtype=np.float32), 24000

        def has(self, spec):
            return True

    class RecordingPlayer(FakePlayer):
        def __init__(self):
            super().__init__()
            self.peaks: list[float] = []

        def play(self, wav, seconds, interrupt):
            data, _ = sf.read(wav)
            self.peaks.append(float(np.abs(data).max()))
            return super().play(wav, seconds, interrupt)

    player = RecordingPlayer()
    sp = Speaker(lambda t: t, ToneVoice(), player, tmp_path)
    try:
        sp.submit(Utterance("First.", kind="notice", source="ariadne"))
        wait_idle(sp)

        Config(volume=50).save()
        sp.submit(Utterance("Second.", kind="notice", source="pharos"))
        wait_idle(sp)

        Config(volume=0).save()
        sp.submit(Utterance("Third.", kind="notice", source="ariadne"))
        wait_idle(sp)
    finally:
        sp.close()

    # Clips: ariadne (100), First (100), pharos (50), Second (50), cached ariadne (0), Third (0).
    assert len(player.peaks) == 6
    assert player.peaks[0] == pytest.approx(0.5, abs=1e-3)
    assert player.peaks[1] == pytest.approx(0.5, abs=1e-3)
    assert player.peaks[2] == pytest.approx(0.05, abs=1e-3)
    assert player.peaks[3] == pytest.approx(0.05, abs=1e-3)
    assert player.peaks[4] == 0.0
    assert player.peaks[5] == 0.0


def test_the_reply_clip_is_kept_before_volume(tmp_path):
    class ToneVoice:
        def synth(self, text, voice=None):
            return np.full(240, 0.5, dtype=np.float32), 24000

        def has(self, spec):
            return True

    from keryx.replies import ReplyClips

    class Replies(ReplyClips):
        def __init__(self):  # no folder: save only records
            super().__init__(None)
            self.saved: list = []

        def save(self, session, sentences, text, at):
            self.saved.append((session, sentences))

    replies = Replies()
    sp = Speaker(
        lambda t: t, ToneVoice(), FakePlayer(), tmp_path, replies=replies, volume=lambda: 0
    )
    try:
        sp.submit(Utterance("Done.", kind="reply", session="s1"))
        wait_idle(sp)
    finally:
        sp.close()
    # Muted as it played, but a replay later (at whatever volume then) has the real audio.
    ((session, clips),) = replies.saved
    assert session == "s1"
    assert [float(np.abs(samples).max()) for samples, _ in clips] == [0.5]


class CountingVoice(FakeVoice):
    """Says its nth sentence at level n / 1000, for `seconds`."""

    def __init__(self, seconds=0.01):
        super().__init__()
        self.seconds = seconds

    def synth(self, text, voice=None):
        super().synth(text, voice)
        level = len(self.voices) / 1000
        return np.full(round(24000 * self.seconds), level, dtype=np.float32), 24000


class HearingPlayer(FakePlayer):
    """Records the level of each clip, read as it starts and again as it ends."""

    def __init__(self, hold=False):
        super().__init__(hold)
        self.heard = []

    def play(self, wav, seconds, interrupt):
        import soundfile as sf

        first = float(sf.read(wav)[0].max())
        done = super().play(wav, seconds, interrupt)
        time.sleep(0.002)  # so that a slot written too early is seen
        self.heard.append((round(first, 3), round(float(sf.read(wav)[0].max()), 3)))
        return done


def test_audio_waiting_in_memory_is_heard_in_order_and_never_overwritten(tmp_path):
    player, voice = HearingPlayer(hold=True), CountingVoice()
    sp = Speaker(lambda t: t, voice, player, tmp_path)
    for i in range(6):  # 30 sentences, far more than there are slots
        sp.submit(Utterance(" ".join(f"S{i}{n}." for n in range(5)), session=f"s{i}"))
    wait_for(lambda: player.played and len(voice.voices) == 30)  # all made during the first clip
    assert len(player.played) == 1 and len(list(tmp_path.glob("*.wav"))) <= 4
    player.release.set()
    wait_idle(sp, 10)
    sp.close()
    assert player.heard == [(n / 1000, n / 1000) for n in range(1, 31)]


def test_a_volume_change_is_heard_at_the_very_next_clip(tmp_path):
    player, volume = HearingPlayer(hold=True), [100]
    sp = Speaker(lambda t: t, CountingVoice(), player, tmp_path, volume=lambda: volume[0])
    sp.submit(Utterance("One. Two. Three.", session="a"))
    wait_for(lambda: sp._play_q.full())  # Two is on disk already
    volume[0] = 0
    player.release.set()
    wait_idle(sp)
    sp.close()
    assert player.heard == [(0.001, 0.001), (0.0, 0.0), (0.0, 0.0)]
    assert player.played == ["keryx-0.wav", "keryx-1.wav", "keryx-2.wav"]


def test_a_volume_that_cannot_be_read_does_not_end_speech(tmp_path):
    reads = []

    def volume():
        reads.append(1)
        if len(reads) % 2 == 0:  # as each clip comes up to play
            raise RuntimeError("no volume")
        return 100

    sp = Speaker(lambda t: t, FakeVoice(), FakePlayer(), tmp_path, volume=volume)
    for text in ("One.", "Two."):
        sp.submit(Utterance(text))
        wait_idle(sp)
    sp.close()
    assert list(sp.spoken) == ["One.", "Two."]


def test_a_long_text_is_not_all_held_in_memory(tmp_path):
    player = FakePlayer(hold=True)
    voice = CountingVoice(seconds=30)
    sp = Speaker(lambda t: t, voice, player, tmp_path)
    document = " ".join(f"S{n}." for n in range(100))
    sp.submit(Utterance(document, kind="notice"))
    assert player.started.wait(5)
    time.sleep(0.5)
    made = len(voice.voices)
    assert 5 <= made <= 9, "120 s in memory, two on disk, one playing, one in hand each way"
    sp.submit(Utterance("After it.", kind="notice"))
    sp._cancel(lambda u: u.text == document)
    player.release.set()
    wait_idle(sp)
    assert list(sp.spoken)[-1] == "After it.", "a cut text gives way at once"
    assert len(voice.voices) == made + 1
    sp.close()


def test_a_long_text_does_not_hold_the_audio_it_has_played(tmp_path):
    made: list[weakref.ref] = []
    held: list[int] = []

    class Watched(CountingVoice):
        def synth(self, text, voice=None):
            audio, rate = super().synth(text, voice)
            made.append(weakref.ref(audio))
            return audio, rate

    class Counting(FakePlayer):
        def play(self, wav, seconds, interrupt):
            held.append(sum(ref() is not None for ref in made))
            super().play(wav, seconds, interrupt)

    sp = Speaker(lambda t: t, Watched(seconds=30), Counting(), tmp_path)
    sp.submit(Utterance(" ".join(f"S{n}." for n in range(40)), kind="notice"))
    wait_idle(sp, 20)
    sp.close()
    assert len(made) == 40
    assert max(held) <= 10, "about two minutes of it, not twenty"


def test_a_long_text_is_said_to_its_end(tmp_path):
    sp = Speaker(lambda t: t, CountingVoice(seconds=30), FakePlayer(), tmp_path)
    sentences = [f"S{n}." for n in range(40)]
    sp.submit(Utterance(" ".join(sentences), kind="notice"))
    wait_idle(sp, 20)
    sp.close()
    assert list(sp.spoken) == sentences


def test_a_cut_text_gives_way_while_another_line_still_plays(tmp_path):
    player, voice = FakePlayer(hold=True), CountingVoice(seconds=30)
    sp = Speaker(lambda t: t, voice, player, tmp_path)
    sp.submit(Utterance("Playing.", kind="notice", session="a"))
    assert player.started.wait(2)
    sp.submit(Utterance(" ".join(f"S{n}." for n in range(100)), kind="notice", session="b"))
    wait_for(lambda: sp._held >= 120)
    time.sleep(0.05)
    made = len(voice.voices)
    sp.submit(Utterance("The reply.", session="c"))
    wait_for(lambda: sp._pending)  # behind the text, which waits for room
    cut(sp, "b")
    wait_for(lambda: len(voice.voices) == made + 1)  # the reply, with the first line still playing
    assert len(player.played) == 1
    player.release.set()
    wait_idle(sp)
    sp.close()


def test_the_music_stays_down_while_the_next_sentence_is_written(
    tmp_path, quick_unduck, monkeypatch
):
    from keryx import speaker as speaker_mod

    write = speaker_mod.write_wav

    def slow(path, samples, rate):
        time.sleep(0.2)  # longer than the quiet that brings the music back
        return write(path, samples, rate)

    monkeypatch.setattr(speaker_mod, "write_wav", slow)
    player = FakePlayer()
    sp = Speaker(lambda t: t, FakeVoice(), player, tmp_path)
    sp.submit(Utterance("One. Two. Three."))
    wait_idle(sp)
    wait_for(lambda: player.events[-1:] == ["unduck"])
    sp.close()
    assert player.events == ["duck", "unduck"]


def test_a_long_text_left_unheard_does_not_hold_up_closing(tmp_path):
    voice = CountingVoice(seconds=30)
    sp = Speaker(lambda t: t, voice, FakePlayer(hold=True), tmp_path)
    sp.submit(Utterance(" ".join(f"S{n}." for n in range(100)), kind="notice"))
    wait_for(lambda: sp._held >= 120)
    with sp._cond:
        sp._closed = True
        sp._cond.notify_all()
    sp._threads[1].join(2)
    assert not sp._threads[1].is_alive() and len(voice.voices) < 10
    sp.stop()
    sp.close()


def test_a_slot_that_cannot_be_written_does_not_silence_later_speech(tmp_path, caplog, monkeypatch):
    from keryx import speaker as speaker_mod

    write, broken = speaker_mod.write_wav, [True]

    def flaky(path, samples, rate):
        if broken:
            broken.pop()
            raise OSError("disk full")
        return write(path, samples, rate)

    monkeypatch.setattr(speaker_mod, "write_wav", flaky)
    sp = Speaker(lambda t: t, FakeVoice(), FakePlayer(), tmp_path)
    sp.submit(Utterance("First.", session="s1"))
    sp.submit(Utterance("Second."))
    wait_idle(sp)
    sp.close()
    assert list(sp.spoken) == ["Second."]
    assert sp._unplayed == 0 and sp._quiet()
    assert [r for r in caplog.records if getattr(r, "event", None) == "clip.write_failed"]


def test_closing_waits_once_for_all_its_threads(tmp_path):
    go, busy = threading.Event(), threading.Event()

    class Hung(FakeVoice):
        def synth(self, text, voice=None):
            busy.set()
            go.wait(10)
            return super().synth(text, voice)

    sp = Speaker(lambda t: t, Hung(), FakePlayer(), tmp_path)
    sp.submit(Utterance("One.", kind="notice"))
    assert busy.wait(5)
    began = time.monotonic()
    sp.close(0.5)
    assert 0.4 < time.monotonic() - began < 1.0
    go.set()


def test_a_summarizer_that_hangs_holds_up_the_exit_for_its_own_wait_only(tmp_path, monkeypatch):
    go, busy = threading.Event(), threading.Event()
    monkeypatch.setattr("keryx.speaker.SHORTEN_WAIT", 0.3)
    sp = Speaker(lambda t: str(busy.set() or go.wait(10)), FakeVoice(), FakePlayer(), tmp_path)
    sp.submit(Utterance("One.", session="s"))
    assert busy.wait(5)
    began = time.monotonic()
    sp.close(5.0)
    assert 0.2 < time.monotonic() - began < 2.0
    go.set()


def test_no_reply_is_held_once_it_has_been_said(tmp_path):
    held = []

    class Watched(FakeVoice):
        def synth(self, text, voice=None):
            audio, rate = super().synth(text, voice)
            audio = np.array(audio)
            held.append(weakref.ref(audio))
            return audio, rate

    sp = Speaker(lambda t: t, Watched(), FakePlayer(), tmp_path)
    sp.submit(Utterance("One. Two. Three. Four.", session="s"))
    wait_idle(sp)
    gc.collect()
    assert len(held) == 4 and sum(ref() is not None for ref in held) <= 1, "the one last played"
    sp.close()
