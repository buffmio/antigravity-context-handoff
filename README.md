# Antigravity Context Handoff

A pure-stdlib Antigravity plugin for detecting context pressure and executing lossless, verified, fail-closed context handoffs across conversations.

## Installation

### Via Antigravity CLI (Recommended)

Install directly from GitHub with `agy`:

```bash
agy plugin install https://github.com/buffmio/antigravity-context-handoff
```

### Local Development / Manual Install

If you are developing from a local checkout (or running in an environment without the `agy` CLI), install or update directly into `~/.gemini/config/plugins/context-handoff/`:

```bash
bash scripts/install_local.sh
```

The local installer copies only runtime plugin assets (`plugin.json`, `hooks.json`, `README.md`, `LICENSE`, `assets/`, `hooks/`, `skills/`), strips `__pycache__`, preserves executable bits on Python entrypoints, and never touches `~/.gemini/config/config.json` or `.devcontainer/`.

## Architecture

- `plugin.json` — Official-schema Antigravity plugin manifest (`name: "context-handoff"`, `logo: "assets/logo.svg"`, `license: "MIT"`, 3 `suggestedPrompts`).
- `hooks.json` & `hooks/context_health.py` — Passive `SessionStart` / `PreInvocation` hook (3–5s timeout, fail-open, incremental byte-offset `transcript.jsonl` tailing, 85%/95% occupancy and compaction escalation, 8-turn throttle, zero prose/path leakage in state).
- `skills/context-handoff/SKILL.md` — Concise 8-stage handoff protocol and non-negotiable safety invariants.
- `skills/context-handoff/scripts/handoff_core.py` — Atomic `flock` + `fsync` state primitives, 15-section packet template/validator, secret scanner, and workspace/git fingerprint inspection.
- `skills/context-handoff/scripts/handoff_evidence.py` — Fail-closed `transcript.jsonl` ledger (`snapshot` and `interval` commands).
- `skills/context-handoff/scripts/conversation_bridge.py` — Pure-`urllib` `ConversationService` Connect HTTP+JSON client and bounded zero-token handshake watcher.
- `skills/context-handoff/scripts/handoff_cli.py` — Unified CLI (`assess`, `prepare`, `template`, `validate`, `dispatch`, `await-handshake`, `verify-destination`, `report-handshake`, `archive-plan`, `archive-result`, `close-source`, `usage`, `status`).

## Usage

Run evidence and CLI checks directly with Python 3:

```bash
python3 skills/context-handoff/scripts/handoff_evidence.py snapshot /path/to/transcript.jsonl
python3 skills/context-handoff/scripts/handoff_cli.py usage /path/to/transcript.jsonl
python3 skills/context-handoff/scripts/handoff_cli.py assess --from-state --conversation-id <id>
```

For full interactive orchestration, invoke the `context-handoff` skill or use one of the suggested prompts in Antigravity.

## Honest Measurement Statement

All token accounting uses `accounting_basis: "antigravity.transcript.planner_response.v1"`, separating real current-window occupancy (`input_tokens + cache_read_tokens` on the latest `PLANNER_RESPONSE`) from cumulative `usage` totals (`input_tokens`, `cached_input_tokens`, `uncached_input_tokens`, `output_tokens`, `total_tokens`). `savings_percent` remains `null` (`savings_status: "unproven: no equivalent accepted-work control"`).

## Known Antigravity Boundaries

- **No full-history fork**: Fresh destination conversations start clean from the validated inline packet; destination sessions never open source backup packets.
- **Supported hooks only**: Uses `SessionStart` and `PreInvocation`; does not register `Stop`.
- **Workspace & permissions**: Linked git worktrees are not mutated across worktree boundaries (`HANDOFF NEEDS COMPATIBLE WORKSPACE`); incompatible permissions fail closed (`HANDOFF_NEEDS_COMPATIBLE_PERMISSIONS`).
- **Recoverable archival**: Source archival uses `UpdateConversation` (`archived: true`) only after all 8 archival gates pass (`SOURCE_ARCHIVED_CONFIRMED`), never `DeleteConversation`.

## Testing

Run the full pure-stdlib test suite with warnings treated as errors:

```bash
python3 -W error -m unittest discover -s tests -v
```
