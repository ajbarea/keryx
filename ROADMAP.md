# Roadmap

Last reviewed: 2026-12-23.

## Possible next steps

- **Lower latency.** Stream the summarizer's tokens and start Kokoro on the first finished
  sentence instead of waiting for the whole line.
- **Spoken subagent results.** `SubagentStop` stays silent today; a long background agent
  finishing may deserve a line.
