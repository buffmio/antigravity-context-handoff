<p align="center">
  <img src="assets/logo.svg" width="88" height="88" alt="Antigravity Context Handoff logo" />
</p>

<h1 align="center">Antigravity Context Handoff</h1>

<p align="center">
  <strong>Monitor context usage and session health in long Antigravity conversations, and hand off work cleanly to a fresh session before quality declines.</strong>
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

In extended coding conversations, accumulating context makes models more likely to overlook earlier constraints, re-read the same files, repeat failed attempts, or lose important details after automatic compaction.

**Antigravity Context Handoff** is a zero-dependency native Antigravity plugin that tracks context occupancy and session health in the background. When the context window gets tight or quality begins to decline, it alerts the agent so it can transfer your goal, verified progress, open items, and ruled-out approaches into a clean new session. The destination session verifies workspace parity before continuing; the original conversation is kept by default and, if you authorize closing it, is archived rather than deleted.

## Installation

Requirements: [Antigravity](https://antigravity.google) (App, CLI, or IDE), Python 3.10+, and Linux / macOS (or WSL; native Windows is not yet supported).

**Via Antigravity CLI (Recommended)**

```bash
agy plugin install https://github.com/buffmio/antigravity-context-handoff
```

**Manual Clone (No `agy` CLI Required)**

```bash
git clone https://github.com/buffmio/antigravity-context-handoff.git ~/.gemini/config/plugins/context-handoff
```

- **Update**: Re-run the `agy plugin install` command above, or run `git -C ~/.gemini/config/plugins/context-handoff pull`.
- **Disable / Uninstall**: Manage the plugin on Antigravity's **Customizations** page, or remove `~/.gemini/config/plugins/context-handoff` if installed manually.

## Key Capabilities

- **Background Health Monitoring**: Quietly tracks context occupancy, step count, and compaction events (occupied token count uses `input_tokens + cache_read_tokens + output_tokens`, matching the Antigravity UI) while watching for warning signs such as repeated retries, redundant file reads, and truncated large outputs—triggering alerts only when intervention is warranted.
- **Structured Session Handoff**: Instead of copying lengthy chat history, summarizes the current state into a focused handoff document that separates **verified results (`VERIFIED`)** from **unverified or open items (`UNVERIFIED`)**, preserves constraints and ruled-out paths, and blocks common secrets or unfinished placeholders.
- **Workspace Verification & Safe Archival**: Before the new session continues work, it verifies that the directory, git branch, uncommitted changes, and untracked files match the source session (supporting primary checkouts, linked worktrees inside the workspace, and non-git directories with nested subrepos). The original conversation stays intact by default; if closing is authorized after verification, it is archived (recoverable anytime) and never deleted.
- **Token Usage Reporting**: Ask the agent in chat or run the CLI directly against transcript logs (no separate UI panel) to inspect a session's current context occupancy, compaction count, and cumulative token consumption, or combine multiple specified transcripts for total usage.

## Usage

Once installed and enabled, **daily usage requires no manual command entry**—background monitoring runs automatically.

### 1. Automatic Alerts

The plugin stays silent during routine turns; when a threshold below is met, a background hook injects an internal notice to the agent, which surfaces it to you when action is needed:

| Level | Trigger | Behavior |
| :--- | :--- | :--- |
| **Quality Check** | Context reaches `200,000` tokens, session reaches `60` steps (with `≥ 60K` tokens), or early warning signs appear (repeated retries, redundant reads, etc.) | Prompts the agent to inspect session health; if nothing is wrong, it stays silent and continues without interrupting you. |
| **L1 Advisory** | Context occupancy reaches `70%`, or `≥ 2` warning signs appear together | Lets the agent finish the current reply, then notes context usage and suggests switching to a fresh session at the next safe checkpoint. |
| **L2 Urgent / Post-Compaction** | Context occupancy reaches `80%`, `70%+` combined with any warning sign, current occupancy plus projected single-step growth reaches `85%`, or automatic compaction has occurred | Recommends an immediate handoff; after compaction, also instructs the agent to re-verify on-disk files rather than relying on compacted history. |

### 2. Manual Trigger

You can initiate an assessment, handoff, or usage report anytime via natural language, `/context-handoff`, or the built-in prompts:

- *"Assess current context pressure and decide whether to hand off"*
- *"Prepare and dispatch a verified context handoff to a fresh conversation"*
- *"Report honest token usage for this conversation"*

### 3. Handoff Workflow

1. **Wait for a safe checkpoint**: Active file edits, builds, and tests complete before the handoff starts.
2. **Generate and validate the summary**: Compiles the goal, constraints, verified findings (`VERIFIED`), open items (`UNVERIFIED`), and ruled-out approaches while validating required fields and blocking secrets or placeholders.
3. **Create the new session and verify parity**: Opens a `Handoff: <goal>` conversation on the current model by default; the new session verifies directory path, git state, and the permissions needed to continue before proceeding.
4. **Archive the source session only if authorized**: The source conversation stays active by default; if you have authorized closing it, archival runs only after the new session passes verification and is confirmed visible in the conversation list. If any check fails, the source conversation remains untouched; if the local conversation service is unavailable, the validated summary is output directly for manual copy.

## Privacy & Reliability

- **Archive only, never delete**: The source conversation stays untouched by default; closing it requires destination verification, confirmed visibility in the conversation list, and explicit authorization, and remains recoverable at any time.
- **No chat prose stored, never blocks turns**: Background monitoring records only token metrics, counts, and one-way short hashes—never conversation text or file paths—and steps aside automatically if any hook error occurs.
- **Session isolation and automatic cleanup**: State is isolated per conversation, child subagent sessions are skipped so they never pollute parent metrics, and stale state files older than 30 days are pruned automatically.
- **Zero third-party dependencies**: Implemented entirely with the Python 3.10+ standard library.

## Configuration (Optional)

The default settings cover common models out of the box—**most setups require no configuration**.

Built-in default context windows (matched by model-name prefix; override in config anytime):
- **Gemini** (Gemini 4 Neon / Carbon / Hydrogen, etc.): `512,000` tokens
- **Claude** (Claude Opus 5.5 / Sonnet 5.5, etc.): `840,000` tokens
- **Unrecognized models**: Percentage calculation is skipped while compaction and warning-signal alerts remain active (add custom model windows in `config.json`)

To configure custom model windows or adjust thresholds, create `config.json` in the plugin data directory (default `~/.gemini/antigravity/plugin_data/context-handoff/config.json`; CLI and IDE builds use `antigravity-cli` / `antigravity-ide`):

```json
{
  "context_windows": {
    "my-custom-model": 256000
  },
  "quality_check_tokens": 200000,
  "quality_check_steps": 60,
  "l1_ratio": 0.70,
  "l2_ratio": 0.80,
  "burst_l2_ratio": 0.85,
  "handoff_retention_days": 30
}
```

| Field | Purpose | Default & Rules |
| :--- | :--- | :--- |
| `context_windows` | Map of model name to context window size (positive integer tokens) | Case-insensitive exact or longest-prefix match |
| `quality_check_tokens` | One-shot quality check threshold by token count | Default `200000`; set to `0` or `null` to disable |
| `quality_check_steps` | One-shot quality check threshold by step count | Default `60` steps (requires `≥ 60K` tokens); set to `0` or `null` to disable |
| `l1_ratio` | L1 advisory threshold | Default `0.70`; all three ratios must satisfy `0 < l1_ratio < l2_ratio <= burst_l2_ratio <= 1.0`, otherwise defaults are used |
| `l2_ratio` | L2 urgent alert threshold | Default `0.80`; validated together with `l1_ratio` and `burst_l2_ratio` |
| `burst_l2_ratio` | Early alert threshold for sudden single-step growth | Default `0.85`; triggers when `used + max(recent_max_delta, pending_est)` reaches this ratio |
| `handoff_retention_days` | Automatic retention period (in days) for completed/abandoned handoff records and backup packets pruned on `SessionStart` | Default `30` days (active `DISPATCHED`/`VISIBLE`/`VERIFIED` transactions are never pruned); set to `0` or `null` to disable |

> If `AGY_CLI_AUTO_COMPACT_OVERRIDE` is set (integer, `K`/`M`, or `%`, where `%` scales the resolved model window and absolute values set the window directly), the plugin honors it directly without capping it to built-in defaults.

---

## Technical Reference

<details>
<summary><strong>Expand: Monitoring Signals, 8-Stage Protocol & Host Boundaries</strong></summary>

### Automatically Detected Signals
Background hooks register only on `SessionStart` and `PreInvocation` (never `Stop`, so turn completion is never slowed down) and incrementally read transcript telemetry using counts and short hashes without retaining conversation text to detect:
- `long_trajectory`: extended step count in a single session
- `tool_thrashing`: repeated failing attempts on the same tool or command
- `redundant_reads`: re-reading files already inspected earlier
- `output_noise_pressure`: repeated truncated large tool outputs adding context noise
- `rewind_churn`: frequent rollbacks and retries
- `soft_trim_loss`: older tool outputs trimmed from context
- `stale_exploration_phase`: transitioning from extensive read-only exploration into code edits
- `l1_degradation_l2`: escalates L1 (`≥ 70%`) combined with `≥ 1` signal directly to L2

In parallel, [rules/AGENTS.md](rules/AGENTS.md) remains silent on routine turns and prompts self-assessment only when genuine degradation occurs or after noisy exploration.

### Summary Validation & 8-Stage Protocol
1. **Assess**: Combines hook telemetry, compactions, and warning signals to determine handoff readiness.
2. **Checkpoint**: Waits until active edits, builds, or tests settle.
3. **Prepare & Validate**: Produces a structured **9-section** packet (supporting `--track-repo` nested subrepo fingerprints and `porcelain_sha256` untracked-file checks), scans for **15 secret patterns** and placeholders, and enforces `VERIFIED` vs. `UNVERIFIED` separation.
4. **Preflight & Dispatch**: Checks primary checkout or declared linked-worktree compatibility, creates `Handoff: <goal>`, and confirms visibility.
5. **Bounded Wait**: Pauses source execution for up to 60s without consuming model tokens.
6. **Atomic Handshake**: Destination replies in the user's language and runs one atomic `confirm` command to verify workspace, branch, diff, and permission parity.
7. **Close Source**: Evaluates all **4 safety gates** before setting `archived: true` and confirms via read-back.
8. **Usage**: Inspects a single transcript with `snapshot` or combines multiple specified transcripts with `usage` to report token totals.

> **Host Integration Note**: Automated conversation creation and source archival rely on the local Antigravity `ConversationService` endpoint and `brain/<id>/.system_generated/logs/` layout. When that interface is unavailable or restricted, the plugin falls back to outputting the validated summary for manual copy while leaving the source conversation untouched.

</details>

<details>
<summary><strong>Expand: CLI & Offline Diagnostics</strong></summary>

The skill invokes the CLI automatically, and it can also be run directly for troubleshooting or automation (10 subcommands total; run `--help` to view all):

```bash
PLUGIN_DIR="${HOME}/.gemini/config/plugins/context-handoff"
CLI="${PLUGIN_DIR}/skills/context-handoff/scripts/handoff_cli.py"

# Inspect current occupancy, compactions, and cumulative tokens for one transcript (read-only)
python3 "${CLI}" snapshot ~/.gemini/antigravity/brain/<conversation-id>/.system_generated/logs/transcript.jsonl

# Combine cumulative token usage across multiple specified transcripts
python3 "${CLI}" usage \
  ~/.gemini/antigravity/brain/<source-id>/.system_generated/logs/transcript.jsonl \
  ~/.gemini/antigravity/brain/<dest-id>/.system_generated/logs/transcript.jsonl

# Evaluate handoff readiness from persisted hook session state
python3 "${CLI}" assess --from-state --conversation-id <conversation-id>

# Inspect a handoff transaction's current status
python3 "${CLI}" status --handoff-id <handoff-id>
```

Run `agy plugin validate --strict .` from the repository root to validate a local clone.

</details>

<details>
<summary><strong>Expand: Project Structure</strong></summary>

```text
antigravity-context-handoff/
├── plugin.json                         # Antigravity plugin manifest
├── hooks.json                          # SessionStart & PreInvocation hook config
├── README.md                           # English documentation
├── README.zh-CN.md                     # Simplified Chinese documentation
├── LICENSE                             # MIT License
├── assets/
│   └── logo.svg                        # Plugin icon
├── hooks/
│   └── context_health.py               # Background incremental telemetry hook
├── rules/
│   └── AGENTS.md                       # Compact session-quality self-check rule
└── skills/context-handoff/
    ├── SKILL.md                        # Handoff orchestration protocol
    └── scripts/
        ├── handoff_core.py             # Shared constants, config & atomic JSON I/O
        ├── handoff_packet.py           # 9-section packet schema, validator & secret scanner
        ├── handoff_workspace.py        # Workspace, git & subrepo verification
        ├── handoff_evidence.py         # Read-only transcript usage ledger (snapshot / usage)
        ├── handoff_state.py            # Handoff state machine & 4 archival gates
        ├── conversation_bridge.py      # ConversationService client & silent waiter
        └── handoff_cli.py              # Unified CLI entrypoint (10 subcommands)
```

</details>

## License

Released under the [MIT License](LICENSE).
