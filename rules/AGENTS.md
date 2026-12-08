# Context Quality Guard

Stay silent on context management during routine turns and inside subagent sessions.
When a context-handoff hook fires, follow its ACTION guidance (stay silent on a clean quality check); otherwise, only on genuine degradation (repeating failures, forgetting constraints, conflating `VERIFIED`/`UNVERIFIED`, or re-reading files) or after noisy exploration, load `context-handoff`, run `handoff_cli.py assess --from-state --conversation-id <id> --degradation-signals <n>`, and briefly offer a handoff.
Never run `assess` on routine turns.
