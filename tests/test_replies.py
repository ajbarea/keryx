import json
import os
import re
import threading
import time
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from test_speaker import FakePlayer, FakeVoice, wait_idle

from keryx.replies import GAP, ReplyClips, mark_of, replies_dir
from keryx.speaker import Speaker, Utterance

S1 = "3f1c0a52-7b1e-4c0e-9a55-2f6f0d1d7a10"
S2 = "9b8d2c0c-509e-42f8-ab6c-af373626b4d5"
RATE = 24000


@pytest.fixture
def klepsydra(tmp_path):
    (tmp_path / "fleet").mkdir()
    return tmp_path


def tone(n, value=0.5):
    return np.full(n, value, dtype=np.float32), RATE


def files_of(folder, **more):
    """A ReplyClips that writes before it returns."""
    return ReplyClips(folder, background=False, **more)


def keep(clips, session, sentences, text="Done.", at=1000.0):
    clips.save(session, sentences, text, at)


def files(folder):
    return sorted(p.name for p in folder.iterdir())


def marked(klepsydra, session=S1):
    return json.loads((klepsydra / "replies" / f"{session}.json").read_text())


def both(*sessions):
    return sorted(f"{s}.{end}" for s in sessions for end in ("wav", "json"))


def test_the_folder_sits_beside_the_fleet_folder(tmp_path):
    assert replies_dir(tmp_path / "fleet") == tmp_path / "replies"
    assert replies_dir(None) is None


def test_a_reply_is_one_clip_with_a_gap_between_sentences(klepsydra):
    keep(files_of(replies_dir(klepsydra / "fleet")), S1, [tone(2400, 0.5), tone(1200, -0.25)])
    samples, rate = sf.read(klepsydra / "replies" / f"{S1}.wav", dtype="float32")
    assert rate == RATE
    assert len(samples) == 2400 + round(RATE * GAP) + 1200
    assert samples[2400 + 10] == 0.0, "silence between the sentences"
    assert samples[0] == pytest.approx(0.5, abs=1e-3), "the first sentence first"
    assert samples[-1] == pytest.approx(-0.25, abs=1e-3)


def test_a_later_reply_replaces_the_sessions_clip(klepsydra):
    clips = files_of(replies_dir(klepsydra / "fleet"))
    keep(clips, S1, [tone(2400)])
    keep(clips, S1, [tone(480)])
    assert len(sf.read(klepsydra / "replies" / f"{S1}.wav")[0]) == 480
    assert files(klepsydra / "replies") == both(S1), "no temp file left"


def test_nothing_is_written_without_klepsydra_or_a_session(tmp_path, klepsydra):
    keep(files_of(replies_dir(tmp_path / "missing" / "fleet")), S1, [tone(240)])
    assert not (tmp_path / "missing").exists(), "klepsydra not installed: no folder made"
    clips = files_of(replies_dir(klepsydra / "fleet"))
    for session in ("", "not-a-session", "../" + S1, S1.upper()):
        keep(clips, session, [tone(240)])
    keep(files_of(replies_dir(klepsydra / "fleet"), enabled=False), S1, [tone(240)])
    assert not (klepsydra / "replies").exists()


def test_no_sentences_removes_the_sessions_clip(klepsydra):
    clips = files_of(replies_dir(klepsydra / "fleet"))
    keep(clips, S1, [tone(240)])
    keep(clips, S2, [tone(240)])
    keep(clips, S1, [])
    assert files(klepsydra / "replies") == sorted([f"{S1}.json", *both(S2)])
    assert marked(klepsydra)["bytes"] == 0, "nothing to hear, and none coming"


def test_a_klepsydra_folder_without_fleet_gets_no_clips(tmp_path):
    keep(files_of(replies_dir(tmp_path / "fleet")), S1, [tone(240)])
    assert list(tmp_path.iterdir()) == []


def test_a_symlinked_replies_folder_is_not_written_through(klepsydra, tmp_path_factory):
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    (klepsydra / "replies").symlink_to(elsewhere)
    keep(files_of(replies_dir(klepsydra / "fleet")), S1, [tone(240)])
    assert list(elsewhere.iterdir()) == []


