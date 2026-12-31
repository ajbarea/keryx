# skill-context — keryx

Repo-specific facts the techne skills read. Logic lives in the skills; only facts belong here.

## repo

- name: keryx
- kind: Claude Code plugin (listed in the `techne` marketplace as `keryx@techne`; this repo
  has no marketplace of its own) with a Zensical docs site. Public.
- default_branch: main
- package_root: `src/keryx/` (hook, client, daemon, summarize, headroom, text, voice, voices, speaker,
  speaking, replies, player, loudness, pronounce, procs, doctor, config; `ducker.cs` is compiled on
  the Windows side). Plugin surface: `.claude-plugin/plugin.json`, `hooks/hooks.json`,
  `hooks/register.ts` (the `/keryx` mod command), `hooks.json` (Antigravity's hooks),
  `skills/pronounce/`, `bin/keryx`, `bin/keryx-replay`, `bin/keryx-notice`. `eval/` holds the summarizer evaluation.
- language: Python (>=3.12,<3.14); CI matrix covers 3.12 and 3.13. TypeScript for the hooks
  module.
- toolchain: uv, ruff (format + lint), ty (types), pytest
- cli_entrypoint: `bin/keryx <command>`; the commands are `COMMANDS` in `src/keryx/__main__.py`
- runner: none. Targets run directly via `make`; there is no `logs/dev-<ts>-*.log` archive
  convention, so the audit's log-reconciliation phase is N/A.
- has: a `cuda` extra (about 2 GB of NVIDIA wheels, not installed in CI), WSL2-only playback
  through `powershell.exe`, no Docker, no frontend.

## audit

### Phase 1 — Lint

- `make lint` → `ruff format --check .`, `ruff check .`, `ty check`, and `cffconvert --validate` on
  `CITATION.cff` (fetched by uv, so the first run needs network)
- `make zizmor`, `make actionlint` → security scan and lint of `.github/workflows/`

### Phase 2 — Test

- `make test` → pytest with coverage. Two tests download the Kokoro model (about 350 MB
  each) and load it on the CPU (#141), so they fail without network. In CI, a skip that
  `tests/ci-skips.toml` does not name fails the run (`tests/ci_skips.py`, a copy of techne's).

### Phase 3 — Mod

- `make mod-test` → `claude plugin test`, a real-engine `/keryx`, and strict `tsc` on
  `hooks/register.ts`. Runs through `npx`, so it needs network.

### Phase 4 — Docs

- `make docs-build` → `python -m zensical build --clean --strict` (python -m so `docs_hooks` imports)

### Fast audit

- `make lint`, `make zizmor`, `make actionlint`, then `make test`

### do_not_run

- `make docs`: interactive server
- `bin/keryx` with `daemon`, `on`, `say`, `again`, `voice`, `voices`, `pronounce WORD SAYING`, `hook` or
  `replay-hook`: start the daemon or play audio through the PC's speakers
- `bin/keryx off`, `bin/keryx stop`: shut down or silence the daemon every session shares

## ci_audit

- workflows: `.github/workflows/ci.yml` (lint-and-test on 3.12 and 3.13, mod),
  `.github/workflows/docs.yml` (strict Zensical build, Pages deploy on main),
  `.github/workflows/dependabot-auto-merge.yml`
- referenced configs: `pyproject.toml` (`requires-python`, `[tool.ruff]`, dev group),
  `uv.lock`, `Makefile`, `zensical.toml`
- tool error markers: `ruff`, `ty`, `FAILED` / `passed` (pytest), `tsc`, `zensical`, `zizmor`,
  `actionlint`

## slop_ground_truth

- `docs/design.md` records every measurement; other docs state behaviour that traces to
  `src/keryx/` and `tests/`. A figure on the site must appear in `docs/design.md`, the README
  or a committed `eval/tally-*.txt`.
- The docs site pages describe code that exists: settings are `Config` in `config.py`, the
  commands are `COMMANDS` in `__main__.py`, the replay phrases are `_REPLAY` in `hook.py`.

## scan_scope

Skip paths:

- `.venv/`, `site/`, `eval/data/`, `__pycache__/`, `.ruff_cache/`, `.pytest_cache/`,
  `.claude-plugin/types/`, `uv.lock`

Subagent scan-area split:

- Library: `src/keryx/**/*.py`
- Plugin surface: `hooks/**`, `bin/*`, `skills/**`
- Tests: `tests/**`
- Config / build: `pyproject.toml`, `Makefile`, `.github/workflows/**`, `zensical.toml`
- Docs: `docs/**/*.md`, `README.md`

## docs_site

- config: `zensical.toml`
- workflow: `.github/workflows/docs.yml`
- css_files (this site's own): `docs/stylesheets/landing.css`, `docs/stylesheets/extra.css`
- js_files: all shared, see below
- build_command: `uv run --no-sync python -m zensical build --clean --strict`
- site_url: `https://ajbarea.github.io/keryx/`
- action_pins: full-SHA pins with a `# vX.Y.Z` comment, kept current by Dependabot; the same
  pins as sphragis's `docs.yml`
- shared files: `overrides/`, `docs/javascripts/`, `docs/stylesheets/shared.css`,
  `docs/stylesheets/figures.css`, `docs_hooks/` and `tests/test_docs_nav.py` come from
  `techne:docs-site`'s `scripts/sync_shared.py`; change them in techne, not here. Dependabot
  watches techne's copy of `docs_hooks/package.json`, so this repo has no npm entry
