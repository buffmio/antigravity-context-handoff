<p align="center">
  <img src="assets/logo.svg" width="88" height="88" alt="Antigravity Context Handoff logo" />
</p>

<h1 align="center">Antigravity Context Handoff</h1>

<p align="center">
  <strong>Lossless, verified, fail-closed context handoffs for long Antigravity conversations.</strong>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License" /></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-3776AB.svg" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-2ea44f.svg" alt="Zero Dependencies" />
  <img src="https://img.shields.io/badge/antigravity-native%20plugin-5b7cfa.svg" alt="Antigravity Native Plugin" />
</p>

---

Long coding sessions degrade as context windows fill up or undergo repeated compactions—causing instruction drift, forgotten constraints, and silent loss of verified state.

**Context Handoff** is a native, zero-dependency Antigravity plugin that passively monitors real context occupancy and orchestrates a clean, verified transfer to a fresh conversation—without full-history forks, unproven token-saving claims, or accidental source deletion.

## Highlights

- **Passive Context Health Monitoring** — Lightweight `SessionStart` / `PreInvocation` hooks incrementally tail `transcript.jsonl` by byte offset, surface advisories at **L1** (`≥ 85%` occupancy or `1st` compaction) and **L2** (`≥ 95%` occupancy or `3rd` compaction), throttle reminders every 8 user turns, and fail open with zero prose or path leakage in persisted state.
- **Validated 15-Section Handoff Packet** — Auto-hydrates git/workspace fingerprints and structured evidence, enforces strict `VERIFIED` vs. `UNVERIFIED` separation, separates `Reply language` from `Locale or time zone`, scans for 10 secret patterns, and caps packets at 12,000 characters.
- **Two-Sided Verified Handshake** — Dispatches an unpinned `Handoff: <goal>` conversation via `ConversationService`, verifies list visibility, performs a bounded (`≤ 60s`) zero-token wait while the fresh conversation checks workspace/HEAD/diff parity (or portable artifact checksums), and persists every step in an atomic state machine.
- **8-Gate Recoverable Archival** — Archives the source conversation via `UpdateConversation(archived: true)` only after all 8 archival gates pass (`SOURCE_ARCHIVED_CONFIRMED`). Never calls `DeleteConversation`, and always provides a manual recovery fallback if archival fails.
- **Honest Token Accounting** — Separates real current-window occupancy from cumulative token totals and refuses to fabricate savings (`savings_percent` stays `null` without an equivalent accepted-work control).
- **Zero Third-Party Dependencies** — Pure Python 3.10+ standard library with explicit UTF-8 I/O and `fcntl.flock` + `fsync` atomic state updates.

## Installation

### Requirements