def test_a_symlinked_fleet_folder_gets_no_clips(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "fleet").symlink_to(tmp_path / "real")
    keep(files_of(replies_dir(tmp_path / "fleet")), S1, [tone(240)])
    assert not (tmp_path / "replies").exists()


def test_a_sentence_at_another_rate_is_left_out(klepsydra):
    keep(
        files_of(replies_dir(klepsydra / "fleet")),
        S1,
        [tone(240), (np.zeros(100, np.float32), 16000)],
    )
    assert len(sf.read(klepsydra / "replies" / f"{S1}.wav")[0]) == 240


def test_only_the_newest_clips_are_kept_and_stale_temp_files_go(klepsydra):
    clips = files_of(replies_dir(klepsydra / "fleet"), keep=2)
    folder = klepsydra / "replies"
    folder.mkdir()
    stale = folder / f"tmp-1-{S2}.wav"
    stale.write_bytes(b"x")
    os.utime(stale, (time.time() - 120, time.time() - 120))
    fresh = folder / f"tmp-2-{S2}.wav"
    fresh.write_bytes(b"x")
    other = folder / "notes.txt"
    other.write_text("not ours")
    sessions = [f"0000000{i}-0000-4000-8000-000000000000" for i in range(4)]
    for i, s in enumerate(sessions):
        keep(clips, s, [tone(240)])
        for f in both(s):
            os.utime(folder / f, (1000 + i, 1000 + i))
    keep(clips, S1, [tone(240)])
    assert files(folder) == sorted([*both(S1, sessions[3]), fresh.name, "notes.txt"])


def test_a_write_failure_is_swallowed_and_leaves_no_temp_file(klepsydra, monkeypatch):
    def broken(path, samples, rate):
        path.write_bytes(b"half a clip")
        raise OSError("disk full")

    monkeypatch.setattr("keryx.replies.write_wav", broken)
    keep(files_of(replies_dir(klepsydra / "fleet")), S1, [tone(240)])
    assert list((klepsydra / "replies").iterdir()) == []


CONTRACT = Path(__file__).parent.parent / "docs" / "reply-clips.md"


def test_the_marks_are_the_ones_the_contract_lists():
    rows = re.findall(
        r"^\| (`.+`)( 4,000 times)? \| `([0-9a-f]{32})` \|$", CONTRACT.read_text(), re.M
    )
    assert len(rows) == 3
    for shown, many, mark in rows:
        text = shown.strip("`").replace("\\n", "\n").replace("\\t", "\t") * (4000 if many else 1)
        assert mark_of(text) == mark


def test_a_mark_ignores_white_space_and_what_is_past_its_end():
    assert mark_of(" a\r\n b\t") == mark_of("ab")
    assert mark_of("a\u00a0b") != mark_of("ab"), "only the six named characters"
    assert mark_of("x" * 4000 + "y") == mark_of("x" * 4000) != mark_of("x" * 3999)
    assert mark_of("a\ud83d") == mark_of("a\ufffd"), "half a pair, as a cut JSON string leaves"
    assert mark_of("") == mark_of(" \n")


def test_the_mark_names_the_reply_its_time_and_the_clips_size(klepsydra):
    keep(files_of(replies_dir(klepsydra / "fleet")), S1, [tone(240)], "All done.", 1792520221.2345)
    size = (klepsydra / "replies" / f"{S1}.wav").stat().st_size
    assert marked(klepsydra) == {
        "v": 1,
        "mark": mark_of("All done."),
        "at": 1792520221.234,
        "bytes": size,
    }
    assert "done" not in (klepsydra / "replies" / f"{S1}.json").read_text().lower()


