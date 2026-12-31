"""The thread that does what speech must not wait for."""

import gc
import threading
import time
import weakref

from keryx.background import Background


def test_a_job_that_fails_does_not_end_the_thread():
    done, bg = [], Background("test", 4)
    bg.run(lambda: 1 / 0)
    bg.run(lambda: done.append(1))
    bg.close(time.monotonic() + 5)
    assert done == [1]


def test_a_job_done_is_let_go_while_the_thread_waits():
    class Audio: ...

    audio, bg, done = Audio(), Background("test", 4), threading.Event()
    seen = weakref.ref(audio)
    bg.run(lambda held=audio: done.set() if held else None)
    del audio
    assert done.wait(5)
    until = time.monotonic() + 5
    while seen() is not None and time.monotonic() < until:
        gc.collect()
        time.sleep(0.01)
    assert seen() is None
    bg.close(time.monotonic() + 5)


def test_nothing_is_done_after_the_close_and_closing_twice_is_safe():
    for threaded in (True, False):
        done, bg = [], Background("test", 4, threaded)
        bg.close(time.monotonic() + 5)
        bg.run(lambda done=done: done.append(1))
        assert bg.close(time.monotonic() + 5)
        assert done == []


def test_what_waits_is_bounded_and_the_close_waits_once():
    go, busy, done, bg = threading.Event(), threading.Event(), [], Background("test", 2)
    bg.run(lambda: (busy.set(), go.wait(10)))
    assert busy.wait(5)
    for n in range(9):
        bg.run(lambda n=n: (go.wait(10), done.append(n)))
    began = time.monotonic()
    assert not bg.close(began + 0.4)
    assert 0.3 < time.monotonic() - began < 0.8
    assert bg._todo.full(), "the end could not even be queued"
    go.set()


def test_the_close_says_whether_a_job_still_runs():
    go, busy, bg = threading.Event(), threading.Event(), Background("test", 2)
    bg.run(lambda: (busy.set(), go.wait(10)))
    assert busy.wait(5)
    assert not bg.close(time.monotonic() + 0.05), "it was queued, and the job goes on"
    go.set()
    assert bg.close(time.monotonic() + 5)
