# Reply clips

keryx keeps each session's latest spoken reply as one WAV beside klepsydra's fleet folder, so the wall can play it again from the session's card. Beside it a small file says which reply the clip holds. It also keeps [every spoken reply](#every-spoken-reply) as a small Opus file, the newest 500 MB of them. keryx only writes; klepsydra reads. Turn it all off with the `reply_clips` setting.

## Where

`<klepsydra dir>/replies/<session id>.wav`, and its mark in `<session id>.json`, where `<klepsydra dir>` is the folder holding `fleet/`, chosen as for the [speaking signal](speaking-signal.md#where). keryx creates `replies/` only when `fleet/` is a real folder (not missing, not a symlink), and writes nothing while `replies/` is a symlink.

## What a clip holds

- One reply: the sentences keryx said for a Claude Code session's reply, in order, with 0.25 s of silence between them. The repo-name announcement is left out.
- 16-bit PCM mono at Kokoro's rate (24 kHz), the same format as keryx's playback slots.
- The audio before the `volume` setting: at loudness (-16 LUFS by default), so a replay sets its own level.
- A reply is synthesized whole as soon as its words are ready, whatever is playing, and saved then: only the playing waits its turn. One exception: behind a long text read aloud (`keryx say`), a reply is synthesized once two minutes or less of that text wait to be played.
- A reply cut off (`keryx stop`, a replay) while it is being synthesized keeps the sentences made by then. A reply with no sentence synthesized (nothing to say, or cut off before that) removes the session's clip, so an older reply never stands in for it. Notices (approvals, questions) and replays (`keryx again`) are not kept.
- The file is named by the Claude Code session id, lower-case, as in the hook input. A `/clear` starts a new session id, so the new session has no clip until it replies.

## Which reply a clip holds

`<session id>.json` is one JSON object on one line. Never the words.

| Field | Type | Meaning |
| --- | --- | --- |
| `v` | int | Schema version, `1` |
| `mark` | string | The reply's mark (below): 32 hex digits |
| `at` | float | Epoch seconds when keryx was given the reply |
| `bytes` | int | The clip's size. `0`: this reply has nothing to hear, and no clip is coming. Absent: its clip is being made |

keryx writes the mark twice: without `bytes` as soon as it is given the reply, and again with the clip. A session that does not speak gets neither, so a reader knows from the first one that a voice is on its way. A daemon that ends in between, or a clip that cannot be written, leaves that mark as it is: stop waiting a minute after the mark file was written.

The **mark** is made from the reply's text as the agent wrote it (`last_assistant_message` in the Stop hook, the text in the transcript), not from the shortened words that are spoken:

1. Leave out every space, tab, line feed, carriage return, form feed and vertical tab.
2. Keep the first 4,000 characters (Unicode code points).
3. Put U+FFFD in place of each surrogate that stands alone.
4. Take the SHA-256 of that as UTF-8, and keep the first 32 hex digits.

A reader that keeps only the first 8,000 characters of a reply can make the mark too, unless more than half of them are white space: with fewer than 4,000 left it cannot tell, and goes by the times. Two replies with the same text have the same mark.

| Text | Mark |
| --- | --- |
| `Done.` | `ed251864987c367e9641fbdc89c1d83e` |
| ``Tests pass.\n\n- `café` ☕ is\tfixed\n`` | `8680a91da765cb6f51554668b2452e05` |
| `ab ` 4,000 times | `01e924b307eb7d8d58ca3576a2709b80` |

A clip and its mark are two files, so they change one after the other: the mark first. **A mark says what the clip beside it holds only when `bytes` is that clip's size.** When it is not, the clip is an earlier reply's, or was written by an older keryx, which writes no mark: treat it as a clip with no mark (for the reply the mark names, its own clip may be an instant away: wait as for one being made). That can last until the session's next reply: a clip another program holds open against replacing stays behind its new mark.

An older reply never takes a newer one's place: keryx leaves both files alone when the mark there has a later `at` (one ahead of the clock does not count).

## Every spoken reply

`replies/<session id>/<mark>.opus` holds one reply, by its mark: the same sound as the clip (loudness, silences, a reply cut off), as Ogg Opus, mono, about 37 kb/s, 4.6 KB a second. The file's own time is the reply's `at`, set back by keryx when the clock proves to have run ahead. Two replies of one session with the same text share a file, the newer one's sound.

`replies/<session id>/index.json` lists them for readers, oldest first. keryx goes by the files, so an index that is stale, broken or gone deletes nothing and is made again:

```json
{"v": 1, "replies": [{"mark": "ed251864987c367e9641fbdc89c1d83e", "at": 1798700000.25, "voice": "af_bella", "seconds": 9.1, "bytes": 42011}]}
```

| Field | Type | Meaning |
| --- | --- | --- |
| `mark` | string | The reply's [mark](#which-reply-a-clip-holds), and the file's name |
| `at` | float | Epoch seconds when keryx was given the reply |
| `voice` | string | The Kokoro voice that said it, or a blend's formula. Absent when keryx lost its index and made it again |
| `seconds` | float | How long it lasts. Absent likewise |
| `bytes` | int | The file's size |

- A reader offers what the index lists and nothing else. A file is there before the index names it, and leaves the index before it is deleted; still, treat one that is gone when asked for as not kept. An index that another program holds open is written at the next reply.
- A reply is in the index a second or two after its clip: encoding takes about 45 ms for each second of speech, on a thread of its own, after the reply has been handed on to be played. The newest reply is in both places.
- **Size:** `reply_history_mb` is the most they may take together, 500 by default: at 700 spoken replies a day, about two weeks. When a new one passes it, the oldest go first, whichever session they are from, and a folder left empty goes with its last file. What is there is looked at before any goes, so replies you delete yourself count for nothing. One reply larger than the limit is not kept. `0` keeps no new ones and deletes none.
- **What keryx deletes here:** only a regular file whose name is a mark and `.opus`, in a real folder (not a link) named by a session id, in a real `replies/`; its own `index.json` once that folder has no replies left, then the folder if nothing else is in it; and its own `tmp-<pid>-…` files over a minute old. Anything else stays, and keeps its folder. One daemon at a time writes and deletes here; a second one keeps none.
- `keryx off` keeps them all. To remove them, run `keryx off`, delete the folders named by session ids in `replies/`, and run `keryx on` again (with `reply_history_mb` at `0` to keep no more).
- Safari plays Ogg Opus [since 18.4](https://webkit.org/blog/16574/webkit-features-in-safari-18-4/).

## Lifetime

Of the clip and its mark:

- A clip and its mark are written to `tmp-<pid>-<session id>.wav` and `.json` in the same folder, then moved over the old ones with `os.replace`, so a reader sees the old file or the new one.
- After each clip keryx keeps the files of the 32 sessions it wrote for last, by modification time, and deletes the rest. It also deletes its own temp files older than a minute. Other files in the folder are left alone.
- Writes happen in order on one background thread. When the daemon exits it waits two seconds at most for them.
- Any write error is logged at debug and dropped; speech is unaffected.

## Privacy

A clip or a kept reply is the spoken summary of a reply, the same words the speakers played. A mark holds no words, but someone who guesses a whole short reply can check the guess against it, so it gets the same care as the clip. It stays on the machine. A reader that serves it elsewhere (klepsydra's phone wall) should give it the visibility it gives the reply text.