def test_the_mark_changes_before_the_clip(klepsydra, monkeypatch):
    clips = files_of(replies_dir(klepsydra / "fleet"))
    keep(clips, S1, [tone(240)], "Old.", 1000.0)
    clip = klepsydra / "replies" / f"{S1}.wav"
    seen, replace = [], os.replace

    def spied(src, dst):
        replace(src, dst)
        seen.append((Path(dst).suffix, marked(klepsydra)["bytes"] == clip.stat().st_size))

    monkeypatch.setattr("keryx.replies.os.replace", spied)
    keep(clips, S1, [tone(480)], "New.", 1001.0)
    assert seen == [(".json", False), (".wav", True)], (
        "in between, the size gives the old clip away"
    )


def test_an_older_reply_never_takes_a_newer_ones_place(klepsydra):
    clips = files_of(replies_dir(klepsydra / "fleet"))
    keep(clips, S1, [tone(480)], "Newer.", 2000.0)
    before = [(klepsydra / "replies" / n).read_bytes() for n in both(S1)]
    for sentences in ([tone(240)], []):
        keep(clips, S1, sentences, "Older.", 1999.0)
        assert [(klepsydra / "replies" / n).read_bytes() for n in both(S1)] == before
        assert files(klepsydra / "replies") == both(S1)
    keep(clips, S1, [tone(240)], "Same second.", 2000.0)
    assert marked(klepsydra)["mark"] == mark_of("Same second.")


@pytest.mark.parametrize(
    "there",
    ["", "{", "[]", "7", '{"at":null}', '{"at":"x"}', '{"at":NaN}', '{"at":1e999}', "[" * 4000,
     f'{{"at":{time.time() + 3600}}}', '{"at":1' + "0" * 400 + "}"],
)  # fmt: skip
def test_a_mark_that_cannot_be_believed_does_not_hold_up_a_clip(klepsydra, there):
    (klepsydra / "replies").mkdir()
    (klepsydra / "replies" / f"{S1}.json").write_text(there)
    keep(files_of(replies_dir(klepsydra / "fleet")), S1, [tone(240)])
    assert marked(klepsydra)["mark"] == mark_of("Done.")
    assert files(klepsydra / "replies") == both(S1)


def test_a_pipe_or_a_link_in_the_marks_place_is_replaced_without_waiting(klepsydra, tmp_path):
    clips, mark = files_of(replies_dir(klepsydra / "fleet")), klepsydra / "replies" / f"{S1}.json"
    mark.parent.mkdir()
    os.mkfifo(mark)
    saving = threading.Thread(target=keep, args=(clips, S1, [tone(240)]), daemon=True)
    saving.start()
    saving.join(5)
    assert not saving.is_alive() and marked(klepsydra)["bytes"] > 0
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text('{"at":5000}')
    mark.unlink()
    mark.symlink_to(elsewhere)
    keep(clips, S1, [tone(480)])
    assert not mark.is_symlink() and elsewhere.read_text() == '{"at":5000}'


def test_a_mark_with_no_clip_counts_as_a_session_kept(klepsydra):
    clips = files_of(replies_dir(klepsydra / "fleet"), keep=2)
    sessions = [f"0000000{i}-0000-4000-8000-000000000000" for i in range(3)]
    for i, s in enumerate(sessions):
        keep(clips, s, [] if i < 2 else [tone(240)])
        os.utime(klepsydra / "replies" / f"{s}.json", (1000 + i, 1000 + i))
    assert files(klepsydra / "replies") == sorted([f"{sessions[1]}.json", *both(sessions[2])])


def test_a_session_whose_clip_is_being_made_is_not_the_oldest(klepsydra):
    clips, folder = files_of(replies_dir(klepsydra / "fleet"), keep=2), klepsydra / "replies"
    s0, s1, s2 = (f"0000000{i}-0000-4000-8000-000000000000" for i in range(3))
    for i, s in enumerate((s0, s1)):
        keep(clips, s, [tone(240)], "Old.", 1000.0)
        for f in both(s):
            os.utime(folder / f, (1000 + i, 1000 + i))
    clips.begin(s0, "New.", 1001.0)
    keep(clips, s2, [tone(240)])
    assert files(folder) == sorted([*both(s0), *both(s2)])


