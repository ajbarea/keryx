# IMPL

## Branch fix/safe-start: speech and replies stay where the settings say

- **Slice**: only `config.json` sets what the daemon does (`config.PER_SESSION` names the three settings a
  session's environment has, and `KERYX_ENABLED` can only turn speech off); requests to Ollama use no proxy and
  follow no redirect; `keryx status` tells of a cloud model; a broken `config.json` means speech off; clips left by
  a killed daemon go at the next start; `keryx off` takes 30 s at most, else exits 1; a closed log folder no
  longer silences keryx; docs corrected. A config folder other than `~/.config/keryx` has a daemon of its own
  (`config.own_mark` in the names of its socket, lock, voices, stderr and audio folder). `bin/keryx-notice` is a
  hook Claude Code waits for, since it does not show an async hook's message. Hooks and commands no longer import
  Python files from the folder they start in (`test_start_folder`).
- **Done**: code, docs and tests (`test_local_model`, `test_off`, `test_leftover_audio`, `test_closed_log_folder`,
  `test_config`, `test_cli`, `test_doctor`). A few start a daemon of their own, without sound, voice model or network.
- **Next**: review, merge, then release 0.14.0; its notes are drafted in PR #154.
- **Verify**: `make lint`, `make test`.
- Open from #153: a specialty pick made outside Claude Code is heard only in files, since `pool()` never lets one lead.

## Branch feat/shared-logger-654: the daemon logs through techne's shared logger (ajbarea/techne#654)

- `src/keryx/applog.py` is techne's copy: never edit it here, run techne's `sync_logger.py` instead.
- `daemon.configure_logging` sets it up; the daemon, player, speaker and voice name their events. `config.py` and
  `voices.py` still use plain calls (`event` is null): hooks import them, and applog adds about 2.5 ms to an import.
  So do the debug lines and the `audio_dir` warning.
- klepsydra reads two messages word for word: `quit requested`, and a line that starts `say`/`stop` and ends in the
  session. Tests hold both.
- Verify: `make lint`, `make test`. A daemon started with no `powershell.exe` on PATH makes no sound; `render` requests exercise it.

## Current: CITATION.cff for Zenodo (#106)

Slice: keryx gets a CITATION.cff that follows techne's citation convention (ajbarea/techne#428), so each Zenodo release record takes its title, creator (ORCID, affiliation) and keywords from the file instead of GitHub defaults.

✅ Done
- `CITATION.cff`: title "keryx: gives Claude Code a voice", concept DOI 10.5281/zenodo.23327640, ORCID, affiliation, keywords, MIT, repository and docs links; valid against CFF 1.2.0 (cffconvert).
- `tests/test_citation.py`: pyproject, plugin.json and CITATION.cff versions agree; date-released is ISO; no `.zenodo.json`.
- `Makefile`: `make lint` validates CITATION.cff.
- README Cite section points at the file.

📋 Next
- At each release, bump `version` and `date-released` in CITATION.cff with pyproject and plugin.json (the test fails otherwise).

## Verify
- `make lint` and `make test` clean; techne's sisters `citation.py` reads the file without file gaps.
