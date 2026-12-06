# IMPL

## Branch feat/mermaid-build-svg (ajbarea/techne#488)

Slice: Mermaid diagrams drawn to inline SVG at build time (`docs_hooks/`, synced from techne's
docs-site template), so no source flashes and nothing shifts.
- ✅ hook synced byte-equal to techne#522; strict build clean; CI requires build-time SVG.
- 📋 merge after techne#522; watch the Pages deploy; live-measure first paint + layout shift
  (1920 and 390, both schemes) and fill the PR table; then phase 2 (figure redesign).
Verify: `MERMAID_SVG_REQUIRED=1 uv run python -m zensical build --clean --strict`.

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
