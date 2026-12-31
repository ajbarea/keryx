---
title: Configuration
description: Every keryx setting, its default, and the few a session's environment can set.
---

# Configuration

Settings come from `~/.config/keryx/config.json`. One daemon speaks for every session that uses that
file, and it has the environment of whichever session started it, so no variable sets anything for
the daemon. A session
can set three things for itself: its voice, whether it speaks, and `speak_only`
([variables](#environment-variables)). `keryx status` names any other `KERYX_<FIELD>` it finds, and
shows the model and the address the running daemon uses. Claude Code also shows a message when a
session starts with a variable that used to change a setting `config.json` does not have, or with a
`config.json` that silences keryx.

Sessions started with another `XDG_CONFIG_HOME` have a `config.json` of their own, and so a daemon of
their own: neither one's settings reach the other's sessions. `keryx off`, `keryx on` and
`keryx status` act on the daemon of the folder they run with. Two daemons hold two copies of the
voice model and can speak at the same time; the music then comes back when the first of them is done.
Sessions with another `HOME` but the same `XDG_CACHE_HOME` do share one daemon, and so the settings of
whichever started it.

keryx never sends a request to Ollama through a proxy, whatever `http_proxy` says. The downloads
at setup do use one.

`config.json` holds only what you or a `keryx` command set. A file that is there but cannot be
read, or a value of the wrong type, turns speech off, and `keryx status` and the daemon log say why. With no
file, the defaults apply. A command that sets something keeps a file it cannot read as
`config.json.bad` (then `config.json.bad.1` and so on, so no kept file is replaced) and starts a new
one, with speech off unless the command is `keryx on`.

## Settings

| Field | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | Speak at all |
| `voice` | `af_heart` | Any [Kokoro voice](https://huggingface.co/hexgrad/Kokoro-82M/blob/main/VOICES.md); the first voice handed out |
| `distinct_voices` | `true` | Give each terminal its own voice; `false` speaks every terminal in `voice` |
| `reserved_voices` | `[]` | Voices handed to a session only when it asks with `KERYX_VOICE` or klepsydra gave it that face: never from the rotation, a repo's home voice, or to a line with no terminal. A blend that includes one counts as reserved, a session already holding one gives it up, and `keryx voice` refuses one. Names as `keryx voice` takes them (`michael` or `am_michael`). For an orchestrator's voice, so no worker sounds like it. Set it with `keryx reserve` |
| `speak_only` | `[]` | Only these sessions speak: session ids, or files (an absolute or `~` path) listing one id a line (text after a `#` is a comment), read at every hook event, so editing the file takes effect at once. A session id changes on `/clear`, so a file the caller keeps current (such as an orchestrator's session record) outlasts a raw id. Every other session's hook stops before the daemon, so it costs nothing. A file that cannot be read, is not a regular file, or is over 64 KiB names nobody. `[]`: every session speaks. Set it with `keryx speak-only` |
| `speed` | `1.0` | Speaking rate, from `0.5` to `2.0`; a number outside becomes the nearest of the two |
| `loudness` | `-16.0` | Loudness (LUFS) every sentence is brought to before it plays |
| `volume` | `100` | Speech volume (`0` to `100`, applied on a -40 dB to 0 dB curve after loudness normalization; `0` mutes). Read as each sentence is synthesized, so a change reaches the speech within the few sentences already queued. In the file, out-of-range numbers clamp to `0` or `100` and a float rounds. Set it with `keryx volume` |
| `model` | `gemma3:4b` | Ollama model that shortens replies; empty to speak the opening sentences instead. A cloud model (its tag is `cloud` or ends in `-cloud`) [runs on Ollama's servers](https://docs.ollama.com/cloud), so the replies it shortens are sent there; `keryx status` says so |
| `ollama_host` | `http://localhost:11434` | Ollama server, which receives the replies it shortens. The daemon reads it when it starts |
| `keep_alive` | `5m` | How long Ollama keeps the summarizer loaded after a reply or a warm-up: a Go duration such as `90s` or `10m`, or seconds. `0` skips warm-up and unloads after every summary, the lightest setting; each reply that needs a summary then waits for the model to load (about 5 s when cached, longer from disk). Anything else falls back to `5m` with a warning |
| `min_free_ram_mb` | `2048` | With the summarizer not loaded and less RAM than this available (MiB, `MemAvailable`), a long reply's opening is spoken instead of loading the model. `0` turns the check off. The default is the model's 1.22 GB peak RSS plus earlyoom's 0.5 GB floor, rounded up |
| `min_free_vram_mb` | `4096` | The same for free GPU memory (MiB), read with `nvidia-smi`; no GPU means no check. `0` turns it off. The default is the 3.8 GB loading `gemma3:4b` took, plus margin |
| `duck_apps` | `["Spotify"]` | Windows process names turned down while keryx speaks; `[]` for none |
| `duck_ratio` | `0.25` | The share of their volume ducked apps keep |
| `speaking_signal` | `true` | Write `speaking.json` into klepsydra's fleet folder while a line plays, when that folder exists ([format](speaking-signal.md)) |
| `reply_clips` | `true` | Keep each session's latest spoken reply as one WAV in `replies/` beside klepsydra's fleet folder, when that folder exists, for its wall to play again ([format](reply-clips.md)) |
| `reply_history_mb` | `500` | Keep every spoken reply too, as small Opus files of up to this many MB together, the oldest deleted first ([format](reply-clips.md#every-spoken-reply)). `0` keeps no new ones; `reply_clips: false` neither |
| `audio_dir` | `/mnt/c/Windows/Temp/keryx` | Where WAVs are written; must be on a Windows drive |

## Environment variables

| Variable | Effect |
| --- | --- |
| `KERYX_ENABLED` | In a session's environment, `false` keeps that session silent. It can only turn speech off, so `keryx off` holds for every session that uses the same `config.json` |
| `KERYX_SPEAK_ONLY` | In a session's environment, that session's `speak_only`, comma-separated, in place of the file's |
| `KERYX_LOG_LEVEL` | The least level the daemon logs, such as `debug`; `info` unless set. Read from the session that starts the daemon, for as long as that daemon runs. No level logs what a reply says |
| `KERYX_VOICE` | In a session's environment, the voice that session asks for: its terminal holds it unless it already holds one, so a `keryx voice` pick stays. A face klepsydra gave the session outranks it ([design](design.md)). With `distinct_voices` off, each reply speaks in it. The daemon serves every session and takes its default voice from the file |
| `XDG_CONFIG_HOME` | Moves the config directory; `config.json` and `pronounce.json` live in `$XDG_CONFIG_HOME/keryx`. Its sessions get a daemon of their own, whose socket, lock, `voices.json`, `daemon.stderr` and folder in `audio_dir` carry a mark, such as `keryx-1a2b3c4d5e6f.sock`; they share `daemon.log`. A relative path is ignored here and in the two below |
| `XDG_CACHE_HOME` | Moves the cache directory; the daemon socket, `voices.json` and the venvs live in `$XDG_CACHE_HOME/keryx` |
| `XDG_STATE_HOME` | Moves the state directory; `daemon.log` and `daemon.stderr` live in `$XDG_STATE_HOME/keryx/log` |
| `CLAUDE_CODE_ENTRYPOINT` | Read, not set: a value starting with `sdk` marks a headless session (`claude -p`, the Agent SDK), which keryx keeps silent |

`KERYX_ENABLED` is true for `1`, `true`, `yes` and `on`, and false for anything else. Before 0.14.0
every setting had a variable; put those in the file instead.

## Files

| Path | Holds |
| --- | --- |
| `~/.config/keryx/config.json` | The settings you changed |
| `~/.config/keryx/pronounce.json` | Pronunciations |
| `~/.local/state/keryx/log/daemon.log` | The daemon's log, one JSON object per line (`ts`, `level`, `event`, `message` and what the event is about), readable only by you; five older files of about 1 MB each are kept |
| `~/.local/state/keryx/log/daemon.stderr` | What a dying daemon wrote to stderr (an import error, a native abort); the last one that was not empty is kept as `daemon.stderr.1` |
| `~/.cache/keryx/voices.json` | Which voice each repo was given |
| `~/.cache/keryx/venv-<version>-<checksum>` | One venv per plugin version and checkout |
| `<audio_dir>` | Spoken WAVs, rotating through 8 slots (in `config-<mark>` inside it with another `XDG_CONFIG_HOME`); deleted when the daemon exits, and after a crash or a PC shutdown when it next starts. In a folder reached through a link they stay |
| `replies/` beside klepsydra's fleet folder | Each session's latest reply as a WAV and a mark that says which reply it is, the newest 32 sessions', and every spoken reply as Opus, the newest `reply_history_mb` ([format](reply-clips.md)); `keryx off` does not delete them |

Each plugin version runs in its own venv. One whose checkout has been removed is deleted the
next time keryx runs. The unversioned `~/.cache/keryx/venv` from 0.5.0 and earlier is never
deleted by keryx; remove it by hand once no daemon runs from it.

## Ducking

While keryx speaks, apps in `duck_apps` drop to `duck_ratio` of their volume and come back a
second after the last line. A duck covers every active output device. The original volumes are
written to `/mnt/c/Windows/Temp/keryx/keryx-ducked.txt`, whatever `audio_dir` says, before anything changes, and a restart restores them, so a crash
cannot leave the music down. A level you change by hand during speech is kept.

To duck another app, name its Windows process in `config.json`, then run `keryx off` and `keryx on`:

```json
{"duck_apps": ["Spotify", "vlc"]}
```

## Choosing a different summarizer

Set `model` to any model Ollama serves, or to the empty string to skip the model and speak the
opening sentences of each reply. The default was chosen over three blind-judged rounds; the
[design record](design.md#which-model-and-the-prompt) has the scores. Two summarizer models
loaded beside Kokoro filled an 8 GB card in that record's measurements.
