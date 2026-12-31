---
title: Architecture
description: How a Claude Code reply becomes speech, and how the daemon keeps sessions apart.
---

# Architecture

This page is the short version. The [design record](design.md) holds the measurements and the
alternatives that were rejected.

## The pipeline

```mermaid
flowchart LR
    accTitle: From a reply to speech
    accDescr: Claude Code's Stop hook sends the reply to the daemon. A reply over 200 characters goes to gemma3:4b, which shortens it to one or two sentences; a shorter one goes straight on. Kokoro-82M speaks it, and the player plays the WAV.
    %% motion: Hook Daemon Shorten Speak Play
    Hook["Stop hook"] -->|reply| Daemon["Daemon"]
    Daemon -->|over 200 characters| Shorten["Shorten<br/>gemma3:4b"]:::model
    Shorten -->|1-2 sentences| Speak["Speak<br/>Kokoro-82M"]:::model
    Daemon -->|short reply| Speak
    Speak -->|WAV| Play["Play"]:::output
    class Hook,Daemon process
```

The hook is Claude Code's `Stop` hook, calling the daemon over a Unix socket. Shortening goes
to Ollama `gemma3:4b` only for replies over 200 characters once code, tables and paths are
stripped. The player is PowerShell on
Windows, reading the WAV that Kokoro wrote to `audio_dir`.

1. **Hook.** The `keryx hook` entries are async, so Claude Code never waits on them. `Stop`
   sends the reply, `Notification` sends permission and elicitation prompts, and
   `SessionStart` and `UserPromptSubmit` start the daemon and preload the summarizer.
   `bin/keryx-replay` runs synchronously on `UserPromptSubmit`, screens the prompt in the
   shell, and starts Python only for a short prompt that could be "say that again".
   `bin/keryx-notice` runs synchronously on `SessionStart` and says what silences keryx or no
   longer counts, since Claude Code does not show an async hook's message.
2. **Daemon.** One daemon per config folder listens on a Unix socket, guarded by a lock file so a
   second daemon exits instead of taking over the socket. One queue serves every session.
3. **Shorten.** The daemon strips code, tables, headings and paths. A reply of 200 characters
   or fewer is spoken as written. A longer one goes to the Ollama model, which rewrites it as
   one or two sentences. If Ollama is unreachable or fails, the opening sentences are spoken
   instead, up to 320 characters.
4. **Speak.** Kokoro-82M, through `kokoro-onnx`, turns each sentence into audio. It runs on
   CUDA when the `cuda` extra is installed and falls back to the CPU provider otherwise.
   Each reply is synthesized whole at once; only the playing waits its turn. Each sentence is brought to the configured
   loudness (-16 LUFS by default), limited so sample peaks stay under -1.5 dBFS, and scaled by the
   configured `volume` (0 to 100, read as each clip starts to play; the reply clip keeps the unscaled audio).
5. **Play.** One long-lived PowerShell process plays each WAV through MCI and reports when
   the clip stops. The WAV must sit on a Windows drive.
6. **Keep.** With klepsydra, a reply's sound is also saved for its play buttons, on threads speech does not
   wait for: the latest of each session as a WAV, and every one as a small Opus file ([format](reply-clips.md)).

## Why playback goes through Windows

WSLg's PulseAudio sink suspends when idle and then drops or hangs streams
([microsoft/wslg#1392](https://github.com/microsoft/wslg/issues/1392)). PowerShell plays
reliably. A fresh `powershell.exe` costs 309 to 444 ms, so one process stays open and takes
`play`, `mode`, `stop`, `duck` and `unduck` lines on stdin.

## Sessions and terminals

- A new prompt cancels nothing: what is being said plays to its end and what waits is still said.
  Only `keryx stop`, `keryx off`, a newer keryx taking over, and a replay cut speech off.
- A terminal is its Claude Code process, found as the hook's nearest ancestor named `claude` or `claude-code`. An npm install,
  which runs as `node .../@anthropic-ai/claude-code/cli.js`, counts too, and so does an Antigravity
  process (`agy`, `antigravity` or `antigravity-cli`).
  It holds its voice while that process runs, through `/clear` and resume; a session klepsydra
  gave a face speaks in that voice instead (see design.md).
- A repo keeps the voice it was first given, stored by label in `voices.json`. The repo name
  is read from `.git` directly, so a prompt never waits on a `git` subprocess.
- Headless sessions (`claude -p` and the Agent SDK) stay silent.
- The daemon exits after 4 hours idle.
- Antigravity runs the same `keryx hook` from `hooks.json` at the repo root, on `SessionStart`,
  `PreInvocation` and `Stop`. Its `Stop` payload names a transcript file instead of holding the
  reply, so keryx reads the last reply from the end of that file.

## Cold start

Ollama aborts a model load when its client hangs up. The summarizer therefore loads the model
first under a 120 second timeout, then generates under 30 seconds. The model stays loaded for
`keep_alive` (5 minutes by default) after its last use. Unless `keep_alive` is `0` (which skips
preload and unloads after each summary), `SessionStart` and each prompt preload it, so the load
happens while you type and while Claude works.

## Why "keryx"

A *keryx* (<span class="greek">κῆρυξ</span>) was a herald in ancient Greece: the one who carried
a message and announced it aloud, briefly, to the people it concerned. keryx does the same for
a Claude Code reply.
