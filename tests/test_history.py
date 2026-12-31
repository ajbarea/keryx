"""Every spoken reply kept as Opus: what is written, what is deleted, and what never is."""

import io
import json
import os
import threading
import time
from pathlib import Path

import numpy as np
import pytest
import soundfile

from keryx import history
from keryx.history import ReplyHistory
from keryx.replies import mark_of, replies_dir

S1 = "11111111-2222-3333-4444-555555555555"
S2 = "66666666-7777-8888-9999-000000000000"
RATE = 24000


@pytest.fixture
def replies(tmp_path):
    (tmp_path / "klepsydra" / "fleet").mkdir(parents=True)
    return tmp_path / "klepsydra" / "replies"


def kept(replies, limit=10**9):
    """A ReplyHistory that writes before it returns."""
    return ReplyHistory(replies_dir(replies.parent / "fleet"), limit, background=False)


def tone(seconds):
    t = np.arange(round(RATE * seconds)) / RATE
    return (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32), RATE


def index(replies, session=S1):
    doc = json.loads((replies / session / "index.json").read_text())
    assert doc["v"] == 1
    return doc["replies"]


def tree(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


@pytest.fixture
def small(monkeypatch):
    """Every reply takes 100 bytes, and no time to encode."""
    monkeypatch.setattr(history, "opus", lambda samples, rate: b"o" * 100)


def test_a_reply_is_kept_as_opus_and_listed_without_its_words(replies):
    kept(replies).keep(S1, [tone(1.0), tone(0.5)], "Marmalade is ready.", 1000.1234, "af_bella")
    mark = mark_of("Marmalade is ready.")
    file = replies / S1 / f"{mark}.opus"
    assert index(replies) == [
        {
            "mark": mark,
            "at": 1000.123,
            "bytes": file.stat().st_size,
            "voice": "af_bella",
            "seconds": 1.75,
        }
    ]
    info = soundfile.info(io.BytesIO(file.read_bytes()))
    assert (info.format, info.subtype, info.channels) == ("OGG", "OPUS", 1)
    assert info.duration == pytest.approx(1.75, abs=0.03)
    assert tree(replies) == [S1, f"{S1}/{mark}.opus", f"{S1}/index.json"], "no temp file left"
    assert "armalade" not in (replies / S1 / "index.json").read_text()


def test_the_sound_kept_is_the_sound_said(replies):
    samples, rate = tone(2.0)
    kept(replies).keep(S1, [(samples, rate)], "Done.", 1.0)
    back, r = soundfile.read(replies / S1 / f"{mark_of('Done.')}.opus", dtype="float32")
    assert r == rate
    n = min(len(back), len(samples))
    assert np.corrcoef(back[2000:n], samples[2000:n])[0, 1] > 0.99


def test_a_long_reply_is_encoded_in_pieces(replies):
    sound = history.opus(np.zeros(RATE * 200, dtype=np.float32), RATE)
    assert soundfile.info(io.BytesIO(sound)).duration == pytest.approx(200, abs=0.1)


def test_two_replies_with_one_text_share_a_file_and_the_newer_counts(replies, small):
    h = kept(replies, 250)
    for at, text in ((1, "Done."), (2, "Two."), (3, "Done.")):
        h.keep(S1, [tone(0.1)], text, at)
    assert [(e["mark"], e["at"]) for e in index(replies)] == [
        (mark_of("Two."), 2),
        (mark_of("Done."), 3),
    ]
    h.keep(S1, [tone(0.1)], "Four.", 4)
    assert [e["at"] for e in index(replies)] == [3, 4], "said again, it is not the oldest"


def test_the_oldest_go_first_whichever_session_they_are_from(replies, small):
    h = kept(replies, 300)
    for at in range(1, 7):
        h.keep(S1 if at in (1, 2, 5) else S2, [tone(0.1)], f"Reply {at}.", at)
    assert [e["at"] for e in index(replies)] == [5]
    assert [e["at"] for e in index(replies, S2)] == [4, 6]
    assert len(list(replies.rglob("*.opus"))) == 3
    h.keep(S2, [tone(0.1)], "Reply 7.", 7)
    h.keep(S2, [tone(0.1)], "Reply 8.", 8)
    assert os.listdir(replies) == [S2], "a session with none left has no folder left"


def test_another_daemon_goes_on_from_what_is_there(replies, small):
    for at in (1, 2):
        kept(replies).keep(S1, [tone(0.1)], f"Reply {at}.", at, "am_puck")
    kept(replies, 200).keep(S2, [tone(0.1)], "Reply 3.", 3)
    assert [e["at"] for e in index(replies)] == [2]
    assert index(replies)[0]["voice"] == "am_puck"


def test_an_index_that_is_gone_or_broken_is_made_again(replies, small):
    kept(replies).keep(S1, [tone(0.1)], "One.", 1)
    file = replies / S1 / f"{mark_of('One.')}.opus"
    os.utime(file, (50, 50))
    for broken in (None, "", "[]", "{", '{"v":2,"replies":[]}', '{"v":1,"replies":7}', "[" * 10**5):
        path = replies / S1 / "index.json"
        path.unlink()
        if broken is not None:
            path.write_text(broken)
        kept(replies).keep(S1, [tone(0.1)], "Two.", 2)
        by_mark = {e["mark"]: e for e in index(replies)}
        assert by_mark[mark_of("One.")] == {"mark": mark_of("One."), "at": 50, "bytes": 100}


@pytest.mark.parametrize(
    "entry",
    [
        7,
        {"mark": "../../fleet/x", "at": 1, "bytes": 100},
        {"mark": "a" * 31, "at": 1, "bytes": 100},
        {"mark": "a" * 32, "at": 1, "bytes": 100},  # no such file
        {"mark": mark_of("One."), "at": float("nan"), "bytes": 100},
        {"mark": mark_of("One."), "at": True, "bytes": 100},
        {"mark": mark_of("One."), "at": 1, "bytes": "100"},
        {"mark": mark_of("One."), "at": 1, "bytes": 1e30},  # would be "over the limit" for all
        {"mark": mark_of("One."), "at": 1e300, "bytes": 100},
    ],
)
def test_an_index_that_lies_deletes_nothing_it_should_not(replies, small, entry):
    h = kept(replies, 300)
    for at in (1, 2):
        h.keep(S1, [tone(0.1)], ("One.", "Two.")[at - 1], at)
    path = replies / S1 / "index.json"
    path.write_text(json.dumps({"v": 1, "replies": [entry]}))
    kept(replies, 300).keep(S2, [tone(0.1)], "Three.", 3)
    assert len(list(replies.rglob("*.opus"))) == 3, "all three fit"
    now = time.time()
    kept(replies, 300).keep(S1, [tone(0.1)], "Four.", now + 5)
    assert len(list(replies.rglob("*.opus"))) == 3
    assert all(e["at"] <= now + 6 for e in index(replies))
    assert {e["mark"] for e in index(replies)} <= {p.stem for p in (replies / S1).glob("*.opus")}


# --- what is deleted: the kind of thing, where it is, and what state it is in ------------------

MARK = "a" * 32
OWN = f"{MARK}.opus"
OLD = 1000.0


def _file(path, inside=b"x" * 100):
    path.write_bytes(inside)


def _link(path):
    _file(path.parent.parent.parent / "precious")
    path.symlink_to(path.parent.parent.parent / "precious")


def _folder_link(path):
    (path.parent.parent.parent / "treasure").mkdir()
    _file(path.parent.parent.parent / "treasure" / "gold")
    path.symlink_to(path.parent.parent.parent / "treasure")


def _dangling(path):
    path.symlink_to(path.parent / "nowhere")


def _folder(path):
    path.mkdir()
    _file(path / "gold")


def _fifo(path):
    os.mkfifo(path)


def _hard_link(path):
    _file(path.parent.parent.parent / "precious")
    os.link(path.parent.parent.parent / "precious", path)


KINDS = {
    "file": _file,
    "link": _link,
    "link to a folder": _folder_link,
    "dangling link": _dangling,
    "folder": _folder,
    "fifo": _fifo,
    "hard link": _hard_link,  # one more name for the file: the name goes, the file stays
}
NAMES = {
    OWN: True,
    f"tmp-1-{OWN}": True,  # another run's litter
    "tmp-1-index.json": True,
    f"{MARK.upper()}.opus": False,
    f"{MARK[1:]}.opus": False,
    f"{MARK}a.opus": False,
    f"{OWN}.bak": False,
    f"{OWN}\n": False,
    f"{MARK}.wav": False,
    f"tmp-{OWN}": False,
    f"tmp-1-{OWN}.bak": False,
    f"tmp-1-{OWN}\n": False,
    "notes.txt": False,
    ".hidden": False,
}


@pytest.mark.parametrize("listed", [False, True], ids=["unlisted", "listed"])
@pytest.mark.parametrize("name", NAMES, ids=repr)
@pytest.mark.parametrize("kind", KINDS)
def test_only_keryxs_own_regular_files_are_deleted(replies, small, kind, name, listed):
    """In a real session folder, over the limit: each name, as each kind of thing."""
    folder = replies / S1
    folder.mkdir(parents=True)
    path = folder / name
    KINDS[kind](path)
    os.utime(path, (OLD, OLD), follow_symlinks=False)
    if listed:
        entry = {"mark": MARK, "at": OLD, "bytes": 100}
        (folder / "index.json").write_text(json.dumps({"v": 1, "replies": [entry]}))
    before = set(tree(replies.parent))
    kept(replies, 100).keep(S2, [tone(0.1)], "New.", 2000.0)
    own = NAMES[name] and kind in ("file", "hard link")
    gone = before - set(tree(replies.parent))
    want = {f"replies/{S1}/{name}"} if own else set()
    if listed:
        want.add(f"replies/{S1}/index.json")
    if own:
        want.add(f"replies/{S1}")  # and its folder, with nothing left in it
    # Litter is no reply: its folder's index is not looked at again for it, nor its folder.
    if own and name != OWN and not listed:
        want.discard(f"replies/{S1}")
    # An index that names a reply whose file is not there is left as it is until its next reply.
    if listed and not os.path.lexists(folder / OWN) and name != OWN:
        want = {f"replies/{S1}/{name}"} if own else set()
    assert gone == want
    assert os.path.lexists(replies / S2 / f"{mark_of('New.')}.opus")


def _real(folder):
    folder.mkdir(parents=True)
    return folder


def _linked(folder):
    """A session's folder that is a link to a folder elsewhere."""
    out = folder.parent.parent / "elsewhere"
    out.mkdir()
    folder.parent.mkdir(exist_ok=True)
    folder.symlink_to(out)
    return out


def _linked_above(folder):
    """`replies/` itself is a link."""
    out = folder.parent.parent / "elsewhere"
    (out / folder.name).mkdir(parents=True)
    folder.parent.symlink_to(out)
    return out / folder.name


PLACES = {
    "a session's folder": (S1, _real, True),
    "a link to a folder": (S1, _linked, False),
    "replies is a link": (S1, _linked_above, False),
    "a folder of another name": ("backup", _real, False),
    "an upper-case session": (S1.replace("1", "A"), _real, False),
    "a name with more after it": (f"{S1}.old", _real, False),
    "a folder deeper": (f"{S2}/{S1}", _real, False),
}


@pytest.mark.parametrize("limit", [0, 50, 100, 10**6])
@pytest.mark.parametrize("place", PLACES)
def test_only_in_a_real_folder_of_a_session_and_only_over_the_limit(replies, small, place, limit):
    name, make, own = PLACES[place]
    folder = make(replies / name)
    _file(folder / OWN)
    os.utime(folder / OWN, (OLD, OLD))
    _file(replies.parent / "replies" / OWN)  # beside the folders, not in one
    kept(replies, limit).keep("99999999-2222-3333-4444-555555555555", [tone(0.1)], "New.", 2000.0)
    over = 0 < limit < 200
    assert (folder / OWN).exists() == (not (own and over))
    assert (replies / OWN).exists()


def test_a_folder_swapped_for_a_link_while_it_runs_is_not_followed(replies, small):
    h = kept(replies, 200)
    h.keep(S1, [tone(0.1)], "One.", 1)
    out = replies.parent / "elsewhere"
    (replies / S1).rename(out)
    (replies / S1).symlink_to(out)
    for at in (2, 3, 4):
        h.keep(S2, [tone(0.1)], f"Reply {at}.", at)
    assert sorted(os.listdir(out)) == sorted([f"{mark_of('One.')}.opus", "index.json"])
    assert [e["at"] for e in index(replies, S2)] == [3, 4]
    h.keep(S1, [tone(0.1)], "Into the link.", 5)
    assert len(os.listdir(out)) == 2, "nor written into"


def test_a_file_that_was_swapped_while_it_runs_is_left(replies, small):
    h = kept(replies, 200)
    h.keep(S1, [tone(0.1)], "One.", 1)
    file = replies / S1 / f"{mark_of('One.')}.opus"
    file.unlink()
    file.mkdir()
    for at in (2, 3, 4):
        h.keep(S2, [tone(0.1)], f"Reply {at}.", at)
    assert file.is_dir()


def test_one_that_cannot_be_deleted_now_goes_later(replies, small, monkeypatch):
    h = kept(replies, 200)
    h.keep(S1, [tone(0.1)], "One.", 1)
    file, unlink = replies / S1 / f"{mark_of('One.')}.opus", os.unlink

    def held(path, *, dir_fd=None):
        if path == file.name:
            raise PermissionError(13, "open in another program")
        unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", held)
    h.keep(S2, [tone(0.1)], "Two.", 2)
    h.keep(S2, [tone(0.1)], "Three.", 3)
    assert file.exists() and not (replies / S1 / "index.json").exists(), "not offered any more"
    monkeypatch.setattr(os, "unlink", unlink)
    h.keep(S2, [tone(0.1)], "Four.", 4)
    assert not file.exists()
    assert os.listdir(replies) == [S2]


def test_one_kept_again_while_its_old_file_waits_to_be_deleted_stays(replies, small, monkeypatch):
    h = kept(replies, 200)
    h.keep(S1, [tone(0.1)], "One.", 1)
    file, unlink = replies / S1 / f"{mark_of('One.')}.opus", os.unlink

    def held(path, *, dir_fd=None):
        if path == file.name:
            raise PermissionError(13, "open in another program")
        unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", held)
    h.keep(S2, [tone(0.1)], "Two.", 2)
    h.keep(S2, [tone(0.1)], "Three.", 3)
    assert file.exists() and len(index(replies, S2)) == 2
    monkeypatch.setattr(os, "unlink", unlink)
    h.keep(S1, [tone(0.1)], "One.", 4)
    assert (replies / S1 / f"{mark_of('One.')}.opus").exists()
    assert [e["at"] for e in index(replies)] == [4]


def test_a_fresh_temp_file_may_be_another_daemons_and_stays(replies, small):
    (replies / S1).mkdir(parents=True)
    fresh = replies / S1 / f"tmp-1-{OWN}"
    _file(fresh)
    kept(replies).keep(S2, [tone(0.1)], "New.", 1)
    assert fresh.exists()


def test_a_reply_leaves_the_index_before_its_file_goes(replies, small, monkeypatch):
    h = kept(replies, 200)
    seen, unlink = [], os.unlink

    def watched(path, *, dir_fd=None):
        if path.endswith(".opus"):
            seen.append(path[:-5] in {e["mark"] for e in index(replies)})
        unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", watched)
    for at in range(1, 5):
        h.keep(S1, [tone(0.1)], f"Reply {at}.", at)
    assert [s for s in seen if s] == [] and len(list((replies / S1).glob("*.opus"))) == 2


def test_nothing_is_kept_without_klepsydra_a_session_a_sound_or_a_limit(replies, small):
    kept(replies, 0).keep(S1, [tone(0.1)], "One.", 1)
    kept(replies).keep(S1, [], "One.", 1)
    kept(replies).keep("../fleet", [tone(0.1)], "One.", 1)
    kept(replies).keep("", [tone(0.1)], "One.", 1)
    ReplyHistory(None, 10**9, background=False).keep(S1, [tone(0.1)], "One.", 1)
    assert not replies.exists()
    (replies.parent / "fleet").rename(replies.parent / "gone")
    kept(replies).keep(S1, [tone(0.1)], "One.", 1)
    (replies.parent / "fleet").symlink_to(replies.parent / "gone")
    kept(replies).keep(S1, [tone(0.1)], "One.", 1)
    assert not replies.exists()


def test_a_failure_is_swallowed_and_the_next_reply_is_kept(replies, monkeypatch):
    h = kept(replies)
    monkeypatch.setattr(history, "opus", lambda *a: 1 / 0)
    h.keep(S1, [tone(0.1)], "One.", 1)
    monkeypatch.setattr(history, "opus", lambda *a: b"o" * 100)
    replace = os.replace
    monkeypatch.setattr(os, "replace", lambda *a, **k: 1 / 0)
    h.keep(S1, [tone(0.1)], "Two.", 2)
    assert os.listdir(replies / S1) == [], "no temp file left"
    monkeypatch.setattr(os, "replace", replace)
    h.keep(S1, [tone(0.1)], "Three.", 3)
    assert [e["at"] for e in index(replies)] == [3]


def test_speech_waits_for_none_of_it(replies, monkeypatch):
    go = threading.Event()
    monkeypatch.setattr(history, "opus", lambda *a: (go.wait(5), b"o" * 100)[1])
    h = ReplyHistory(replies, 10**9)
    began = time.monotonic()
    for at in range(3):
        h.keep(S1, [tone(0.1)], f"Reply {at}.", at)
    assert time.monotonic() - began < 1
    go.set()
    h.close(time.monotonic() + 5)
    assert [e["at"] for e in index(replies)] == [0, 1, 2]
    h.keep(S1, [tone(0.1)], "Late.", 9)
    assert len(index(replies)) == 3, "closed"


def test_the_speaker_keeps_each_reply_with_its_voice_and_nothing_else(replies, small, tmp_path):
    from test_speaker import FakePlayer, FakeVoice, wait_idle

    from keryx.speaker import Speaker, Utterance
    from keryx.voices import VoiceSpec

    h = kept(replies)
    sp = Speaker(lambda t: t, FakeVoice(), FakePlayer(), tmp_path, history=h)
    blend = VoiceSpec(("af_heart", "af_bella"), (0.7, 0.3))
    for at, (text, kind, voice) in enumerate(
        [
            ("One. Two.", "reply", VoiceSpec(("am_puck",))),
            ("May I run it?", "notice", None),
            ("Two.", "reply", blend),
            ("Three.", "reply", None),
        ]
    ):
        sp.submit(Utterance(text, session=S1, kind=kind, voice=voice, source="demo", at=at))
        wait_idle(sp)
    sp.again("")
    sp.close()
    assert [(e["mark"], e["at"], e.get("voice")) for e in index(replies)] == [
        (mark_of("One. Two."), 0, "am_puck"),
        (mark_of("Two."), 2, "af_heart(0.7)+af_bella(0.3)"),
        (mark_of("Three."), 3, None),
    ]


def test_the_daemon_keeps_them_up_to_the_setting_and_not_without_clips(monkeypatch, tmp_path):
    from keryx import daemon
    from keryx.config import Config

    made = []
    monkeypatch.setattr(daemon, "KokoroVoice", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "Speaker", lambda *a, **k: made.append(k["history"]))
    for cfg, limit in (
        (Config(), 500_000_000),
        (Config(reply_history_mb=3), 3_000_000),
        (Config(reply_history_mb=0), 0),
        (Config(reply_history_mb=-5), -5_000_000),
        (Config(reply_clips=False), 0),
    ):
        cfg.distinct_voices, cfg.audio_dir = False, str(tmp_path)
        daemon.build_speaker(cfg)
        assert made[-1]._limit == limit
        assert made[-1]._on == (limit > 0 and made[-1]._folder is not None)
