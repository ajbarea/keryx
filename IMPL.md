# IMPL

## Branch feat/mermaid-p2 (ajbarea/techne#528)

Slice: this site's Mermaid figures redrawn to techne's figure system.
- ✅ figure system synced from techne (ajbarea/techne#528): role shapes and colours,
  legend, phone twin, one pulse; `figures.css` + `figures.js` listed in zensical.toml.
- ✅ pipeline shows the short-reply bypass, both models (gemma3:4b, Kokoro-82M) and
  the 200-character threshold; wide drawing when the column allows, twin otherwise.
- 📋 merge after techne#528; watch the Pages deploy; live-measure first paint, CLS and
  pulse frame time (1920 + 390, both schemes, three loads, techne#522's method).
Shots: briefing shots/2026-12-07/mermaid-p2-figures/.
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
