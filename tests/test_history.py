"""Every spoken reply kept as Opus: what is written, what is deleted, and what never is."""

import contextlib
import io
import json
import os
import shutil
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
S3 = "77777777-7777-8888-9999-000000000000"
RATE = 24000


@pytest.fixture
def replies(tmp_path):
    (tmp_path / "klepsydra" / "fleet").mkdir(parents=True)
    return tmp_path / "klepsydra" / "replies"


def kept(replies, limit=10**9):
    """The history of a daemon that starts now, the one before it gone. It writes at once."""
    for old in RUNNING:
        if old._claim is not None:
            old._claim.close()
    RUNNING[:] = [ReplyHistory(replies_dir(replies.parent / "fleet"), limit, background=False)]
    return RUNNING[0]


RUNNING: list[ReplyHistory] = []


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
    want = {f"replies/{S1}/index.json"} if listed else set()  # it has no reply to name any more
    if own:
        want |= {f"replies/{S1}/{name}", f"replies/{S1}"}  # and the folder with nothing left in it
    assert before - set(tree(replies.parent)) == want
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
    over = limit == 100  # at 50 the new one alone is too much, and is not kept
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


@pytest.mark.parametrize("kind", ["folder", "link", "dangling link", "fifo"])
def test_a_file_that_was_swapped_just_before_its_delete_is_left(replies, small, monkeypatch, kind):
    h = kept(replies, 200)
    h.keep(S1, [tone(0.1)], "One.", 1)
    file = replies / S1 / f"{mark_of('One.')}.opus"
    write = h._write

    def swapped(folder, name, one, doomed):
        if doomed and not file.is_symlink() and file.is_file():
            file.unlink()
            KINDS[kind](file)
        write(folder, name, one, doomed)

    monkeypatch.setattr(h, "_write", swapped)
    for at in (2, 3, 4):
        h.keep(S2, [tone(0.1)], f"Reply {at}.", at)
    assert os.path.lexists(file) and (file.is_symlink() or not file.is_file())


def test_names_like_a_replys_are_not_listed_as_one(replies, small):
    folder = replies / S1
    folder.mkdir(parents=True)
    for name, own in NAMES.items():
        if not own:
            _file(folder / name)
    h = kept(replies, 200)
    h.keep(S1, [tone(0.1)], "One.", 1)
    h.keep(S1, [tone(0.1)], "Two.", 2)
    assert [e["at"] for e in index(replies)] == [1, 2], "nor counted"


def refused(name, call):
    """`call`, of os, refusing `name` as Windows does while another program has the file open."""

    def held(*a, **k):
        if name in a:
            raise PermissionError(13, "open in another program")
        return call(*a, **k)

    return held


def test_one_that_waits_to_be_deleted_is_not_offered_again(replies, small, monkeypatch):
    h = kept(replies, 200)
    h.keep(S1, [tone(0.1)], "One.", 1)
    file, unlink = replies / S1 / f"{mark_of('One.')}.opus", os.unlink
    h.keep(S1, [tone(0.1)], "Two.", 2)
    monkeypatch.setattr(os, "unlink", refused(file.name, unlink))
    h.keep(S2, [tone(0.1)], "Three.", 3)
    (replies / S1 / "notes.txt").write_text("somebody else changed the folder")
    h.keep(S1, [tone(0.1)], "Four.", 4)
    assert file.exists() and [e["at"] for e in index(replies)] == [4]
    assert [e["at"] for e in index(replies, S2)] == [3]
    monkeypatch.setattr(os, "unlink", unlink)
    shutil.rmtree(replies / S1)
    h.keep(S2, [tone(0.1)], "Five.", 5)
    assert not h._stuck, "nor waited for once it is gone"


def test_one_that_waits_to_be_deleted_goes_though_there_is_room_again(replies, small, monkeypatch):
    h = kept(replies, 300)
    unlink = os.unlink
    monkeypatch.setattr(os, "unlink", refused(f"{mark_of('Reply 1.')}.opus", unlink))
    for at in (1, 2, 3, 4):
        h.keep(S1 if at < 3 else S2, [tone(0.1)], f"Reply {at}.", at)
    monkeypatch.setattr(os, "unlink", unlink)
    for file in (replies / S2).glob("*.opus"):
        file.unlink()
    (replies / S1 / "notes.txt").write_text("somebody else changed the folder")
    h.keep(S1, [tone(0.1)], "Reply 5.", 5)
    assert [e["at"] for e in index(replies)] == [2, 5]
    assert len(list(replies.rglob("*.opus"))) == 2