def test_a_reply_is_announced_before_its_clip_is_made(klepsydra):
    clips, clip = files_of(replies_dir(klepsydra / "fleet")), klepsydra / "replies" / f"{S1}.wav"
    keep(clips, S1, [tone(240)], "Old.", 1000.0)
    old = clip.read_bytes()
    clips.begin(S1, "New.", 1001.0)
    assert marked(klepsydra) == {"v": 1, "mark": mark_of("New."), "at": 1001.0}, "no size: coming"
    assert clip.read_bytes() == old, "still there to be heard until the new one is"
    clips.begin(S1, "Older.", 1000.5)
    assert marked(klepsydra)["mark"] == mark_of("New.")
    keep(clips, S1, [tone(480)], "New.", 1001.0)
    assert marked(klepsydra)["bytes"] == clip.stat().st_size


def test_a_reply_is_never_older_than_its_own_mark(klepsydra):
    clips = files_of(replies_dir(klepsydra / "fleet"))
    at = 1792520221.2346  # the mark holds .235, which is later
    clips.begin(S1, "Done.", at)
    keep(clips, S1, [tone(240)], "Done.", at)
    assert files(klepsydra / "replies") == both(S1) and marked(klepsydra)["bytes"] > 0


def test_writes_wait_for_no_one_and_closing_finishes_them(klepsydra, monkeypatch):
    from keryx import replies

    go, write = threading.Event(), replies.write_wav
    monkeypatch.setattr(replies, "write_wav", lambda *a: (go.wait(5), write(*a)))
    clips = ReplyClips(replies_dir(klepsydra / "fleet"))
    began = time.monotonic()
    for n in range(3):
        clips.begin(S1, f"Reply {n}.", 1000.0 + n)
        keep(clips, S1, [tone(240 * (n + 1))], f"Reply {n}.", 1000.0 + n)
    assert time.monotonic() - began < 1
    go.set()
    clips.close(time.monotonic() + 5)
    assert marked(klepsydra)["mark"] == mark_of("Reply 2."), "in order, and all of them"
    assert files(klepsydra / "replies") == both(S1)
    keep(clips, S2, [tone(240)])
    assert files(klepsydra / "replies") == both(S1), "closed"


def test_a_hung_drive_holds_up_neither_speech_nor_the_exit(klepsydra, monkeypatch):
    from keryx import replies

    go, busy = threading.Event(), threading.Event()
    monkeypatch.setattr(replies, "write_wav", lambda *a: (busy.set(), go.wait(10)))
    clips = ReplyClips(replies_dir(klepsydra / "fleet"))
    keep(clips, S1, [tone(240)], "Done.", 999.0)
    assert busy.wait(5)
    for n in range(replies.WAITING * 2):
        keep(clips, S1, [tone(240)], "Done.", 1000.0 + n)
    assert clips._writer._todo.qsize() == replies.WAITING, "what waits is bounded"
    began = time.monotonic()
    clips.close(began + 0.5)
    assert 0.4 < time.monotonic() - began < 0.9, "one wait, for the queue and the write together"
    go.set()


class Recorder(ReplyClips):
    def __init__(self):
        super().__init__(None)
        self.saved: list[tuple[str, int]] = []

        self.replies: list[tuple[str, float]] = []
        self.begun: list[tuple[str, str, float]] = []

    def save(self, session, sentences, text, at):
        self.saved.append((session, len(sentences)))
        self.replies.append((text, at))

    def begin(self, session, text, at):
        self.begun.append((session, text, at))


@pytest.fixture
def speaker(tmp_path):
    made = []

    def _make(shorten=lambda t: t, player=None, voice=None):
        rec = Recorder()
        sp = Speaker(shorten, voice or FakeVoice(), player or FakePlayer(), tmp_path, replies=rec)
        made.append(sp)
        return sp, rec

    yield _make
    for sp in made:
        sp.stop()
        sp.close()


def test_the_speaker_keeps_a_whole_reply_without_its_repo_name(speaker):
    sp, rec = speaker(shorten=lambda t: "First. Second.")
    sp.submit(Utterance("a long reply", session=S1, source="klepsydra"))
    wait_idle(sp)
    assert rec.saved == [(S1, 2)], "two sentences, the announcement left out"


