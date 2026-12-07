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

<p align="center">
  <strong>English</strong> | <a href="README.zh-CN.md">简体中文</a>
</p>

---

Long coding sessions degrade as context windows fill up or undergo repeated compactions—causing instruction drift, forgotten constraints, and silent loss of verified state.

**Context Handoff** is a native, zero-dependency Antigravity plugin that passively monitors real context occupancy and orchestrates a clean, verified transfer to a fresh conversation—without full-history forks, unproven token-saving claims, or accidental source deletion.

## Highlights

- **Passive Context Pressure, Pollution & Drift Monitoring** — Lightweight `SessionStart` and `PreInvocation` hooks incrementally parse `transcript.jsonl` to track real window occupancy, 1-step pending output spikes, lossy compactions, and privacy-safe **6 objective pollution/attention-decay signals** (`long_trajectory`, `tool_thrashing`, `redundant_reads`, `output_noise_pressure`, `rewind_churn`, `soft_trim_loss`) plus exploration-to-write phase transition (`stale_exploration_phase`) using 12-char hashes—failing open with bounded I/O and zero prose or path leakage.
- **Validated 9-Section Handoff Packet** — Auto-hydrates workspace/git/subrepo (`--track-repo`) fingerprints, untracked file status (`porcelain_sha256`), dirty summaries, and usage telemetry; enforces strict header/enum checks and `VERIFIED` vs. `UNVERIFIED` separation; scans for 15 secret patterns and backup-path leaks; caps packets at 12,000 characters with CJK-aware token estimation; and keeps source backup paths strictly isolated from destination prompts.
- **Atomic Two-Sided Handshake** — Creates an unpinned `Handoff: <goal>` conversation inheriting the source model, verifies visibility, performs a bounded (`≤ 60s`) zero-token wait while the destination runs one atomic `confirm` command to verify workspace/HEAD/diff parity (or portable directory compatibility), and persists schema v2 transaction state atomically.
- **Recoverable Source Archival (4 Safety Gates)** — Archives the source conversation (`archived: true`) via `UpdateConversation` only after all 4 safety gates pass and `GetConversation` confirms read-back. Never calls `DeleteConversation`, and preserves the source with clear fallback instructions if archival is blocked or fails.
- **Honest Token Accounting** — Reports real current-window occupancy alongside observed cumulative token totals via unified `handoff_cli.py snapshot` and `handoff_cli.py usage`, and never fabricates unproven token-saving percentages (`savings_percent` stays `null`).
- **Zero Third-Party Dependencies** — Pure Python 3.10+ standard library across all runtime modules, with explicit UTF-8 I/O and locked atomic JSON persistence.

## Installation

### Requirements

