# Context Quality Guard

Work normally and stay silent about context management during routine turns.
When a context-handoff hook alert fires, or you observe context degradation (repeating failed attempts, forgetting constraints, conflating `VERIFIED`/`UNVERIFIED` facts, or re-reading inspected files) or finish a noisy exploration phase, use the `context-handoff` skill to run `handoff_cli.py assess --from-state --conversation-id <id> --degradation-signals <n>` and add one brief line offering a clean handoff.
Never run `assess` on routine turns.
