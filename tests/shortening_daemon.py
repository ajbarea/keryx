"""The daemon as `keryx daemon` starts it, for test_local_model.py, with a made-up voice in place
of Kokoro, so nothing is downloaded."""

import sys

from talking_daemon import Tone

from keryx import daemon
from keryx.config import Config

if __name__ == "__main__":
    daemon.KokoroVoice = lambda *a: Tone()  # ty: ignore[invalid-assignment]
    cfg = Config.load()
    cfg.audio_dir = sys.argv[1]
    if len(sys.argv) > 2:
        daemon.configure_logging(to_terminal=False)
    daemon.serve(cfg)
