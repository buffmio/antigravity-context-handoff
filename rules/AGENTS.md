# Context Quality Guard

Stay silent on context management on routine turns and in subagents.
On a context-handoff hook, follow ACTION guidance (silent if clean); otherwise, only on drift (repeating failures, forgotten constraints, mixed `VERIFIED`/`UNVERIFIED`, re-reads) or noisy exploration, load `context-handoff`, run `handoff_cli.py assess --from-state --conversation-id <id> --degradation-signals <n>`, and offer a handoff.
Never run `assess` on routine turns; speak to users in plain language without internal codes (L1/L2, signal or metric names).