def test_closing_the_speaker_finishes_the_clip_being_written(klepsydra, tmp_path, monkeypatch):
    from keryx import replies

    write = replies.write_wav
    monkeypatch.setattr(replies, "write_wav", lambda *a: (time.sleep(0.3), write(*a)))
    clips = ReplyClips(replies_dir(klepsydra / "fleet"))
    sp = Speaker(lambda t: t, FakeVoice(), FakePlayer(), tmp_path, replies=clips)
    sp.submit(Utterance("Done.", session=S1))
    wait_idle(sp)
    sp.close()
    assert files(klepsydra / "replies") == both(S1)


def test_a_notice_or_a_replay_is_not_kept(speaker):
    sp, rec = speaker()
    sp.submit(Utterance("Needs your approval.", kind="notice", session=S1))
    wait_idle(sp)
    sp.submit(Utterance("Done.", session=S1))
    wait_idle(sp)
    assert sp.again(S1)
    wait_idle(sp)
    assert rec.saved == [(S1, 1)]
    assert [(s, t) for s, t, _ in rec.begun] == [(S1, "Done.")]


def test_a_reply_cut_off_while_it_is_synthesized_keeps_what_was_synthesized(speaker):
    third, go = threading.Event(), threading.Event()

    class SlowThird(FakeVoice):
        def synth(self, text, voice=None):
            if text == "Three.":
                third.set()
                go.wait(5)
            return super().synth(text, voice)

    sp, rec = speaker(shorten=lambda t: "One. Two. Three. Four. Five.", voice=SlowThird())
    sp.submit(Utterance("reply", session=S1))
    assert third.wait(2)
    sp.stop()
    go.set()
    wait_idle(sp)
    assert rec.saved == [(S1, 3)]


def test_a_reply_with_nothing_to_say_clears_the_last_clip(speaker):
    sp, rec = speaker(shorten=lambda t: "")
    sp.submit(Utterance("reply", session=S1))
    wait_idle(sp)
    assert rec.saved == [(S1, 0)]


def test_a_reply_is_kept_while_the_ones_before_it_still_play(speaker):
    # AJ pressed play and heard an older reply: the newer one's clip waited for its turn (#173).
    player = FakePlayer(hold=True)
    sp, rec = speaker(shorten=lambda t: "One. Two. Three. Four. Five. Six. Seven.", player=player)
    began = time.time()
    sp.submit(Utterance("the first reply", session=S1, source="a"))
    sp.submit(Utterance("the second reply", session=S2, source="b"))
    assert player.started.wait(2)
    deadline = time.time() + 2
    while len(rec.saved) < 2:
        assert time.time() < deadline, "the second reply is not kept while the first one plays"
        time.sleep(0.01)
    assert len(player.played) == 1, "still at the first clip"
    assert rec.saved == [(S1, 7), (S2, 7)]
    assert [text for text, _ in rec.replies] == ["the first reply", "the second reply"]
    assert all(began <= at <= time.time() for _, at in rec.replies), "when keryx was given it"
    player.release.set()
    wait_idle(sp)
    assert [s for s in sp.spoken if s == "One."] == ["One.", "One."], "both heard, one by one"


def test_a_reply_that_is_cut_off_unspoken_is_no_longer_on_its_way(speaker):
    shortening, go = threading.Event(), threading.Event()

    def slow(text):
        shortening.set()
        go.wait(5)
        return text

    sp, rec = speaker(shorten=slow)
    sp.submit(Utterance("One.", session=S1))
    sp.submit(Utterance("Two.", session=S2))
    assert shortening.wait(2)
    assert [(s, t) for s, t, _ in rec.begun] == [(S1, "One."), (S2, "Two.")], "told at once"
    sp.stop()
    go.set()
    wait_idle(sp)
    assert sorted(rec.saved) == sorted([(S1, 0), (S2, 0)])
    assert {(t, at) for t, at in rec.replies} == {(t, at) for _, t, at in rec.begun}