@pytest.mark.parametrize("last", [False, True], ids=["others are left", "the session's last"])
def test_an_index_held_open_as_a_reply_goes_is_put_right_later(replies, small, monkeypatch, last):
    h = kept(replies, 200)
    if not last:
        h.keep(S1, [tone(0.1)], "One.", 1)
    h.keep(S1, [tone(0.1)], "Two.", 2)
    if last:
        h.keep(S2, [tone(0.1)], "Three.", 3)
    replace, unlink = os.replace, os.unlink
    listed = index(replies)

    def held(call):
        def no(*a, dir_fd=None, src_dir_fd=None, dst_dir_fd=None):
            fd = dir_fd or dst_dir_fd
            if "index.json" in a and os.readlink(f"/proc/self/fd/{fd}").endswith(S1):
                raise PermissionError(13, "open in another program")
            named = {"dir_fd": dir_fd, "src_dir_fd": src_dir_fd, "dst_dir_fd": dst_dir_fd}
            return call(*a, **{k: v for k, v in named.items() if v is not None})

        return no

    monkeypatch.setattr(os, "replace", held(replace))
    monkeypatch.setattr(os, "unlink", held(unlink))
    h.keep(S2, [tone(0.1)], "Four.", 4)
    assert index(replies) == listed, "held"
    assert len(list((replies / S1).glob("*.opus"))) == (not last), "the limit holds all the same"
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(os, "unlink", unlink)
    h.keep(S2, [tone(0.1)], "Four.", 5)
    if last:
        assert not (replies / S1).exists()
    else:
        assert [e["at"] for e in index(replies)] == [2]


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
        if path.endswith(".opus") and not path.startswith("tmp-"):
            listed = [
                e["mark"]
                for f in replies.glob("*/index.json")
                for e in index(replies, f.parent.name)
            ]
            seen.append(path[:-5] in listed)
        unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", watched)
    for at in range(1, 7):  # the last two take the last ones of S1
        h.keep(S1 if at < 5 else S2, [tone(0.1)], f"Reply {at}.", at)
    assert seen == [False] * 4 and os.listdir(replies) == [S2]


class Killed(BaseException):
    pass


@pytest.mark.parametrize("held", [False, True], ids=["", "the index held open once"])
def test_a_daemon_killed_at_any_step_leaves_what_the_next_one_puts_right(
    replies, small, monkeypatch, held
):
    """Killed before each system call of a run in turn; the next daemon then keeps two more."""
    said = [(S1, "Done.", 1), (S2, "Two.", 2), (S1, "Done.", 3), (S2, "Four.", 4), (S1, "Five.", 5)]
    after = [(S2, "Six.", 6), (S1, "Seven.", 7)]
    names = ("open", "replace", "unlink", "mkdir", "rmdir", "utime", "listdir", "stat")
    real = {name: getattr(os, name) for name in names}
    calls, at_most = 0, None

    def step(name):
        def call(*a, **k):
            nonlocal calls
            calls += 1
            if at_most is not None and calls > at_most:
                raise Killed  # and every call after it: a dead process tidies nothing up
            return real[name](*a, **k)

        return call

    def run(replies, limit=300):
        nonlocal calls
        calls = 0
        h = kept(replies, limit)
        refused = not held

        def replace(src, dst, **k):
            nonlocal refused
            if dst == "index.json" and not refused:
                refused = True
                raise PermissionError(13, "open in another program")
            return step("replace")(src, dst, **k)

        with monkeypatch.context() as m:
            for name in names:
                m.setattr(os, name, step(name))
            m.setattr(os, "replace", replace)
            for session, text, at in said:
                h.keep(session, [tone(0.1)], text, at)

    run(replies)
    steps = calls
    assert steps > 60
    for at_most in range(steps):
        root = replies.parent.parent / f"killed-{at_most}" / "klepsydra"
        (root / "fleet").mkdir(parents=True)
        with pytest.raises(Killed):
            run(root / "replies")
        there = {
            (p.parent.name, p.stem): p.stat().st_mtime
            for p in (root / "replies").glob("*/*.opus")
            if not p.name.startswith("tmp-")
        }
        h = kept(root / "replies", 300)
        for session, text, at in after:
            h.keep(session, [tone(0.1)], text, at)
        there |= {(session, mark_of(text)): at for session, text, at in after}
        want = sorted(there, key=lambda key: there[key])[-3:]
        files = [p for p in (root / "replies").glob("*/*.opus") if not p.name.startswith("tmp-")]
        assert {(p.parent.name, p.stem) for p in files} == set(want), at_most
        listed = [
            (f.parent.name, e["mark"], e["at"])
            for f in (root / "replies").glob("*/index.json")
            for e in index(root / "replies", f.parent.name)
        ]
        assert sorted(listed) == sorted((*key, there[key]) for key in want), at_most


