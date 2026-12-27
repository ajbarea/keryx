"""`keryx daemon` with a made-up voice in place of Kokoro, so nothing is downloaded."""

import sys

from talking_daemon import Tone

from keryx import daemon
from keryx.__main__ import main

if __name__ == "__main__":
    daemon.KokoroVoice = lambda *a: Tone()  # ty: ignore[invalid-assignment]
    sys.exit(main(["daemon"]))
