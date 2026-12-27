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
| `environment` | Marked `optional`: the variables it names are not read, since one daemon speaks for every session. Move their values to `config.json`. To clear them, the user removes them where they are set (a shell profile, or the `env` block of Claude Code's `settings.json`; under tmux also `tmux set-environment -gu NAME`). |
| `daemon-version` | Marked `optional`: a daemon from an older keryx still runs and may still read `KERYX_` variables. Run the fix line, or start a new session. |
| `daemon` | Marked `optional`: the running daemon uses another model or address than the settings name. Run the fix line. |
| `cloud-model` | Marked `optional`: replies are sent to Ollama's servers to be shortened. Tell the user; if they did not mean that, set `model` as the fix line says, then run `keryx off` and `keryx on`. |
| `ollama` | Start Ollama: the Windows app, or `ollama serve` in WSL. If it is not installed, install it from https://ollama.com/download. |
| `model` | Run the fix line, `ollama pull <model>`. |
| `ollama-memory` | Usually marked `optional`, so the result stays ready. It is `missing` when the KV cache is quantized but flash attention is off, since no model can load then. The drop-in in its fix line needs sudo, so the user runs it with `!`. Restarting Ollama unloads every model, so ask first. `n/a` means Ollama is not a systemd service; see docs/troubleshooting.md. |
| `audio-dir` | Windows plays audio only from its own drives. Set the value the fix line gives, then run `keryx off` and `keryx on`. |

## 3. Check the result

Run `keryx status` again until it prints `result: ready`, then `keryx say "keryx is working"`.

## Cite

Cite keryx through its [CITATION.cff](CITATION.cff); the docs are at https://ajbarea.github.io/keryx/.