def test_an_index_that_is_wrong_about_sizes_and_times_deletes_nothing(replies, small):
    """Under the limit by what is there, over it by what the index says, and the other way round."""
    for size, at, left in ((10**400, 1, 3), (10**15, 1, 3), (0, 1, 3), (100, 10**400, 3)):
        h = kept(replies)
        for n in (1, 2):
            h.keep(S1, [tone(0.1)], f"Reply {n}.", n)
        path = replies / S1 / "index.json"
        doc = json.loads(path.read_text())
        doc["replies"][0] |= {"bytes": size, "at": at, "seconds": 10**400}
        path.write_text(json.dumps(doc))
        kept(replies, 300).keep(S2, [tone(0.1)], "Three.", 3)
        assert len(list(replies.rglob("*.opus"))) == left
        assert [(e["at"], e["bytes"]) for e in index(replies)] == [(1, 100), (2, 100)]


@pytest.mark.parametrize("cut", [False, True], ids=["", "times in whole seconds"])
def test_what_the_index_says_of_a_file_outlives_the_daemon(replies, small, cut):
    """WSL gives a file on a Windows drive a time in whole seconds."""
    kept(replies).keep(S1, [tone(0.1)], "One.", 1000.123, "am_puck")
    if cut:
        os.utime(replies / S1 / f"{mark_of('One.')}.opus", (1000, 1000))
    before = index(replies)
    kept(replies).keep(S1, [tone(0.1)], "Two.", 1000.5)
    assert index(replies)[:1] == before and before[0]["voice"] == "am_puck"
    os.utime(replies / S1 / f"{mark_of('One.')}.opus", (2000, 2000))
    kept(replies).keep(S1, [tone(0.1)], "Three.", 3000)
    one = next(e for e in index(replies) if e["mark"] == mark_of("One."))
    assert one == {"mark": mark_of("One."), "at": 2000, "bytes": 100}, "another file by now"


@pytest.mark.parametrize(
    ("change", "left"),
    [
        ({}, {"voice": "am_puck", "seconds": 0.1}),
        ({"bytes": 99}, {}),
        ({"at": 2.5}, {}),
        ({"at": 0.5}, {}),
        ({"voice": 7}, {"seconds": 0.1}),
        ({"seconds": float("inf")}, {"voice": "am_puck"}),
        ({"seconds": float("nan")}, {"voice": "am_puck"}),
        ({"seconds": True}, {"voice": "am_puck"}),
    ],
)
def test_an_index_is_believed_only_where_it_makes_sense(replies, small, change, left):
    kept(replies).keep(S1, [tone(0.1)], "One.", 1, "am_puck")
    path = replies / S1 / "index.json"
    doc = json.loads(path.read_text())
    doc["replies"][0] |= change
    path.write_text(json.dumps(doc))
    kept(replies).keep(S1, [tone(0.1)], "Two.", 2)
    assert index(replies)[0] == {"mark": mark_of("One."), "at": 1, "bytes": 100, **left}


def test_the_index_is_in_the_order_the_replies_were_given(replies, small):
    h = kept(replies, 200)
    for at in (5, 3):
        h.keep(S1, [tone(0.1)], f"Reply {at}.", at)
    assert [e["at"] for e in index(replies)] == [3, 5]


def test_files_larger_than_the_index_says_are_counted_as_they_are(replies, small):
    kept(replies).keep(S1, [tone(0.1)], "One.", 1)
    file = replies / S1 / f"{mark_of('One.')}.opus"
    file.write_bytes(b"o" * 250)
    os.utime(file, (1, 1))
    kept(replies, 300).keep(S2, [tone(0.1)], "Two.", 2)
    assert os.listdir(replies) == [S2]


@pytest.mark.parametrize("whole", [True, False], ids=["a folder", "its files"])
def test_what_the_user_deletes_counts_for_nothing_from_then_on(replies, small, whole):
    h = kept(replies, 600)
    for at in range(1, 7):
        h.keep(S1 if at < 4 else S2, [tone(0.1)], f"Reply {at}.", at)
    if whole:
        shutil.rmtree(replies / S2)
    else:
        for file in (replies / S2).glob("*.opus"):
            file.unlink()
    for at in range(7, 10):
        h.keep(S3, [tone(0.1)], f"Reply {at}.", at)
    assert [e["at"] for e in index(replies)] == [1, 2, 3], "nothing older had to go"
    h.keep(S2, [tone(0.1)], "Reply 10.", 10)
    assert [e["at"] for e in index(replies, S2)] == [10]
    assert [e["at"] for e in index(replies)] == [2, 3]


