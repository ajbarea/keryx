# keryx setup runbook

This is the setup guide for keryx, written for an agent guiding a user. keryx runs on WSL2 under Windows. Run `keryx status` first and work through the lines it marks `missing`.

## Rules

- `keryx status` only reads. Run it again after each fix.
- The user runs, with `!`, any fix that contains `sudo`, needs a browser or needs an admin password. After the user approves, the agent may run any other fix.
- Report only what `keryx status` printed.
- Never stop the keryx daemon to test a fix.

## 1. Check where things stand

Run `keryx status` (or `/keryx status` in Claude Code). It prints the settings as JSON, then one line per check: `ok`, `optional`, `missing` or `n/a`, the check's name, and a detail, with `fix:` lines under a missing or optional one. The last line is `result: ready`, or `result: missing` with the names that failed. If the shell says keryx needs uv, install uv first.

## 2. Fix each missing line

| Check | What to do |
| --- | --- |
| `uv` | Run the fix line, then open a new terminal. |
| `powershell.exe` | keryx is running outside WSL2 and cannot play audio there. |
| `config` | `config.json` cannot be read or holds a value of the wrong type, so speech is off. The line says what and where; correct the file with the user. |
| `log` | Marked `optional`: keryx speaks without a log. Make the folder it names writable. |
| `ollama-host` | Marked `optional`: `KERYX_OLLAMA_HOST` is not read, or the running daemon uses another address than the settings name. Run the fix line. |
| `ollama` | Start Ollama: the Windows app, or `ollama serve` in WSL. If it is not installed, install it from https://ollama.com/download. |
| `model` | Run the fix line, `ollama pull <model>`. |
| `ollama-memory` | Usually marked `optional`, so the result stays ready. It is `missing` when the KV cache is quantized but flash attention is off, since no model can load then. The drop-in in its fix line needs sudo, so the user runs it with `!`. Restarting Ollama unloads every model, so ask first. `n/a` means Ollama is not a systemd service; see docs/troubleshooting.md. |
| `audio-dir` | Windows plays audio only from its own drives. The line names where the value comes from. From the config file: set the value the fix line gives. From `KERYX_AUDIO_DIR`: the user removes it where it is set (a shell profile, or the `env` block of Claude Code's `settings.json`), clears tmux's copy (`tmux set-environment -gu KERYX_AUDIO_DIR`), then from a new shell starts again every Claude Code session that had it, this one included, and runs `keryx off` and `keryx on`. A daemon inherits the variable from whatever started it. |

## 3. Check the result

Run `keryx status` again until it prints `result: ready`, then `keryx say "keryx is working"`.

## Cite

Cite keryx through its [CITATION.cff](CITATION.cff); the docs are at https://ajbarea.github.io/keryx/.
