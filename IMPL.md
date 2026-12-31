# IMPL

## Branch feat/keep-replies-174: every spoken reply is kept as a small Opus file (#174)

- **Slice**: third of four, on top of feat/clip-ready-173 (#180): rebase onto main once that is merged. `docs/reply-clips.md`,
  "Every spoken reply", is the contract ajbarea/klepsydra#1284 reads.
- **Done**: `history.py` (`ReplyHistory`): `replies/<session id>/<mark>.opus` and `index.json`, on a thread of its own
  (`background.py`); the oldest go once they pass `reply_history_mb` (500).
- **Decided**: names are looked up in folders held open (`dir_fd`, `O_NOFOLLOW`), so a link never leads a delete out. Sizes come
  from the index, since asking the Windows drive takes 1 ms a file; past the limit at the first look they are read from
  the files. A reply leaves the index before its file goes; one a Windows program holds open goes at the next reply.
- **Verify**: `uv run pytest tests/test_history.py` (the delete's matrix: kind x name x listed, place x limit). Seen on a real
  Windows folder: 400 replies over a limit of 100, a file held open by PowerShell.
- **Next**: review until clean (it deletes), PR. Phone Safari is not tried.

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