def test_an_index_another_program_holds_open_is_written_at_the_next_reply(
    replies, small, monkeypatch
):
    replace = os.replace

    def held(src, dst, **k):
        if dst == "index.json":
            raise PermissionError(13, "open in another program")
        return replace(src, dst, **k)

    h = kept(replies)
    monkeypatch.setattr(os, "replace", held)
    h.keep(S1, [tone(0.1)], "One.", 1)
    assert not (replies / S1 / "index.json").exists()
    monkeypatch.setattr(os, "replace", replace)
    h.keep(S2, [tone(0.1)], "Two.", 2)
    assert [e["at"] for e in index(replies)] == [1]


@pytest.mark.parametrize("last_first", [False, True])
@pytest.mark.parametrize("restart", [None, 0, 1, 2])
def test_replies_from_a_clock_that_ran_ahead_go_before_new_ones(
    replies, small, monkeypatch, restart, last_first
):
    listdir = os.listdir  # in any order: the file system's choice
    monkeypatch.setattr(os, "listdir", lambda *a: sorted(listdir(*a), reverse=last_first))
    now = round(time.time())
    ahead = now + 30 * 86400
    h = kept(replies, 400)
    h.keep(S3, [tone(0.1)], "Before.", now - 60)
    for n in range(3):
        h.keep(S1, [tone(0.1)], f"Ahead {n}.", ahead + n)
    for n in range(4):
        if n == restart:
            h = kept(replies, 400)
        h.keep(S2, [tone(0.1)], f"Now {n}.", now + n)
        assert len(index(replies, S2)) == n + 1, "none said since has gone"
        if n == 0:
            assert [e["at"] for e in index(replies)] == [now - 1] * 3, "readers are told"
        assert not (replies / S3).exists() and (replies / S1).exists() == (n < 3)


def test_only_one_daemon_at_a_time_keeps_replies_in_a_folder(replies, small):
    first = kept(replies, 300)
    first.keep(S1, [tone(0.1)], "One.", 1)
    second = ReplyHistory(replies, 100, background=False)
    second.keep(S2, [tone(0.1)], "Two.", 2)
    assert tree(replies) == [S1, f"{S1}/{mark_of('One.')}.opus", f"{S1}/index.json"]
    first.close(time.monotonic() + 1)
    second.keep(S2, [tone(0.1)], "Three.", 3)
    assert os.listdir(replies) == [S2], "the first has gone, and the second goes on"
    second.close(time.monotonic() + 1)


