"""Hold a folder for this process alone, among daemons that do not share a lock."""

from __future__ import annotations

import hashlib
import os
import socket
from pathlib import Path


def claim_folder(what: str, folder: Path) -> socket.socket | None:
    """Hold `folder`, as `what`, until this is closed or the process ends; None if another does.

    The daemon's lock is one per cache folder, so a daemon with another XDG_CACHE_HOME can be
    using the same folder. An abstract socket name (Linux, unix(7)) goes with its process,
    however that ends, and leaves no file behind."""
    # Windows drives ignore case, so one folder may be spelled two ways.
    name = hashlib.sha256(os.fsencode(str(folder.resolve()).casefold())).hexdigest()
    held = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        held.bind(f"\0keryx-{what}-{name}".encode())
    except OSError:
        held.close()
        return None
    return held
