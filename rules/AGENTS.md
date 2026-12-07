# Context Quality Guard

Work normally and stay silent about context management during routine turns.
Only when you genuinely observe context degradation (repeating a failed attempt, forgetting a constraint, conflating `VERIFIED`/`UNVERIFIED` facts, or needlessly re-reading inspected files) or finish a major phase with heavy stale exploration noise, use the `context-handoff` skill to run `handoff_cli.py assess --from-state --degradation-signals <n>` and add one brief line offering a clean context-handoff.
Never run `assess` on routine turns.