def test_a_folder_that_cannot_be_read_just_now_is_read_later(replies, small, monkeypatch):
    kept(replies).keep(S1, [tone(0.1)], "One.", 1, "am_puck")
    real, full = os.open, True

    def opened(path, flags, *a, **k):
        if full and path == S1:
            raise OSError(24, "Too many open files")
        return real(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", opened)
    h = kept(replies, 200)
    h.keep(S1, [tone(0.1)], "Two.", 2)
    assert len(os.listdir(replies / S1)) == 2, "not written blind"
    h.keep(S2, [tone(0.1)], "Three.", 3)
    h.keep(S2, [tone(0.1)], "Four.", 4)
    h.keep(S3, [tone(0.1)], "Five.", 5)
    assert [(e["at"], e["voice"]) for e in index(replies)] == [(1, "am_puck")]
    full = False
    h.keep(S3, [tone(0.1)], "Six.", 6)
    assert sorted(os.listdir(replies)) == [S3], "it counts again, and is the oldest"


def test_a_reply_the_user_deletes_is_noticed_though_its_index_was_held_open(
    replies, small, monkeypatch
):
    replace = os.replace
    h = kept(replies, 600)
    for at in (1, 2, 3):
        h.keep(S1, [tone(0.1)], f"Reply {at}.", at, "am_puck")
    monkeypatch.setattr(os, "replace", refused("index.json", replace))
    h.keep(S1, [tone(0.1)], "Reply 4.", 4, "am_puck")
    monkeypatch.setattr(os, "replace", replace)
    for at in (2, 3):
        (replies / S1 / f"{mark_of(f'Reply {at}.')}.opus").unlink()
    h.keep(S2, [tone(0.1)], "Reply 5.", 5)
    told = [(e["at"], e["voice"], e["seconds"]) for e in index(replies)]
    assert told == [(1, "am_puck", 0.1), (4, "am_puck", 0.1)], "no voice or length is lost"
    for at in (6, 7, 8):
        h.keep(S2, [tone(0.1)], f"Reply {at}.", at)
    assert [e["at"] for e in index(replies)] == [1, 4], "six fit, and there are six"


def test_a_reply_the_user_deletes_as_the_index_is_written_is_noticed(replies, small, monkeypatch):
    replace = os.replace
    h = kept(replies, 400)
    h.keep(S1, [tone(0.1)], "One.", 1)
    h.keep(S1, [tone(0.1)], "Two.", 2)

    def then_deleted(src, dst, **k):
        replace(src, dst, **k)
        if dst == "index.json":
            (replies / S1 / f"{mark_of('Two.')}.opus").unlink(missing_ok=True)

    monkeypatch.setattr(os, "replace", then_deleted)
    h.keep(S1, [tone(0.1)], "Three.", 3)
    monkeypatch.setattr(os, "replace", replace)
    h.keep(S2, [tone(0.1)], "Four.", 4)
    assert [e["at"] for e in index(replies)] == [1, 3]
    h.keep(S2, [tone(0.1)], "Five.", 5)
    assert [e["at"] for e in index(replies)] == [1, 3], "four fit, and there are four"


def test_a_reply_the_user_deletes_as_another_is_saved_costs_no_older_one(
    replies, small, monkeypatch
):
    h = kept(replies, 400)
    h.keep(S2, [tone(0.1)], "Oldest.", 1)
    for at in (2, 3, 4):
        h.keep(S1, [tone(0.1)], f"Reply {at}.", at)
    put = history._put

    def as_it_is_saved(folder, name, data, at=None):
        put(folder, name, data, at)
        (replies / S1 / f"{mark_of('Reply 3.')}.opus").unlink(missing_ok=True)

    monkeypatch.setattr(history, "_put", as_it_is_saved)
    h.keep(S1, [tone(0.1)], "Reply 5.", 5)
    monkeypatch.setattr(history, "_put", put)
    assert [e["at"] for e in index(replies, S2)] == [1], "four fit, and there are four"
    assert [e["at"] for e in index(replies)] == [2, 4, 5]


def test_a_reply_saved_where_the_folder_cannot_be_listed_counts_from_the_next_one_on(
    replies, small, monkeypatch
):
    h = kept(replies, 200)
    h.keep(S1, [tone(0.1)], "One.", 1)
    listdir = os.listdir

    def fails(*a):
        raise OSError(5, "I/O error")

    monkeypatch.setattr(os, "listdir", fails)
    h.keep(S1, [tone(0.1)], "Two.", 2)
    monkeypatch.setattr(os, "listdir", listdir)
    h.keep(S2, [tone(0.1)], "Three.", 3)
    assert [e["at"] for e in index(replies)] == [2]
    assert [e["at"] for e in index(replies, S2)] == [3]


def test_what_took_a_replys_name_gets_no_new_time(replies, small, monkeypatch):
    now = round(time.time())
    h = kept(replies, 200)
    h.keep(S1, [tone(0.1)], "Ahead.", now + 9000)
    h.keep(S3, [tone(0.1)], "Before.", now - 60)
    theirs = replies / S1 / f"{mark_of('Ahead.')}.opus"
    not_ahead = h._not_ahead

    def swapped(folders, name, one, at):
        if name == S1:
            theirs.unlink()
            theirs.mkdir()
            os.utime(theirs, (77, 77))
        not_ahead(folders, name, one, at)

    monkeypatch.setattr(h, "_not_ahead", swapped)
    h.keep(S2, [tone(0.1)], "Now.", now)
    assert theirs.is_dir() and theirs.stat().st_mtime == 77


def test_one_that_waits_to_be_deleted_goes_though_its_folder_was_unreadable_meanwhile(
    replies, small, monkeypatch
):
    h = kept(replies, 200)
    h.keep(S1, [tone(0.1)], "One.", 1)
    one, unlink, open_ = replies / S1 / f"{mark_of('One.')}.opus", os.unlink, os.open
    monkeypatch.setattr(os, "unlink", refused(one.name, unlink))
    for at in (2, 3):
        h.keep(S2, [tone(0.1)], f"Reply {at}.", at)
    monkeypatch.setattr(os, "unlink", unlink)

    def full(path, *a, **k):
        if path == S1:
            raise OSError(24, "Too many open files")
        return open_(path, *a, **k)

    monkeypatch.setattr(os, "open", full)
    (replies / S1 / "notes.txt").write_bytes(b"x")
    h.keep(S2, [tone(0.1)], "Reply 3.", 4)
    monkeypatch.setattr(os, "open", open_)
    assert one.exists() and (S1, mark_of("One.")) in h._stuck
    h._limit = 10**9
    h.keep(S2, [tone(0.1)], "Reply 3.", 5)
    assert not one.exists(), "it was given up for good, though there is room again"


def test_a_first_look_that_fails_is_taken_again(replies, small, monkeypatch):
    h = kept(replies, 400)
    for at in range(1, 5):
        h.keep(S1, [tone(0.1)], f"Reply {at}.", at)
    h = kept(replies, 400)
    listdir = os.listdir

    def full(*a):
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(os, "listdir", full)
    h.keep(S2, [tone(0.1)], "Reply 5.", 5)
    monkeypatch.setattr(os, "listdir", listdir)
    for at in (6, 7):
        h.keep(S2, [tone(0.1)], f"Reply {at}.", at)
    assert [e["at"] for e in index(replies)] == [3, 4]
    assert [e["at"] for e in index(replies, S2)] == [6, 7]


def test_a_session_that_could_not_be_read_counts_at_the_next_reply(replies, small, monkeypatch):
    kept(replies).keep(S1, [tone(0.1)], "One.", 1)
    kept(replies).keep(S1, [tone(0.1)], "Two.", 2)
    real, h = os.open, kept(replies, 300)

    def full(path, *a, **k):
        if path == S1:
            raise OSError(24, "Too many open files")
        return real(path, *a, **k)

    monkeypatch.setattr(os, "open", full)
    h.keep(S2, [tone(0.1)], "Three.", 3)
    monkeypatch.setattr(os, "open", real)
    h.keep(S2, [tone(0.1)], "Four.", 4)
    assert [e["at"] for e in index(replies)] == [2], "the two of S2 alone are under the limit"
    assert [e["at"] for e in index(replies, S2)] == [3, 4]


def test_a_reply_is_not_kept_where_the_others_cannot_be_read(replies, small, monkeypatch):
    kept(replies).keep(S1, [tone(0.1)], "One.", 1)
    real, h = os.stat, kept(replies)

    def refuses(path, *a, **k):
        if str(path).endswith(".opus"):
            raise PermissionError(13, "not just now")
        return real(path, *a, **k)

    before = index(replies)
    monkeypatch.setattr(os, "stat", refuses)
    h.keep(S1, [tone(0.1)], "Two.", 2)
    monkeypatch.setattr(os, "stat", real)
    assert index(replies) == before and len(os.listdir(replies / S1)) == 2, "not written blind"


def test_nothing_goes_while_its_index_cannot_be_made(replies, small, monkeypatch):
    h = kept(replies, 300)
    for at in (1, 2):
        h.keep(S1, [tone(0.1)], f"Reply {at}.", at)
    unlink, stat_, one = os.unlink, os.stat, f"{mark_of('Reply 1.')}.opus"
    monkeypatch.setattr(os, "unlink", refused(one, unlink))
    for at in (3, 4):
        h.keep(S2, [tone(0.1)], f"Reply {at}.", at)
    monkeypatch.setattr(os, "unlink", unlink)
    (replies / S1 / "notes.txt").write_bytes(b"x")  # so it is read again
    monkeypatch.setattr(os, "stat", refused(f"{mark_of('Reply 2.')}.opus", stat_))
    h.keep(S2, [tone(0.1)], "Reply 3.", 5)
    monkeypatch.setattr(os, "stat", stat_)
    assert (replies / S1 / one).exists()
    h.keep(S2, [tone(0.1)], "Reply 3.", 6)
    assert not (replies / S1 / one).exists()
    assert [e["at"] for e in index(replies)] == [2]


def test_an_index_that_is_right_is_not_written_again(replies, small):
    kept(replies).keep(S1, [tone(0.1)], "One.", 1)
    path = replies / S1 / "index.json"
    before = path.stat().st_ino
    kept(replies).keep(S2, [tone(0.1)], "Two.", 2)
    assert path.stat().st_ino == before


def test_the_new_reply_is_never_the_one_to_go(replies, small):
    h = kept(replies, 300)
    for n in range(3):
        h.keep(S1, [tone(0.1)], f"Ahead {n}.", 9000 + n)
    (replies / S1 / "notes.txt").write_bytes(b"x")
    h.keep(S2, [tone(0.1)], "Now.", 1000)
    assert [e["at"] for e in index(replies, S2)] == [1000]
    assert [e["at"] for e in index(replies)] == [999, 999], "the index tells of the new times"


@pytest.mark.parametrize("last_first", [False, True])
def test_replies_of_one_time_keep_their_order_over_a_restart(
    replies, small, monkeypatch, last_first
):
    listdir = os.listdir
    monkeypatch.setattr(os, "listdir", lambda *a: sorted(listdir(*a), reverse=last_first))
    h = kept(replies, 600)
    for n in range(6):
        h.keep(S1, [tone(0.1)], f"Reply {n}.", 1000 + n)
    h.keep(S2, [tone(0.1)], "From a clock far behind.", 10)
    h = kept(replies, 600)
    for n in range(2):
        h.keep(S2, [tone(0.1)], f"Later {n}.", 2000 + n)
    left = {mark_of(f"Reply {n}."): n for n in range(6)}
    assert [left[e["mark"]] for e in index(replies)] == [3, 4, 5]


@pytest.mark.parametrize("what", ["write", "mkdir"])
def test_a_lower_limit_counts_though_the_disk_is_full(replies, small, monkeypatch, what):
    h = kept(replies)
    for at in range(6):
        h.keep(S1, [tone(0.1)], f"Reply {at}.", at)
    put, h = history._put, kept(replies, 200)

    def full(folder, name, data, at=None):
        if name != "index.json":
            raise OSError(28, "No space left on device")
        put(folder, name, data)

    def no_folder(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(*((history, "_put", full) if what == "write" else (os, "mkdir", no_folder)))
    h.keep(S2, [tone(0.1)], "New.", 9)
    assert [e["at"] for e in index(replies)] == [4, 5]
    assert os.listdir(replies) == [S1]


def test_files_go_though_the_index_cannot_be_written(replies, small, monkeypatch):
    h = kept(replies, 200)
    for at in (1, 2):
        h.keep(S1, [tone(0.1)], f"Reply {at}.", at)
    monkeypatch.setattr(os, "replace", refused("index.json", os.replace))
    h.keep(S1, [tone(0.1)], "Reply 3.", 3)
    assert not (replies / S1 / f"{mark_of('Reply 1.')}.opus").exists()


def test_a_folder_a_program_is_in_goes_once_it_can(replies, small, monkeypatch):
    rmdir = os.rmdir
    h = kept(replies, 200)
    h.keep(S1, [tone(0.1)], "One.", 1)
    monkeypatch.setattr(os, "rmdir", refused(S1, rmdir))
    for at in (2, 3, 4):
        h.keep(S2, [tone(0.1)], f"Reply {at}.", at)
    assert os.listdir(replies / S1) == []
    monkeypatch.setattr(os, "rmdir", rmdir)
    h.keep(S2, [tone(0.1)], "Reply 5.", 5)
    assert os.listdir(replies) == [S2]


def test_a_folder_that_was_not_tidied_to_its_end_is_tidied_later(replies, small, monkeypatch):
    listdir, h = os.listdir, kept(replies, 200)
    h.keep(S1, [tone(0.1)], "One.", 1)
    h.keep(S2, [tone(0.1)], "Two.", 2)

    def fails(*a):
        raise OSError(5, "I/O error")

    monkeypatch.setattr(os, "listdir", fails)
    h.keep(S2, [tone(0.1)], "Three.", 3)
    monkeypatch.setattr(os, "listdir", listdir)
    h.keep(S2, [tone(0.1)], "Four.", 4)
    assert os.listdir(replies) == [S2]


def test_a_folder_nobody_changed_is_not_read_again(replies, small, monkeypatch):
    h = kept(replies, 400)
    h.keep(S1, [tone(0.1)], "One.", 1)
    h.keep(S2, [tone(0.1)], "Two.", 2)
    read = []
    was = history._kept
    monkeypatch.setattr(history, "_kept", lambda *a: read.append(1) or was(*a))
    for at in range(3, 9):
        h.keep(S2, [tone(0.1)], f"Reply {at}.", at)
    assert read == []


def test_a_close_that_runs_out_of_time_keeps_the_folder(replies, monkeypatch):
    go = threading.Event()
    monkeypatch.setattr(history, "opus", lambda *a: (go.wait(5), b"o" * 100)[1])
    first = ReplyHistory(replies, 10**9)
    first.keep(S1, [tone(0.1)], "One.", 1)
    until = time.monotonic() + 5
    while first._claim is None and time.monotonic() < until:
        time.sleep(0.005)
    first.close(time.monotonic())
    second = ReplyHistory(replies, 10**9, background=False)
    second.keep(S2, [tone(0.1)], "Two.", 2)
    assert not (replies / S2).exists(), "the first still writes"
    go.set()
    first.close(time.monotonic() + 5)
    assert [e["at"] for e in index(replies)] == [1]


def test_a_reply_too_long_for_the_limit_costs_no_other(replies, monkeypatch):
    h = kept(replies, 300)
    monkeypatch.setattr(history, "opus", lambda samples, rate: b"o" * 100)
    h.keep(S1, [tone(0.1)], "One.", 1)
    monkeypatch.setattr(history, "opus", lambda samples, rate: b"o" * 301)
    h.keep(S1, [tone(0.1)], "Long.", 2)
    assert [e["at"] for e in index(replies)] == [1]


@pytest.mark.parametrize("kind", ["link", "folder", "fifo", "dangling link"])
def test_an_index_that_is_no_file_of_keryxs_is_not_followed_or_waited_for(replies, small, kind):
    folder = replies / S1
    folder.mkdir(parents=True)
    KINDS[kind](folder / "index.json")
    h = kept(replies, 200)
    for at in (1, 2, 3):
        h.keep(S1 if at == 1 else S2, [tone(0.1)], f"Reply {at}.", at)
    assert [e["at"] for e in index(replies, S2)] == [2, 3]
    if kind == "link":
        assert (replies.parent / "precious").read_bytes() == b"x" * 100
    if kind == "folder":
        assert (folder / "index.json" / "gold").exists()


def test_an_index_that_is_a_folder_leaves_no_file_open(replies, small):
    (replies / S1 / "index.json").mkdir(parents=True)
    h = kept(replies)
    before = len(os.listdir("/proc/self/fd"))
    for at in range(5):
        (replies / S1 / f"notes {at}").touch()  # so that the folder is read again
        h.keep(S1, [tone(0.1)], f"Reply {at}.", at)
    assert len(os.listdir("/proc/self/fd")) <= before + 1  # and the folder's claim


@pytest.mark.parametrize("what", ["index.json", f"{mark_of('Reply 1.')}.opus"])
def test_one_file_held_open_holds_up_no_other_session(replies, small, monkeypatch, what):
    """Each of S1 and S3 loses a reply at once, and one of S1's files cannot be touched."""
    h = kept(replies, 400)
    for at, session in ((1, S1), (2, S3), (3, S1), (4, S3)):
        h.keep(session, [tone(0.1)], f"Reply {at}.", at)
    of_s1 = os.stat(replies / S1).st_ino

    def held(call):
        def no(*a, **k):
            fd = k.get("dir_fd", k.get("dst_dir_fd"))
            if what in a and os.fstat(fd).st_ino == of_s1:
                raise PermissionError(13, "open in another program")
            return call(*a, **k)

        return no

    with monkeypatch.context() as m:
        m.setattr(os, "replace", held(os.replace))
        m.setattr(os, "unlink", held(os.unlink))
        m.setattr(history, "opus", lambda samples, rate: b"o" * 200)
        h.keep(S2, [tone(0.1)], "Reply 5.", 5)
    assert [e["at"] for e in index(replies, S3)] == [4]
    assert len(list((replies / S3).glob("*.opus"))) == 1
    h.keep(S2, [tone(0.1)], "Reply 5.", 6)
    assert [e["at"] for e in index(replies)] == [3]
    assert len(list((replies / S1).glob("*.opus"))) == 1


def test_one_reply_held_open_holds_up_no_other_of_its_session(replies, small, monkeypatch):
    h = kept(replies, 300)
    for at in (1, 2, 3):
        h.keep(S1, [tone(0.1)], f"Reply {at}.", at)
    for n in (1, 2):
        with monkeypatch.context() as m:
            m.setattr(os, "unlink", refused(f"{mark_of(f'Reply {n}.')}.opus", os.unlink))
            m.setattr(history, "opus", lambda samples, rate: b"o" * 200)
            h.keep(S2, [tone(0.1)], "Long.", 10)
        left = {p.stem for p in (replies / S1).glob("*.opus")}
        assert left == {mark_of(f"Reply {n}."), mark_of("Reply 3.")}
        for at in (1, 2, 3):
            h.keep(S1, [tone(0.1)], f"Reply {at}.", 20 * n + at)


def test_a_temp_name_that_is_a_link_is_not_written_through(replies, small, monkeypatch):
    """Put there again between the look and the write."""
    (replies / S1).mkdir(parents=True)
    precious = replies.parent / "precious"
    precious.write_bytes(b"x")
    tmp = f"tmp-{os.getpid()}-{mark_of('One.')}.opus"
    unlink = os.unlink

    def again(path, *, dir_fd=None):
        with contextlib.suppress(FileNotFoundError):
            unlink(path, dir_fd=dir_fd)
        if path == tmp:
            os.symlink(precious, path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", again)
    kept(replies).keep(S1, [tone(0.1)], "One.", 1)
    assert precious.read_bytes() == b"x"


def test_nothing_is_encoded_where_nothing_is_kept(replies, monkeypatch):
    monkeypatch.setattr(history, "opus", lambda *a: pytest.fail("encoded"))
    (replies.parent / "fleet").rmdir()
    kept(replies).keep(S1, [tone(0.1)], "One.", 1)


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
    assert not h._on, "the speaker closes it"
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
