<p align="center">
  <img src="assets/logo.svg" width="88" height="88" alt="Antigravity Context Handoff logo" />
</p>

<h1 align="center">Antigravity Context Handoff</h1>

<p align="center">
  <strong>Monitor context usage in long Antigravity conversations and hand off work cleanly to a fresh session before quality degrades.</strong>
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

During long coding conversations, filling up the context window makes agents prone to forgetting constraints, re-reading files, repeating failed attempts, or losing important details after automatic compaction.

**Antigravity Context Handoff** is a zero-dependency native Antigravity plugin that monitors context usage and session quality in the background. When context runs low or quality declines, it notifies you and transfers your goal, verified progress, open items, and discarded approaches into a clean new conversation. The new session verifies workspace consistency before continuing, and the source conversation is archived rather than deleted.

## Installation

Requirements: [Antigravity](https://antigravity.google) (App, CLI, or IDE), Python 3.10+, and Linux / macOS (or WSL).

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

## Usage

Once installed and enabled, **daily usage requires no manual commands**.

### 1. Automatic Monitoring

The plugin silently tracks context occupancy and conversation quality, surfacing alerts only when action is warranted:

| Level | Trigger | Behavior |
| :--- | :--- | :--- |
| **Quality Check** | Context reaches `200,000` tokens, step count grows high, or early degradation signals appear (repeated retries, redundant reads, etc.) | Prompts the agent to evaluate session health before quality degrades further. |
| **L1 Advisory** | Context occupancy reaches `70%`, or multiple degradation signals appear together | Recommends handing off to a new conversation at the next safe checkpoint. |
| **L2 Urgent / Post-Compaction** | Occupancy reaches `80%`, projected next-step growth approaches `85%`, or automatic compaction has occurred | Strongly recommends an immediate handoff; after compaction, also instructs the agent to re-verify on-disk state rather than relying on compacted history. |

### 2. Manual Trigger

You can initiate a handoff or inspect token usage at any time via natural language, `/context-handoff`, or the built-in starter prompts:

- *"Assess current context pressure and decide whether to hand off"*
- *"Prepare and dispatch a verified context handoff to a fresh conversation"*
- *"Report honest token usage for this conversation"*

### 3. Handoff Flow

1. **Wait for a safe checkpoint**: Active file edits, builds, and tests are allowed to finish before starting a transfer.
2. **Build a structured summary**: Captures the goal, constraints, **verified results (`VERIFIED`)**, **unverified or open items (`UNVERIFIED`)**, and discarded approaches. Automatically blocks secrets and unresolved placeholders without copying the full prior conversation.
3. **Create and verify the new session**: Opens an unpinned `Handoff: <goal>` conversation on the same model. The destination session checks that the workspace directory, git branch, and modifications match before continuing.
4. **Safely archive the source session**: Only after the destination confirms parity is the original conversation archived (recoverable at any time, **never deleted**). If any verification fails, the source conversation remains intact.

## Key Guarantees

- **Archive only, never delete**: Source archival requires all 4 safety gates to pass with read-back confirmation.
- **Accurate token accounting**: Clearly distinguishes current context occupancy from cumulative token usage, without fabricating unproven token-savings percentages.
- **Lightweight and privacy-preserving**: Background monitoring tracks compact metrics without storing conversation text or file paths, and fails open so regular chat turns are never blocked.
- **Zero third-party dependencies**: Implemented entirely with the Python 3.10+ standard library.

## Configuration (Optional)

The plugin works out of the box and **requires no configuration** for typical use.

Built-in conservative pre-compaction context budgets (matched by longest model-name prefix; override in config if you prefer a larger window):
- **Gemini 4 Neon / Carbon / Hydrogen**: `512,000` tokens
- **Other Gemini / GPT-5 / GPT-6**: `256,000` tokens
- **Claude**: `200,000` tokens
- **Unknown models**: Compaction and degradation alerts only (no percentage calculation)

To configure a custom model window or adjust thresholds, create `config.json` in the plugin data directory (default `~/.gemini/antigravity/plugin_data/context-handoff/config.json`; CLI / IDE builds use their respective `antigravity-cli` / `antigravity-ide` data directory):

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

| Field | Purpose | Default & Notes |
| :--- | :--- | :--- |
| `context_windows` | Map of model name to window size (positive integer tokens) | Case-insensitive exact or longest-prefix match |
| `quality_check_tokens` | One-shot absolute-token quality check threshold | Default `200000`; set to `0` or `null` to disable |
| `quality_check_steps` | One-shot step-count quality check threshold | Default `60` steps (requires `≥ 60K` tokens); set to `0` or `null` to disable |
| `l1_ratio` | L1 advisory threshold | Default `0.70`; must satisfy `0 < l1_ratio < l2_ratio <= burst_l2_ratio <= 1.0` |
| `l2_ratio` | L2 urgent alert threshold | Default `0.80`; invalid values fall back to defaults |
| `burst_l2_ratio` | Early alert threshold for large upcoming outputs | Default `0.85`; triggers when `used + max(recent_max_delta, pending_est)` reaches this ratio (where `used` matches Antigravity UI: `input_tokens + cache_read_tokens + output_tokens`) |

> If `AGY_CLI_AUTO_COMPACT_OVERRIDE` is set (integer, `K`/`M`, or `%`), the plugin honors it directly without silently capping it to built-in defaults.

---

## Technical Reference

<details>
<summary><strong>Expand: Monitoring Signals, 8-Stage Protocol & Safety Guarantees</strong></summary>

### Objective Quality Signals
Lightweight `SessionStart` and `PreInvocation` hooks incrementally parse transcript telemetry using privacy-safe short hashes (no `Stop` hook, never blocks turn completion, always fails open) to detect:
- `long_trajectory`: extended step count in a single session
- `tool_thrashing`: repeated failing attempts on the same operation
- `redundant_reads`: repeatedly re-reading previously inspected files
- `output_noise_pressure`: large tool outputs creating context noise pressure
- `rewind_churn`: frequent rollbacks or repeated edits to the same target
- `soft_trim_loss`: older tool outputs trimmed from context
- `stale_exploration_phase`: transitioning from extensive read-only exploration to code edits
- `l1_degradation_l2`: escalates L1 (`≥ 70%`) combined with `≥ 1` objective signal directly to L2

A compact `rules/AGENTS.md` rule stays silent on routine turns and enables proactive self-assessment if genuine degradation occurs.

### Packet Validation & 8-Stage Protocol
1. **Assess**: Evaluates hook telemetry, compactions, and degradation signals.
2. **Checkpoint**: Waits until active edits, builds, or tests settle.
3. **Prepare & Validate**: Generates a validated **9-section** packet (supporting `--track-repo` nested subrepo fingerprints and `porcelain_sha256` untracked-file checks), scans for **15 secret patterns**, rejects placeholders, and enforces `VERIFIED` vs. `UNVERIFIED` separation.
4. **Preflight & Dispatch**: Checks primary checkout or declared linked-worktree compatibility, opens `Handoff: <goal>`, and confirms visibility.
5. **Bounded Wait**: Pauses source work for up to 60s using zero LLM tokens.
6. **Atomic Handshake**: Destination replies in the user's language and runs one atomic `confirm` command to verify workspace, HEAD, diff, and permission parity.
7. **Close Source**: Evaluates all **4 safety gates** before archiving (`archived: true`) with read-back verification.
8. **Honest Usage**: Reports per-conversation (`snapshot`) or cross-chain (`usage`) transcript totals; `savings_percent` remains `null` without a comparable control run.

> **Host Integration Note**: Automated conversation creation and source archival rely on the local Antigravity `ConversationService` endpoint and `brain/<id>/.system_generated/logs/` layout. When that interface is unavailable or restricted, the plugin falls back to outputting the validated packet for manual copy while leaving the source conversation untouched.

</details>

<details>
<summary><strong>Expand: CLI & Offline Diagnostics</strong></summary>

The skill invokes the CLI automatically, and it can also be run directly for troubleshooting, offline audits, or CI checks (10 deterministic subcommands total; run `--help` to view all):

```bash
PLUGIN_DIR="${HOME}/.gemini/config/plugins/context-handoff"
CLI="${PLUGIN_DIR}/skills/context-handoff/scripts/handoff_cli.py"

# Inspect real occupancy, compactions, and cumulative tokens for one transcript (read-only)
python3 "${CLI}" snapshot ~/.gemini/antigravity/brain/<conversation-id>/.system_generated/logs/transcript.jsonl

# Aggregate real cumulative token usage across multiple transcripts in a handoff chain
python3 "${CLI}" usage \
  ~/.gemini/antigravity/brain/<source-id>/.system_generated/logs/transcript.jsonl \
  ~/.gemini/antigravity/brain/<dest-id>/.system_generated/logs/transcript.jsonl

# Evaluate handoff readiness from persisted hook session state
python3 "${CLI}" assess --from-state --conversation-id <conversation-id>

# Inspect a handoff transaction's current state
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
│   └── context_health.py               # Fail-open incremental telemetry hook
├── rules/
│   └── AGENTS.md                       # Compact attention-drift self-check guard
└── skills/context-handoff/
    ├── SKILL.md                        # Handoff orchestration protocol
    └── scripts/
        ├── handoff_core.py             # Shared constants, config & atomic JSON I/O
        ├── handoff_packet.py           # 9-section packet schema, validator & secret scanner
        ├── handoff_workspace.py        # Workspace, git & subrepo fingerprinting
        ├── handoff_evidence.py         # Read-only transcript accounting (snapshot / usage)
        ├── handoff_state.py            # Transaction state machine & 4 safety gates
        ├── conversation_bridge.py      # ConversationService client & silent waiter
        └── handoff_cli.py              # Unified 10-subcommand CLI entrypoint
```

</details>

## License

Released under the [MIT License](LICENSE).