- [Antigravity](https://antigravity.google) (App, CLI, or IDE)
- Python 3.10+ (`python3` on `PATH`)
- Linux / macOS (or WSL)

### Via Antigravity CLI (Recommended)

```bash
agy plugin install https://github.com/buffmio/antigravity-context-handoff
```

### Direct Clone (No `agy` CLI Required)

Antigravity automatically discovers any plugin placed under `~/.gemini/config/plugins/<name>/`:

```bash
git clone https://github.com/buffmio/antigravity-context-handoff.git ~/.gemini/config/plugins/context-handoff
```

### Updating & Uninstalling

- **Update**: Re-run `agy plugin install https://github.com/buffmio/antigravity-context-handoff`, or run `git -C ~/.gemini/config/plugins/context-handoff pull` if installed via `git clone`.
- **Disable / Uninstall**: Manage the plugin from Antigravity's **Customizations** page, or remove `~/.gemini/config/plugins/context-handoff` if installed manually.

## Usage

In normal day-to-day work, **you do not need to run any Python commands manually**. Once installed and enabled, the plugin operates automatically through Antigravity's hooks and the `context-handoff` skill.

### 1. Automatic Background Monitoring

While you work, the bundled hooks silently monitor real context occupancy, recent single-step growth, and lossy compactions:

| Level | Trigger | Behavior |
| :--- | :--- | :--- |
| **Quality Check** | Context reaches `≥ 200,000` tokens, `≥ 60` planner steps (at `≥ 60K` tokens), read→write exploration phase transition, **or** 1 objective signal (`tool_thrashing`, `redundant_reads`, `long_trajectory`, `output_noise_pressure`, `rewind_churn`, `soft_trim_loss`) | Emits once per distinct reason with objective telemetry summary and exact `--data-dir`-qualified `assess` command so the agent can inspect pollution/drift without relying on self-diagnosis alone. |
| **L1** | Context occupancy `≥ 70%`, **or** `≥ 2` independent objective pollution/drift signals | Emits once upon crossing the threshold, asking the agent to note usage/signals and offer a lossless handoff at the next safe boundary; if `L1` combines with `≥ 1` objective signal, the hook escalates directly to **L2** (`l1_degradation_l2`) and `assess` likewise upgrades `L1 + ≥ 1` degradation signal to a handoff recommendation. |
| **L2 (High Pressure)** | Occupancy `≥ 80%`, burst/1-step pending projection `≥ 85%`, **or** `L1 + ≥ 1` objective signal (`l1_degradation_l2`) | Injects an urgent alert with the exact runnable `assess` command, asking the agent to warn you prominently in your language and recommend an immediate lossless handoff before compaction; re-alerts every 3 new user turns or immediately on each additional `≥ 5%` jump. |
| **L2 (Post-Compaction)** | `compactions ≥ 1` (any lossy compaction enters post-compaction L2) | Injects an urgent alert asking the agent to warn you, re-verify on-disk state, and mark unverified history as `UNVERIFIED`; re-alerts immediately on each new compaction, every 3 turns when approaching high-pressure/burst cliffs or showing post-compaction re-read amnesia, otherwise every 8 new user turns. |

In addition, a compact rule (`rules/AGENTS.md`) lets the agent proactively load the `context-handoff` skill and run `assess` even before 200K tokens if it genuinely observes attention drift or finishes a noisy exploration phase, while staying silent on routine turns. Every alert reports the active window source and trigger reason, and stale session state is automatically pruned after 30 days.

### 2. Triggering a Handoff or Usage Report

Start a handoff or inspect token usage anytime in chat using natural language, `/context-handoff`, or one of the plugin's built-in starter prompts:

- *"Assess current context pressure and decide whether to hand off"*
- *"Prepare and dispatch a verified context handoff to a fresh conversation"*
- *"Report honest token usage for this conversation"*

The agent runs the deterministic handoff workflow automatically and only advances state when verification checks pass.

## Configuration (Optional)

The plugin works out of the box and **requires no configuration** for typical setups.

Because Antigravity does not expose the active model's context limit to plugins, built-in defaults are used (longest-prefix match):
- **Gemini 4 Neon / Carbon / Hydrogen**: `512,000` tokens
- **Other Gemini / GPT-5 / GPT-6**: `256,000` tokens
- **Claude**: `200,000` tokens
- **Unknown models**: compaction & objective-signal alerts (no percentage calculation)

To add a custom model window or tune thresholds, create `~/.gemini/antigravity/plugin_data/context-handoff/config.json`:

```json
{
  "context_windows": {
    "my-custom-model": 256000
  },
  "quality_check_tokens": 200000,
  "quality_check_steps": 60,
  "l1_ratio": 0.70,
  "l2_ratio": 0.80,
  "burst_l2_ratio": 0.85
}
```

| Field | Purpose | Notes |
| :--- | :--- | :--- |
| `context_windows` | Map of model name to window size (positive integer tokens) | Matches exact name or case-insensitive prefix (longest prefix wins) |
| `quality_check_tokens` | One-shot absolute-token quality check (default `200000`) | Set to `null` or `0` to disable; skipped automatically if L1 triggers first |
| `quality_check_steps` | One-shot planner-step quality check (default `60`, requires `≥ 60K` tokens) | Set to `null` or `0` to disable |
| `l1_ratio` | L1 advisory threshold (default `0.70`) | Must satisfy `0 < l1_ratio < l2_ratio <= burst_l2_ratio <= 1.0` |
| `l2_ratio` | L2 high-pressure alert threshold (default `0.80`) | Invalid values safely fall back to defaults |
| `burst_l2_ratio` | L2 burst-headroom threshold (default `0.85`) | Triggers early when `used + max(recent_max_delta, last_output_tokens + pending_est)` reaches this ratio |

> If you set `AGY_CLI_AUTO_COMPACT_OVERRIDE` (integer, `K`/`M`, or `%`), the plugin honors it directly without silently capping explicit absolute/K/M budgets to built-in defaults.

## How It Works (8-Stage Protocol)

| Stage | Action | Safety Gate |
| :---: | :--- | :--- |
| **1. Assess** | Evaluate hook telemetry, compaction count, and degradation signals | Blocks on unsafe state or missing authorization |
| **2. Checkpoint** | Finish or cleanly pause active edits, builds, or tests | Never interrupts mid-mutation |
| **3. Prepare & Validate** | Hydrate 9-section packet (or import via `--from-file`) + out-of-repo recovery backup | Rejects placeholders, duplicate headings, `UNVERIFIED` bleed, and secrets |
| **4. Preflight & Dispatch** | Inherit `PREPARED` state, check workspace compatibility, create `Handoff: <goal>`, verify visibility | Supports primary checkouts & declared linked worktrees; blocks isolated worktrees outside declared roots |
| **5. Bounded Wait** | Pause source work and wait `≤ 60s` with zero LLM tokens (inline via `dispatch --await` or `await-handshake`) | Pure observer; wakes immediately on persisted state or transcript marker |
| **6. Atomic Handshake** | Destination replies in user's language and runs one `confirm` command | Verifies workspace/HEAD/diff parity; destination never receives or opens the source backup path |
| **7. Close Source** | Evaluate all 4 safety gates and archive via `UpdateConversation` with read-back check | Recoverable `archived: true` only; never deletes conversations |
| **8. Honest Usage** | Report per-conversation (`snapshot`) or cross-chain (`usage`) transcript totals | Never extrapolates unproven savings |

## Design Guarantees & Boundaries

- **Honest Token Accounting**: Separates real current-window occupancy (`input_tokens + cache_read_tokens` on the latest `PLANNER_RESPONSE`) from observed cumulative usage (`input`, `cached`, `uncached`, `output`, `total`). Without a comparable control run, `savings_percent` always remains `null`.
- **Minimal Hook Footprint**: Intentionally registers only `SessionStart` (3s timeout) and `PreInvocation` (5s timeout), omitting `Stop` so turn completion is never blocked; all hook paths fail open.
- **No Full-History Fork**: Fresh conversations start clean from the validated inline packet, never receive the source backup path, and never open source-side backup files.
- **Workspace & Permission Isolation**: Supports primary git checkouts and linked worktrees opened inside a declared workspace root; blocks isolated worktrees outside declared workspace roots (`HANDOFF NEEDS COMPATIBLE WORKSPACE`), fails closed on permission mismatches, and never treats packet text as a runtime permission grant.
- **Recoverable Archival Only**: Source archival uses `UpdateConversation(archived: true)` after all 4 safety gates pass and never invokes `DeleteConversation`.

## CLI & Offline Diagnostics (Advanced)

The unified CLI is invoked automatically by the `context-handoff` skill, and can also be run directly for offline auditing, debugging, or CI verification:

```bash
PLUGIN_DIR="${HOME}/.gemini/config/plugins/context-handoff"
CLI="${PLUGIN_DIR}/skills/context-handoff/scripts/handoff_cli.py"

# Inspect real occupancy, compactions, and cumulative tokens for one transcript (read-only)
python3 "${CLI}" snapshot /path/to/transcript.jsonl

# Aggregate honest cumulative token usage across one or more transcripts in a handoff chain
python3 "${CLI}" usage /path/to/source/transcript.jsonl /path/to/dest/transcript.jsonl

# Check handoff readiness directly from persisted hook session state
python3 "${CLI}" assess --from-state --conversation-id <conversation-id>

# Inspect a handoff transaction's persisted schema v2 state machine
python3 "${CLI}" status --handoff-id <handoff-id>
```

> Run `python3 "${CLI}" --help` to see all 10 deterministic subcommands (`assess`, `prepare`, `validate`, `dispatch`, `confirm`, `await-handshake`, `close-source`, `snapshot`, `usage`, `status`). If you have the Antigravity CLI installed, you can validate a local clone from the repository root with `agy plugin validate --strict .`.

## Project Structure

```text
antigravity-context-handoff/
├── plugin.json                         # Official-schema Antigravity plugin manifest
├── hooks.json                          # SessionStart & PreInvocation lifecycle hooks
├── README.md                           # English documentation
├── README.zh-CN.md                     # Simplified Chinese documentation
├── LICENSE                             # MIT License
├── assets/
│   └── logo.svg                        # 128x128 transparent vector plugin icon
├── hooks/
│   └── context_health.py               # Fail-open incremental transcript telemetry hook
├── rules/
│   └── AGENTS.md                       # Compact quality/attention-drift self-check guard
└── skills/context-handoff/
    ├── SKILL.md                        # Concise 8-stage orchestration protocol
    └── scripts/
        ├── handoff_core.py             # Shared constants, atomic JSON I/O, config & telemetry helpers
        ├── handoff_packet.py           # 9-section packet schema, validator, secret scanner & prompt builder
        ├── handoff_workspace.py        # Git/worktree fingerprinting, compatibility & destination comparison
        ├── handoff_evidence.py         # Fail-closed transcript.jsonl ledger library (snapshot/usage)
        ├── handoff_state.py            # Schema v2 transaction state machine & 4-gate closure evaluator
        ├── conversation_bridge.py      # Pure-urllib ConversationService client & observer-only watcher
        └── handoff_cli.py              # Unified 10-subcommand CLI entrypoint
```

## License

Released under the [MIT License](LICENSE).
