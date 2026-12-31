"""One thread that does slow jobs in the order they come, so speech does not wait for them."""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable

log = logging.getLogger("keryx")

Job = Callable[[], object]


class Background:
    def __init__(self, name: str, waiting: int, threaded: bool = True):
        """At most `waiting` jobs wait, so a hung drive cannot fill the memory; past that the
        newest is dropped. Not `threaded`, a job is done before `run` returns."""
        self._name = name
        self._todo: queue.Queue[Job | None] = queue.Queue(waiting)
        self._threaded = threaded
        self._thread: threading.Thread | None = None
        self._starting = threading.Lock()
        self._closed = False

    def run(self, job: Job) -> None:
        """Do `job` next; one that fails is logged at debug, and the next is done."""
        if self._closed:
            return
        if not self._threaded:
            self._do(job)
            return
        with self._starting:
            if self._thread is None:
                self._thread = threading.Thread(target=self._work, name=self._name, daemon=True)
                self._thread.start()
        try:
            self._todo.put_nowait(job)
        except queue.Full:
            log.debug("%s is too far behind: a job was dropped", self._name)

    def close(self, deadline: float) -> bool:
        """Let the jobs that wait be done, until `deadline` (monotonic); later ones are dropped.
        Whether none is left or still running."""
        self._closed = True
        if self._thread is None:
            return True
        try:
            self._todo.put(None, timeout=max(0.0, deadline - time.monotonic()))
        except queue.Full:
            return False
        self._thread.join(max(0.0, deadline - time.monotonic()))
        return not self._thread.is_alive()

    def _work(self) -> None:
        while (job := self._todo.get()) is not None:
            self._do(job)
            del job  # and the audio it holds, while the thread waits for the next

    def _do(self, job: Job) -> None:
        try:
            job()
        except Exception as exc:
            log.debug("%s: a job failed: %s", self._name, type(exc).__name__)
