<div align="center">

# keryx

### Gives Claude Code a voice.

*After each reply, keryx says its gist out loud: a local model writes it, a local voice speaks it.*

[![CI](https://img.shields.io/github/actions/workflow/status/ajbarea/keryx/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/ajbarea/keryx/actions/workflows/ci.yml)
[![Docs](https://img.shields.io/badge/docs-ajbarea.github.io%2Fkeryx-0b6e7a?style=flat-square)](https://ajbarea.github.io/keryx/)
[![License](https://img.shields.io/badge/license-MIT-green?style=flat-square)](LICENSE)
[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.23327640.svg)](https://doi.org/10.5281/zenodo.23327640)

</div>

---

Gives Claude Code a voice. After each reply, keryx says its gist out loud in one or two
sentences: what happened, and what Claude needs from you. It costs no tokens. With the default
settings no reply leaves your machine; only setup goes online, to download the voice model and
Python packages.

## How it works

1. **Hook.** When Claude finishes a turn, the plugin's `Stop` hook sends the reply to a
   background daemon and returns at once.
2. **Shorten.** The daemon strips code, tables and paths. A reply of 200 characters or fewer is
   spoken as written; anything longer goes to a local Ollama model (`gemma3:4b`), which
   rewrites it as one or two sentences.
3. **Speak.** Kokoro-82M turns each sentence into audio on the GPU (CPU if there is none),
   as soon as its words are ready; only the playing waits its turn.
4. **Play.** A long-lived PowerShell process plays each WAV on the Windows side.

It also speaks permission prompts ("I need your permission to use Bash"). A new prompt never cuts
a line off: each line plays to its end, and the next one waits its turn. `/keryx stop` is there for
quiet. One daemon serves every Claude session that shares your
settings, so they never talk over each other; a line starts with the repo's name when it comes from a
different repo than the last one.

Audio goes through Windows because WSLg's PulseAudio sink suspends when idle and then drops
or hangs streams ([microsoft/wslg#1392](https://github.com/microsoft/wslg/issues/1392)).
Audio files rotate through 8 slots in `C:\Windows\Temp\keryx` and are deleted when the
daemon exits. After a crash or a PC shutdown they stay until the daemon next starts. With
klepsydra, each spoken reply is also [kept as sound](docs/reply-clips.md), the newest
500 MB of them, which keryx does not delete when it exits.

## Requirements

- Windows 11 with WSL2 (playback uses `powershell.exe`)
- [uv](https://docs.astral.sh/uv/) and [Ollama](https://ollama.com) with the summarizer
  pulled: `ollama pull gemma3:4b`
- Optional: an NVIDIA GPU. The first run downloads the CUDA runtime wheels (about 2 GB)
  and the Kokoro model files (about 350 MB).
  While it runs, keryx holds about 4.4 GB of GPU memory: 3.7 GB for the summarizer and
  0.7 GB for Kokoro, measured on an 8 GB card.

## Install

```bash
claude plugin marketplace add ajbarea/techne
claude plugin install keryx@techne
```

Then restart Claude Code. The first prompt after install builds the environment and downloads
the models, so the first reply can take several minutes to be spoken; later replies start
speaking in about 1 to 2 seconds.

## Use

| Command | What it does |
| --- | --- |
| `/keryx off` | Stops speech, shuts the daemon down and unloads the summarizer, freeing about 4.4 GB of VRAM |
| `/keryx on` | Turns speech back on; the next prompt starts the daemon |
| `/keryx status` | Shows the settings, whether the daemon is running, and one line per setup check |
| `/keryx stop` | Stops what is being said and what waits; later replies are spoken |
| `/keryx again` | Says this terminal's last line again |
| `/keryx:pronounce` | Teaches keryx how to say a word; Claude also uses it when you say "X should sound like Y" |

`/keryx` is a [mod](https://code.claude.com/docs/en/plugins/mods/overview) command (Claude Code
2.1.287 or later): it runs at once, without a Claude turn, even while Claude is working. On an
older Claude Code it is an unknown command; run `keryx on`, `off`, `stop`, `again` or `status` in a shell.

Typing or dictating "say that again" (or "come again?", "I didn't catch that") replays the
last line without sending the prompt to Claude. `keryx pronounce ajsoftworks AJ soft works`
sets a pronunciation from the shell, `keryx pronounce` lists them, and `keryx pronounce WORD`
forgets one; they are kept in `~/.config/keryx/pronounce.json`. A saying between slashes is
phonemes, for sounds English spelling cannot reach: `keryx pronounce techne /tˈexni/`.

Each terminal speaks in its own voice, through `/clear` and resume too. With
[klepsydra](https://github.com/ajbarea/klepsydra), each session speaks in the face its card
wears. A repo keeps its
voice across restarts, a second terminal open in the same repo borrows another, and
once every single voice is held new terminals get blends of two. `keryx voice` plays a sample in
each voice and lets you pick one (or `keryx voice bella` to set it directly); it also offers a few
specialty voices, like the `nicole` headphone voice, next in rotation after the pool voices.
`keryx voices [N]` just plays the first N voices in the catalogue, stock voices first.

While keryx speaks, Spotify drops to a quarter of its volume and comes back a second after
the last line; set `duck_apps` to turn down other apps instead.

Turn keryx off before a long local-LLM run: Ollama sizes GPU offload when a model loads, so a
large model loaded beside keryx can end up partly on the CPU.

If keryx goes silent, check `~/.local/state/keryx/log/daemon.log`: `mci error 326` means Windows has
no audio output device, for example because the speakers are off. Nothing needs restarting;
the next reply plays once a device is back.

## Settings

`~/.config/keryx/config.json`. A session can set three things for itself in its environment:
`KERYX_VOICE`, `KERYX_SPEAK_ONLY`, and `KERYX_ENABLED=false` to stay silent. Everything else is for
every session, so only the file sets it:

| Field | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | Speak at all |
| `voice` | `af_heart` | Any [Kokoro voice](https://huggingface.co/hexgrad/Kokoro-82M/blob/main/VOICES.md); the first voice handed out |
| `distinct_voices` | `true` | Give each terminal its own voice; `false` speaks every terminal in `voice` |
| `speak_only` | `[]` | Only these sessions speak: session ids, or files (an absolute or `~` path) listing one id a line (text after a `#` is a comment), read at every hook event, so editing the file takes effect at once. A session id changes on `/clear`, so a file the caller keeps current (such as an orchestrator's session record) outlasts a raw id. Every other session's hook stops before the daemon, so it costs nothing. A file that cannot be read, is not a regular file, or is over 64 KiB names nobody. `[]`: every session speaks. Set it with `keryx speak-only` |
| `reserved_voices` | `[]` | Voices handed to a session only when it asks with `KERYX_VOICE` or klepsydra gave it that face: never from the rotation, a repo's home voice, or to a line with no terminal. A blend that includes one counts as reserved, a session already holding one gives it up, and `keryx voice` refuses one. Names as `keryx voice` takes them (`michael` or `am_michael`). For an orchestrator's voice, so no worker sounds like it. Set it with `keryx reserve` |
| `speed` | `1.0` | Speaking rate, `0.5` to `2.0` |
| `loudness` | `-16.0` | Loudness (LUFS) every sentence is brought to before it plays |
| `volume` | `100` | Speech volume (`0` to `100`, applied on a -40 dB to 0 dB curve after loudness normalization; `0` mutes). Read as each sentence is synthesized, so a change reaches the speech within the few sentences already queued. In the file, out-of-range numbers clamp to `0` or `100` and a float rounds. Set it with `keryx volume` |
| `model` | `gemma3:4b` | Ollama model that shortens replies; empty to speak the opening sentences instead. A cloud model (such as `gemma4:cloud`) sends them to Ollama's servers |
| `ollama_host` | `http://localhost:11434` | Ollama server |
| `duck_apps` | `["Spotify"]` | Windows process names turned down while keryx speaks; `[]` for none |
| `duck_ratio` | `0.25` | The share of their volume ducked apps keep |
| `speaking_signal` | `true` | Write `speaking.json` into klepsydra's fleet folder while a line plays, when that folder exists ([format](docs/speaking-signal.md)) |
| `reply_clips` | `true` | Keep each session's latest spoken reply as one WAV in `replies/` beside klepsydra's fleet folder, when that folder exists, for its wall to play again ([format](docs/reply-clips.md)) |
| `reply_history_mb` | `500` | Keep every spoken reply too, as small Opus files of up to this many MB together, the oldest deleted first ([format](docs/reply-clips.md#every-spoken-reply)). `0` keeps no new ones; `reply_clips: false` neither |
| `audio_dir` | `/mnt/c/Windows/Temp/keryx` | Where WAVs are written; must be on a Windows drive |

The daemon logs to `~/.local/state/keryx/log/daemon.log`, one JSON object per line, readable only
by you, and keeps five older files of about 1 MB each. A log from an earlier version moves there from
`~/.cache/keryx/` the next time the daemon starts. Each plugin version runs in its own venv under `~/.cache/keryx/`;
one whose checkout has been removed is deleted the next time keryx runs. The unversioned
`~/.cache/keryx/venv` from 0.5.0 and earlier is never deleted by keryx; remove it by hand
once no daemon runs from it.
`config.json` holds only what you or `keryx on`/`off` set. A file that cannot be read, or a value
of the wrong type, turns speech off, and `keryx status` says why; `on`/`off` keep a file that
cannot be read as `config.json.bad`.

## Development

```bash
make lint   # ruff format --check, ruff check, ty
make test   # pytest with coverage
make docs-build   # build the docs site strictly
```

The [documentation site](https://ajbarea.github.io/keryx/) covers install, commands and settings. [docs/design.md](docs/design.md) records the design decisions and the measurements behind
them; [eval/](eval/) holds the summarizer evaluation.

## Cite

Cite keryx with the metadata in [CITATION.cff](CITATION.cff); GitHub's **Cite this repository** button, in the repository sidebar, turns it into APA and BibTeX. Its DOI, [10.5281/zenodo.23327640](https://doi.org/10.5281/zenodo.23327640), resolves to the latest release on Zenodo.

## Why "keryx"

A *keryx* (κῆρυξ) was a herald in ancient Greece: the one who carried a message and
announced it aloud, briefly, to the people it concerned.