- [Antigravity](https://antigravity.google) (App, CLI, or IDE)
- Python 3.10+

### Via Antigravity CLI (Recommended)

```bash
agy plugin install https://github.com/buffmio/antigravity-context-handoff
```

### From a Local Checkout (Development / Environments Without `agy`)

```bash
git clone https://github.com/buffmio/antigravity-context-handoff.git
cd antigravity-context-handoff
bash scripts/install_local.sh
```

`scripts/install_local.sh` installs only runtime plugin assets (`plugin.json`, `hooks.json`, `README.md`, `LICENSE`, `assets/`, `hooks/`, `skills/`) into `~/.gemini/config/plugins/context-handoff/`, strips `__pycache__`, preserves executable bits on Python entrypoints, and never modifies `~/.gemini/config/config.json` or `.devcontainer/`.

## Usage

In normal day-to-day work, **you do not need to run any Python commands manually**. Once installed and enabled, the plugin operates through Antigravity's hooks and the `context-handoff` skill.

### 1. Automatic Background Monitoring

While you work, the bundled hooks silently track real context occupancy and compaction events:

| Level | Trigger | Behavior |
| :--- | :--- | :--- |
| **L1** | Context occupancy `≥ 85%` **or** `compactions ≥ 1` | Injects a concise advisory prompting a clean handoff at the next safe boundary. |
| **L2** | Context occupancy `≥ 95%` **or** `compactions ≥ 3` | Escalates with a user-visible markdown recommendation to hand off immediately after finishing the current step. |

Reminders are throttled to at most once every 8 new user turns (with immediate notification on upward level transitions) and stale session state files are automatically pruned after 30 days.

### 2. Triggering a Handoff or Usage Report

Start a handoff or check usage anytime in chat using natural language, `/context-handoff`, or one of the plugin's built-in starter prompts:

- *"Assess current context pressure and decide whether to hand off"*
- *"Prepare and dispatch a verified context handoff to a fresh conversation"*
- *"Report honest token usage for this conversation"*

The agent orchestrates the deterministic scripts automatically and only transitions state when verification checks pass.

## How It Works (8-Stage Protocol)

| Stage | Action | Safety Gate |
| :---: | :--- | :--- |
| **1. Assess** | Evaluate telemetry, compaction count, and chain cooldowns | Blocks on unsafe reasons or active cooldown |
| **2. Checkpoint** | Finish or cleanly pause active edits, builds, or tests | Never interrupts mid-mutation |
| **3. Prepare & Validate** | Hydrate 15-section packet + out-of-repo recovery backup | Rejects placeholders, duplicate headings, `UNVERIFIED` bleed, and secrets |
| **4. Preflight & Dispatch** | Verify workspace/permissions, create `Handoff: <goal>`, verify visibility | Halts fail-closed on linked worktree mismatch or unverified visibility |
| **5. Bounded Wait** | Pause source work and wait `≤ 60s` with zero LLM tokens | Wakes immediately on persisted state or transcript handshake marker |
| **6. Destination Handshake** | Reply in `Reply language`, verify workspace/HEAD/diff or checksums, record status | Destination never opens the source backup packet |
| **7. Close Source** | Evaluate all 8 archival gates and archive via `UpdateConversation` | Recoverable `archived: true` only; never deletes conversations |
| **8. Honest Usage** | Report exact per-conversation or cross-chain transcript totals | Never extrapolates unproven savings |

## Honest Measurement & Known Boundaries

### Honest Measurement Statement

All token accounting uses `accounting_basis: "antigravity.transcript.planner_response.v1"`, separating:

- **Real current-window occupancy**: `input_tokens + cache_read_tokens` on the latest `PLANNER_RESPONSE`
- **Observed cumulative usage**: `input_tokens`, `cached_input_tokens`, `uncached_input_tokens`, `output_tokens`, `total_tokens`

`savings_percent` remains `null` (`savings_status: "unproven: no equivalent accepted-work control"`).

### Known Antigravity Boundaries

- **No full-history fork**: Fresh destination conversations start clean from the validated inline packet; destination sessions never open source backup packets.
- **Supported hooks only**: Registers `SessionStart` (3s timeout) and `PreInvocation` (5s timeout); does not register `Stop`.
- **Context window defaults & overrides**: Because hook payloads and `transcript.jsonl` do not expose runtime context limits, the built-in Antigravity defaults map Gemini 4 Neon / Carbon / Hydrogen to `512,000` tokens and other known Antigravity models (other Gemini, Claude, GPT) to `256,000` tokens (unknown models remain `null` and rely on compaction detection). You can override limits via `AGY_HANDOFF_CONTEXT_WINDOW`, `AGY_CLI_AUTO_COMPACT_OVERRIDE` (`300K`, `0.4M`, `80%`, etc.), or `$PLUGIN_DATA/config.json` (`context_windows`).
- **Workspace & permissions**: Linked git worktrees are not mutated across worktree boundaries (`HANDOFF NEEDS COMPATIBLE WORKSPACE`); incompatible permissions fail closed (`HANDOFF_NEEDS_COMPATIBLE_PERMISSIONS`); packet text is never treated as a permission grant.
- **Recoverable archival**: Source archival uses `UpdateConversation` (`archived: true`) only after all 8 archival gates pass (`SOURCE_ARCHIVED_CONFIRMED`), never `DeleteConversation`.

## CLI & Offline Diagnostics (Advanced)

The underlying scripts are invoked automatically by the `context-handoff` skill, and can also be run directly for offline auditing, debugging, or CI verification:

```bash
PLUGIN_DIR="${HOME}/.gemini/config/plugins/context-handoff"

# Inspect real occupancy, compactions, and structured evidence for one transcript (read-only)
python3 "${PLUGIN_DIR}/skills/context-handoff/scripts/handoff_evidence.py" snapshot /path/to/transcript.jsonl

# Aggregate honest cumulative token usage across one or more transcripts in a handoff chain
python3 "${PLUGIN_DIR}/skills/context-handoff/scripts/handoff_cli.py" usage /path/to/source/transcript.jsonl /path/to/dest/transcript.jsonl

# Check handoff readiness directly from persisted hook session state
python3 "${PLUGIN_DIR}/skills/context-handoff/scripts/handoff_cli.py" assess --from-state --conversation-id <conversation-id>

# Inspect a handoff transaction's persisted state machine
python3 "${PLUGIN_DIR}/skills/context-handoff/scripts/handoff_cli.py" status --handoff-id <handoff-id>
```

> Run `python3 "${PLUGIN_DIR}/skills/context-handoff/scripts/handoff_cli.py" --help` to inspect all 13 deterministic subcommands (`assess`, `prepare`, `template`, `validate`, `dispatch`, `await-handshake`, `verify-destination`, `report-handshake`, `archive-plan`, `archive-result`, `close-source`, `usage`, `status`).

## Project Structure

```text
antigravity-context-handoff/
├── plugin.json                         # Official-schema Antigravity plugin manifest
├── hooks.json                          # SessionStart & PreInvocation lifecycle hooks
├── assets/
│   └── logo.svg                        # 128x128 transparent vector plugin icon
├── hooks/
│   └── context_health.py               # Fail-open incremental transcript telemetry hook
├── skills/context-handoff/
│   ├── SKILL.md                        # Concise 8-stage orchestration protocol
│   └── scripts/
│       ├── handoff_core.py             # Atomic state I/O, 15-section validator, secret scanner
│       ├── handoff_evidence.py         # Fail-closed transcript.jsonl ledger (snapshot/interval)
│       ├── conversation_bridge.py      # Pure-urllib ConversationService client & watcher
│       └── handoff_cli.py              # Unified 13-subcommand CLI & transaction state machine
├── scripts/
│   └── install_local.sh                # Local runtime installer into ~/.gemini/config/plugins/
└── tests/                              # 70 pure-stdlib unit & integration tests
```

## Development & Testing

Run the full pure-stdlib test suite with warnings treated as errors:

```bash
python3 -B -W error -m unittest discover -s tests -v
```

If you have the Antigravity CLI installed, you can also validate the plugin bundle strictly:

```bash
agy plugin validate --strict .
```

## License

Released under the [MIT License](LICENSE).
