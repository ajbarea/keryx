"""`keryx daemon` with a made-up voice in place of Kokoro, so nothing is downloaded."""

import sys

from talking_daemon import Tone

from keryx import daemon
from keryx.__main__ import main
from keryx.config import Config

if __name__ == "__main__":
    daemon.KokoroVoice = lambda *a: Tone()  # ty: ignore[invalid-assignment]
    Config.audio_dir = "/mnt/z/keryx-tests"  # as conftest does: ducking is noted in the default one
    sys.exit(main(["daemon"]))
