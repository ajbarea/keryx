"""What the user must be told when a session starts, as a hook's `systemMessage`.

`bin/keryx-notice` runs this, and Claude Code waits for it: what an async hook says is not shown to
the user (code.claude.com/docs/en/hooks). It may run before keryx's own venv is built, so it needs
only the standard library.
"""

from __future__ import annotations

import json
import os
import re
import sys

from keryx.config import (
    Config,
    config_path,
    from_text,
    may_speak,
    plain_address,
    unread_settings,
    variable,
)


def lost_settings(cfg: Config) -> dict[str, object]:
    """What an older keryx took from this environment and `config.json` does not say, by setting."""
    lost = {}
    for name in unread_settings():
        try:
            asked = from_text(os.environ[variable(name)], type(getattr(Config(), name)))
        except ValueError:
            continue  # never a usable value
        if asked != getattr(cfg, name):
            lost[name] = asked
    return lost


def to_show(name: str, value: object) -> str:
    """A setting's value as `config.json` holds it. An address may hold a login or a key, and this
    is shown and kept with the session, so one is given whole only when it is a host and port."""
    if name == "ollama_host":
        bare = re.sub(r"^https?://", "", str(value)).rstrip("/")
        if bare != plain_address(str(value)):
            return "..."
    return json.dumps(value)


def notice(cfg: Config) -> str:
    """One short message, or "" when there is nothing to say."""
    if cfg.problem:
        return (
            f"keryx is silent: {cfg.problem}. Correct the file, or move it away to start again"
            " from the defaults."
        )
    lost = lost_settings(cfg)
    if not lost or not cfg.enabled:
        return ""
    shown = ", ".join(f'"{name}": {to_show(name, value)}' for name, value in lost.items())
    path = config_path()
    how = f"add {shown} to {path}" if path.exists() else f"create {path} with {{{shown}}}"
    message = (
        f"keryx no longer reads {', '.join(map(variable, lost))}. To keep"
        f" {'that setting' if len(lost) == 1 else 'those settings'}, {how}, then run /keryx off"
        " and /keryx on."
    )
    if lost.get("reply_clips") is False:
        kept = "every" if cfg.reply_history_mb > 0 else "each session's latest"
        message += (
            " Until then, if you use klepsydra, keryx keeps the sound of"
            f" {kept} spoken reply on this PC."
        )
    return message


def main() -> int:
    try:
        event = json.loads(sys.stdin.read())
    except ValueError:
        event = None
    session = str(event.get("session_id") or "") if isinstance(event, dict) else ""
    cfg = Config.load()
    if (cfg.problem or may_speak(cfg, session)) and (message := notice(cfg)):
        print(json.dumps({"systemMessage": message}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
