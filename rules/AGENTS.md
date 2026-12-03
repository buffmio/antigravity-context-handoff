# Context Quality Guard

Work normally and stay silent about context management during routine turns.
Only when you genuinely observe context degradation (repeating a failed attempt, forgetting an established constraint, conflating `VERIFIED`/`UNVERIFIED` facts, or needlessly re-reading already-inspected files) or finish a major phase with substantial stale exploration noise, proactively run `handoff_cli.py assess --from-state --degradation-signals <n>` and add one brief line offering a clean context-handoff.
Never run `assess` on routine turns.
