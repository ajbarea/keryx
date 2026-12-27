# IMPL

## Branch fix/small-1226: no reply text in the log (#143), and an honest `keryx voice` (#144)

- **Slice**: log lines give a line's length, also when it fails, and Kokoro's error by type and place only.
  `keryx voice` says who speaks in the pick, in every case (`_voice_set`; the table is `CASES` in `tests/test_set_voice.py`).
- **Done**: the findings of both reviews (message, docs, error cause, PR body; the log tests read the fields too).
- **Verify**: `uv run pytest tests/test_set_voice.py tests/test_voice.py tests/test_speaker.py tests/test_daemon.py tests/test_cli.py`
- **Next**: a short check of the last wording changes, then merge. Open question (#153), not in this PR: a specialty pick made outside
  Claude Code is heard only in files, since `pool()` never lets one lead.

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
