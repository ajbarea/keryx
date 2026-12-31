# IMPL

## Branch ci/skips-declared: in CI, a test that skips fails the run unless a list names it (ajbarea/techne#763)

- **Slice**: `tests/ci_skips.py` is techne's copy (edit it there). `tests/ci-skips.toml` declares the one skip CI has (a clip played through Windows PowerShell).
- **Verify**: `CI=true uv run pytest tests/test_ci_skips.py`
- **Next**: review, CI, then the orchestrator merges.

## Branch feat/keep-replies-174: every spoken reply is kept as a small Opus file (#174)

- **Slice**: third of four (#180, the first, is merged). `docs/reply-clips.md`, "Every spoken reply", is the contract
  ajbarea/klepsydra#1284 reads.
- **Done**: `history.py` (`ReplyHistory`): `replies/<session id>/<mark>.opus` and `index.json`, on a thread of its own
  (`background.py`); the oldest go once they pass `reply_history_mb` (500).
- **Decided**: names are looked up in folders held open (`dir_fd`, `O_NOFOLLOW`), so a link never leads a delete out. The files
  are the truth, each with its reply's time as its own; the index is written for readers and believed only for a voice and
  a length. The first look asks for every size (0.7 ms a file on the Windows drive, once a daemon, on its own thread).
  Before a delete, each session folder's time is asked for, and one that somebody else changed is read again. A
  reply leaves the index before its file goes; what a Windows program holds open is done at the next reply. One
  daemon at a time (`claim.py`, as for the audio folder).
- **r1** (fresh Opus, f530aef): 2 Blocking (a huge number in one index stopped all keeping; the delete believed the index's
  sizes and times, so it took replies that should stay), 6 Should-fix, 5 Nits. Fixed by the design above, but for one
  nit: a daemon started on a broken config that is put right at once runs with the default limit.
- **r2** (fresh Opus, 5704cc4): 0 Blocking, 2 Should-fix (a reply the user deleted went unnoticed once an index had been held
  open, so an older one went too early; a folder that failed to open once was not counted), 6 Nits. All fixed: a folder is
  looked at again just before its index is written, and what could not be read is tried at every reply. Left: a
  user who deletes only an `index.json` gets it back with that session's next reply.
- **r3** (fresh Opus, 4453def): clean, 4 Nits. Two fixed (a delete by the user in the same instant as a save; three guards
  without a test). Left, put right by the next daemon: a session folder put back while the daemon runs is not counted.
- **After the merge** (branch fix/ahead-order): replies from a clock that ran ahead got the time of the reply just kept,
  so after a restart the order of the folders on the disk said which went first, and a test failed on one CI machine.
  They get a second less now. A fresh Opus reader (a6ff75f): code clean, 3 Nits. Left: after a restart such replies lose
  their order across sessions among themselves; they are given the new time only once the limit is passed, so until
  then they count as the newest.
- #180's round 3 nits are here too: the summarizer holds up the exit 5 s at most, no audio outlives its synthesis.
- **Verify**: `uv run pytest tests/test_history.py` (the delete's matrix: kind x name x listed, place x limit; a kill before each system call). Seen on a real
  Windows folder: 400 replies over a limit of 100, a file held open by PowerShell.
- **Next**: merge, after ajbarea/klepsydra#1293 and #1296 (klepsydra's CI compares its settings with keryx's main). Phone Safari is not tried.

## Branch feat/clip-ready-173: a reply's clip is ready before its turn to speak (#173)

- **Slice**: first of four, in this order: #173 (here), ajbarea/klepsydra#1283, #174, ajbarea/klepsydra#1284.
  A reply is synthesized whole at once and its clip saved, with a mark beside it that names the reply; only the
  playing waits its turn. `docs/reply-clips.md` is the contract klepsydra reads.
- **Done**: contract, `replies.py` (mark, order, prune by session), `speaker.py` (`_synth_loop` → `_lay_loop` →
  `_play_loop`), tests, measurements in `docs/design.md`. A mark with no `bytes` is written as soon as keryx has the
  reply, so a card can say its voice is on its way; all writes are on one thread of their own.
- **r1** (fresh Opus): 0 Blocking, 1 Should-fix (a long notice's audio was all held to its end), 2 Nits (docs); fixed.
- **r2** (fresh Opus): 0 Blocking, 1 Should-fix (the exit could wait twice, and longer than the docs say: one
  deadline now, for the writer and for the speaker's threads), 6 Nits; fixed but for one (a full queue drops the
  newest reply; only a hung drive fills it, and the card then stops waiting after a minute).
- **Next**: review until a round is clean, merge. Then #174 keeps every reply as Opus in `replies/<session id>/<mark>.opus`.
- **Verify**: `make lint`, `make test`. The gap between sentences through MCI itself is not measured: the PC had no
  sound device on 2026-12-31.
- klepsydra reads two log messages word for word: `quit requested`, and a line that starts `say`/`stop` and ends in the
  session. Tests hold both.
