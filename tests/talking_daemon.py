"""A daemon in a process of its own for test_off.py: the real server and speech queue, with a
made-up voice and a player that makes no sound and writes one line to PLAYS for each clip."""

import os
import sys
import threading
from pathlib import Path

import numpy as np

from keryx.config import Config
from keryx.daemon import serve
from keryx.speaker import Speaker
from keryx.voices import VoiceSpec


class Tone:
    voice = VoiceSpec(("af_heart",))

    def synth(self, text: str, voice: VoiceSpec | None = None) -> tuple[np.ndarray, int]:
        return np.full(2400, 0.1, dtype=np.float32), 24000

    def has(self, spec: VoiceSpec) -> bool:
        return True


class Writer:
    def __init__(self, plays: Path):
        self._plays = plays

    def play(self, wav: Path, seconds: float, interrupt: threading.Event) -> bool:
        with self._plays.open("a") as f:
            f.write(f"{wav.name}\n")
        return not interrupt.wait(0.1)

    def stop(self) -> None: ...
    def duck(self) -> None: ...
    def unduck(self) -> None: ...


if __name__ == "__main__":
    audio = Path(sys.argv[1])
    speaker = Speaker(lambda text: text, Tone(), Writer(Path(sys.argv[2])), audio)
    serve(Config(audio_dir=str(audio)), speaker=speaker)
    if len(sys.argv) > 3:  # a process that takes this long to go once it has stopped serving
        threading.Event().wait(float(sys.argv[3]))
    os._exit(0)
