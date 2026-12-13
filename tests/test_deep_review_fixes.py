"""Deterministic regression tests for deep review findings (High 1-3, Medium 4-7, Low 8-10)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "context-handoff" / "scripts"
for _p in (str(REPO_ROOT / "hooks"), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import context_health  # noqa: E402
import conversation_bridge  # noqa: E402
import handoff_cli  # noqa: E402
import handoff_core  # noqa: E402
import handoff_packet  # noqa: E402
import handoff_state  # noqa: E402


def _run_cli(
    argv: list[str],
    *,
    env_overrides: dict[str, str | None] | None = None,
) -> tuple[int, str, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    overrides: dict[str, str | None] = {
        "ANTIGRAVITY_CONVERSATION_ID": None,
        "ANTIGRAVITY_PROJECT_ID": None,
        "ANTIGRAVITY_APP_DATA_DIR": None,
        "ANTIGRAVITY_LS_ADDRESS": None,
        "ANTIGRAVITY_CSRF_TOKEN": None,
        "PLUGIN_DATA": None,
    }
    if env_overrides:
        overrides.update(env_overrides)
    saved: dict[str, str | None] = {}
    for k, v in overrides.items():
        saved[k] = os.environ.get(k)
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            code = handoff_cli.main(argv)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return code, out_buf.getvalue(), err_buf.getvalue()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True
    ).stdout.strip()


def _make_valid_packet(
    *,
    handoff_id: str = "hoff-dr-1",
    chain_id: str = "chain-dr",
    source_id: str = "src-dr",
    project_id: str = "proj-dr",
    cwd: str = "/tmp/repo",
    branch_head: str = "main @ abc1234",
    constraints_extra: str = "",
    goal_body: str | None = None,
) -> str:
    goal = goal_body if goal_body is not None else f"Verify deep review fix for {handoff_id}."
    extra_c = f"\n{constraints_extra}" if constraints_extra else ""
    return f"""# Context Handoff Packet

- Created: 2026-12-13T00:00:00Z
- Handoff ID: {handoff_id}
- Chain ID: {chain_id}
- Source conversation: {source_id}
- Source project: {project_id}

## Goal & Acceptance Criteria
{goal}

## Communication Preferences
- Reply language: English
- Locale or time zone: UTC

## Constraints
- Pure Python stdlib only.{extra_c}

## Workspace
- Path: {cwd}
- Kind: primary git checkout
- Compatibility: compatible
- Repo: repo
- Branch & HEAD: {branch_head}
- Working state: clean

## Verified
- VERIFIED — baseline checks executed.

## Unverified & Open
- UNVERIFIED — destination handshake pending.

## Discarded Approaches
- None so far.

## Next Action & Sentinel
- Run confirm with [--permissions-verified] after checking git status.

## Handoff State
- Source archival: not-authorized
- Trigger & usage: requested; savings_percent=null
"""


class TestDeepReviewFixes(unittest.TestCase):
    def test_high1_compact_truncated_fields_ignored_while_real_tool_truncation_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tr = Path(tmp) / "transcript.jsonl"
            # 1. Ten normal read_file results with compact transcript truncated_fields=["content"]
            #    must NOT trigger output_noise_pressure or escalate 72% L1 to L2.
            lines = [
                json.dumps(
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 368_000,  # ~71.9% of 512K (L1 band)
                        "cache_read_tokens": 0,
                        "output_tokens": 500,
                    }
                )
            ]
            for i in range(1, 11):
                lines.append(
                    json.dumps(
                        {
                            "step_index": i,
                            "type": "GENERIC",
                            "status": "DONE",
                            "content": f"Showing lines 1-200 of 200\nfile content preview {i}",
                            "truncated_fields": ["content"],
                        }
                    )
                )
            tr.write_text("\n".join(lines) + "\n", encoding="utf-8")

            state = context_health._default_state("2026-12-13T00:00:00Z")
            context_health._tail_transcript(tr, state)
            context_health._refresh_window_and_ratio(state, {})
            signals = context_health._recompute_auto_signals(state, invocation_num=2)
            self.assertNotIn(
                "output_noise_pressure",
                signals,
                "Compact transcript truncated_fields preview marker must NOT trigger output_noise_pressure",
            )
            level, reason = context_health._compute_level_and_reason(
                state, handoff_core.resolve_monitoring_thresholds(cfg={})
            )
            self.assertEqual((level, reason), (1, "ratio_l1"))

            # 2. Three REAL truncated tool outputs MUST trigger output_noise_pressure!
            real_trunc_lines = []
            for i in range(11, 14):
                real_trunc_lines.append(
                    json.dumps(
                        {
                            "step_index": i,
                            "type": "GENERIC",
                            "status": "DONE",
                            "content": (
                                "The tool's output was truncated due to being too long. "
                                "You can find the full output in a file at file:///tmp/out.txt\n"
                                "<truncated 20000 of 40000 bytes from the middle of the output>"
                            ),
                            "truncated_fields": ["content"],
                        }
                    )
                )
            with open(tr, "a", encoding="utf-8") as fh:
                fh.write("\n".join(real_trunc_lines) + "\n")

            context_health._tail_transcript(tr, state)
            signals2 = context_health._recompute_auto_signals(state, invocation_num=3)
            self.assertIn("output_noise_pressure", signals2)

    def test_high2_reconcile_uncertain_reads_metadata_tags_and_filters_server_side(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            head = _init_git_repo(repo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            c_p, o_p, e_p = _run_cli(
                [
                    "prepare",
                    "--cwd", str(repo),
                    "--workspace-root", str(repo),
                    "--handoff-id", "hoff-dr-h2",
                    "--chain-id", "chain-dr",
                    "--source-id", "src-dr",
                    "--project-id", "proj-dr",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_p, 0, e_p)
            pkt_path = Path(json.loads(o_p)["backup_packet_path"])
            pkt_path.write_text(
                _make_valid_packet(
                    handoff_id="hoff-dr-h2",
                    cwd=str(repo),
                    branch_head=f"main @ {head}",
                ),
                encoding="utf-8",
            )

            list_calls: list[dict[str, Any]] = []

            class _ProtoJsonClient:
                def __init__(self) -> None:
                    self.last_list_truncated = False
                    self.drop_create = True
                    self.convs: dict[str, dict[str, Any]] = {}

                def create_conversation(self, **kwargs: Any) -> dict[str, Any]:
                    # Real Antigravity protojson shape: NO top-level 'tags'; tags live in metadata.tags
                    cid = "dest-proto-1"
                    rec = {
                        "id": cid,
                        "annotations": {"title": kwargs["title"], "pinned": False, "archived": False},
                        "metadata": {
                            "projectId": kwargs.get("project_id") or "",
                            "tags": list(kwargs.get("tags") or []),
                        },
                        "state": {"runState": "RUN_STATE_IDLE"},
                    }
                    self.convs[cid] = rec
                    tr = app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
                    tr.parent.mkdir(parents=True, exist_ok=True)
                    tr.write_text('{"type":"USER_INPUT"}\n', encoding="utf-8")
                    if self.drop_create:
                        raise conversation_bridge.ConversationServiceError("timed out", uncertain=True)
                    return rec

                def list_conversations(
                    self,
                    *,
                    project_id: str | None = None,
                    include_archived: bool = False,
                    tags: list[str] | None = None,
                    page_size: int = 50,
                    max_pages: int = 10,
                ) -> list[dict[str, Any]]:
                    del include_archived, page_size, max_pages
                    list_calls.append({"project_id": project_id, "tags": tags})
                    items = list(self.convs.values())
                    if tags:
                        items = [
                            c for c in items
                            if all(t in (c.get("metadata", {}).get("tags") or []) for t in tags)
                        ]
                    return items

                def get_conversation(self, conversation_id: str, *, timeout_sec: float | None = None) -> dict[str, Any]:
                    del timeout_sec
                    return self.convs[conversation_id]

            client = _ProtoJsonClient()
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=client):
                c1, o1, _ = _run_cli(
                    [
                        "dispatch", "--handoff-id", "hoff-dr-h2",
                        "--cwd", str(repo), "--workspace-root", str(repo),
                        "--data-dir", str(data_dir), "--app-data-dir", str(app_dir),
                    ]
                )
                self.assertEqual(c1, 1)
                self.assertEqual(json.loads(o1)["block_reason"], "dispatch_uncertain")

                c2, o2, e2 = _run_cli(
                    [
                        "dispatch", "--handoff-id", "hoff-dr-h2",
                        "--cwd", str(repo), "--workspace-root", str(repo),
                        "--data-dir", str(data_dir), "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(c2, 0, f"Reconcile must match metadata.tags! out={o2} err={e2}")
            self.assertEqual(json.loads(o2)["destination_id"], "dest-proto-1")
            reconcile_calls = [c for c in list_calls if c.get("tags") == ["handoff:hoff-dr-h2"]]
            self.assertTrue(reconcile_calls, f"Reconcile must pass project_id & tags filter: {list_calls}")
            self.assertEqual(reconcile_calls[0]["project_id"], "proj-dr")

    def test_high3_hysteresis_blocks_same_turn_l2_spam_and_caps_one_notice_per_turn(self) -> None:
        data_dir = Path(tempfile.gettempdir()) / "dr-h3"
        # 1. Burst delta flapping (60K -> 20K -> 60K) within ONE user turn must NOT emit L2 twice!
        state = context_health._default_state("2026-12-13T00:00:00Z")
        state["model"] = "gemini-4-neon-high"
        state["context_window"] = 512_000
        state["last_context_tokens"] = 370_000  # 72.3% (L1 band)
        state["context_ratio"] = 370_000 / 512_000

        r1 = context_health._decide_notification(
            state, {}, is_new_turn=True, eff_delta=75_000, conv_id="c-h3", data_dir=data_dir
        )
        r2 = context_health._decide_notification(
            state, {}, is_new_turn=False, eff_delta=10_000, conv_id="c-h3", data_dir=data_dir
        )
        r3 = context_health._decide_notification(
            state, {}, is_new_turn=False, eff_delta=75_000, conv_id="c-h3", data_dir=data_dir
        )
        emitted = [bool(r1), bool(r2), bool(r3)]
        self.assertEqual(
            emitted,
            [True, False, False],
            f"Flapping L2->L1->L2 in same turn must NOT re-emit L2! got={emitted}",
        )

        # 2. Multiple QUALITY CHECK triggers in the same user turn must emit at most ONCE per turn
        #    and enforce cooldown across adjacent turns.
        st_qc = context_health._default_state("2026-12-13T00:00:00Z")
        st_qc["model"] = "gemini-4-neon-high"
        st_qc["context_window"] = 512_000
        st_qc["last_context_tokens"] = 210_000  # > 200K qc threshold, < L1
        st_qc["context_ratio"] = 210_000 / 512_000
        st_qc["auto_signals"] = ["long_trajectory"]
        st_qc["phase_transition_detected"] = True
        st_qc["planner_steps"] = 65

        q1 = context_health._decide_notification(
            st_qc, {}, is_new_turn=True, eff_delta=5_000, conv_id="c-qc", data_dir=data_dir
        )
        q2 = context_health._decide_notification(
            st_qc, {}, is_new_turn=False, eff_delta=5_000, conv_id="c-qc", data_dir=data_dir
        )
        q3 = context_health._decide_notification(
            st_qc, {}, is_new_turn=False, eff_delta=5_000, conv_id="c-qc", data_dir=data_dir
        )
        self.assertTrue(bool(q1), "First quality check in turn should fire")
        self.assertFalse(bool(q2), "Second quality check in same turn must be suppressed")
        self.assertFalse(bool(q3), "Third quality check in same turn must be suppressed")

    def test_medium4_artifact_directory_edits_do_not_trigger_stale_exploration_phase(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tr = root / "transcript.jsonl"
            art_dir = root / "app_data" / "brain" / "conv-m4"
            art_dir.mkdir(parents=True)

            events: list[dict[str, Any]] = []
            idx = 0
            # 26 workspace read calls growing context by 80K+ tokens
            for i in range(26):
                events.append(
                    {
                        "step_index": idx,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 50_000 + i * 3_500,
                        "cache_read_tokens": 0,
                        "output_tokens": 100,
                        "tool_calls": [{"name": "read_file", "args": {"Path": f"/workspace/src/f{i}.py"}}],
                    }
                )
                idx += 1
                events.append({"step_index": idx, "type": "GENERIC", "status": "DONE", "content": "ok"})
                idx += 1

            # Edit artifact task.md -> MUST NOT trigger phase_transition_detected or reset counters!
            events.append(
                {
                    "step_index": idx,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 145_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 100,
                    "tool_calls": [{"name": "edit_file", "args": {"Path": str(art_dir / "task.md")}}],
                }
            )
            tr.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

            state = context_health._default_state("2026-12-13T00:00:00Z")
            context_health._tail_transcript(tr, state, artifact_dir=str(art_dir), conv_id="conv-m4")
            self.assertFalse(
                state["phase_transition_detected"],
                "Editing artifact task.md must NOT trigger stale_exploration_phase",
            )
            self.assertGreaterEqual(state["exploration_read_calls"], 25)
            self.assertGreaterEqual(state["exploration_delta_tokens"], 80_000)

            # Now edit a real workspace file -> SHOULD trigger phase_transition_detected!
            with open(tr, "a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "step_index": idx + 1,
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "model": "gemini-4-neon-high",
                            "input_tokens": 81_000,
                            "cache_read_tokens": 0,
                            "output_tokens": 100,
                            "tool_calls": [{"name": "edit_file", "args": {"Path": "/workspace/src/real.py"}}],
                        }
                    )
                    + "\n"
                )
            context_health._tail_transcript(tr, state, artifact_dir=str(art_dir), conv_id="conv-m4")
            self.assertTrue(state["phase_transition_detected"])

    def test_medium5_validate_snapshot_usage_accept_data_dir_and_derives_app_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_root = root / "antigravity-ide"
            custom_data_dir = app_root / "plugin_data" / "context-handoff"
            pkt = root / "pkt.md"
            pkt.write_text(_make_valid_packet(), encoding="utf-8")
            tx = root / "brain" / "c-m5" / ".system_generated" / "logs" / "transcript.jsonl"
            tx.parent.mkdir(parents=True, exist_ok=True)
            tx.write_text(
                json.dumps(
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "timestamp": "2026-12-13T00:00:00Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1000,
                        "cache_read_tokens": 0,
                        "output_tokens": 200,
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            for argv in (
                ["validate", "--data-dir", str(custom_data_dir), str(pkt)],
                ["snapshot", "--data-dir", str(custom_data_dir), "--conversation-id", "c-m5", str(tx)],
                ["usage", "--data-dir", str(custom_data_dir), str(tx)],
            ):
                rc, out, err = _run_cli(argv)
                self.assertEqual(rc, 0, f"argv={argv} failed: out={out} err={err}")

            # Verify --data-dir matching <app>/plugin_data/<name> derives app_dir == <app>
            parser = handoff_cli._build_parser()
            args = parser.parse_args(["prepare", "--data-dir", str(custom_data_dir)])
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ANTIGRAVITY_APP_DATA_DIR", None)
                os.environ.pop("PLUGIN_DATA", None)
                d_dir, a_dir = handoff_cli._resolve_dirs(args, need_app=True)
            self.assertEqual(d_dir, custom_data_dir)
            self.assertEqual(a_dir, app_root)

    def test_medium6_secret_scanner_allows_quoted_env_var_and_backtick_code_refs(self) -> None:
        benign_lines = "\n".join(
            [
                '- Use `csrf_token="$ANTIGRAVITY_CSRF_TOKEN"` when calling local RPC.',
                "- `api_key`: `config.openai_api_key`",
                "- `access_token`: `session.access_token_value`",
                "- `csrf_token`: `ANTIGRAVITY_CSRF_TOKEN`",
            ]
        )
        res_ok = handoff_packet.validate_packet_text(_make_valid_packet(constraints_extra=benign_lines))
        self.assertTrue(res_ok["valid"], f"Benign env/code references falsely flagged: {res_ok['errors']}")

        # Real hardcoded secrets must STILL be rejected!
        res_bad1 = handoff_packet.validate_packet_text(
            _make_valid_packet(constraints_extra='- csrf_token="s3cr3t_live_token_987654321"')
        )
        self.assertFalse(res_bad1["valid"])
        res_bad2 = handoff_packet.validate_packet_text(
            _make_valid_packet(constraints_extra='- api_key="live_raw_secret_abcdef123456"')
        )
        self.assertFalse(res_bad2["valid"])

    def test_medium7_is_real_confirm_call_shlex_spaces_cli_var_and_reason_with_h(self) -> None:
        self.assertTrue(
            conversation_bridge._is_real_confirm_call(
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": (
                            "python3 '/Users/John Doe/.gemini/config/plugins/context-handoff/"
                            "skills/context-handoff/scripts/handoff_cli.py' confirm "
                            "--handoff-id hoff-1 --permissions-verified"
                        )
                    },
                }
            )
        )
        self.assertTrue(
            conversation_bridge._is_real_confirm_call(
                {
                    "name": "run_command",
                    "args": {"CommandLine": 'python3 "$CLI" confirm --handoff-id hoff-1 --permissions-verified'},
                }
            )
        )
        self.assertTrue(
            conversation_bridge._is_real_confirm_call(
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": (
                            "python3 /path/handoff_cli.py confirm --handoff-id hoff-1 "
                            "--status regression --reason 'cli -h output broke'"
                        )
                    },
                }
            )
        )
        self.assertFalse(
            conversation_bridge._is_real_confirm_call(
                {
                    "name": "run_command",
                    "args": {"CommandLine": "python3 /path/handoff_cli.py confirm --help"},
                }
            )
        )
        self.assertFalse(
            conversation_bridge._is_real_confirm_call(
                {
                    "name": "run_command",
                    "args": {"CommandLine": "echo 'handoff_cli.py confirm --handoff-id hoff-1'"},
                }
            )
        )

    def test_low8_archive_conversation_preserves_starred_tags_and_group_id(self) -> None:
        captured: list[tuple[str, dict[str, Any]]] = []
        client = conversation_bridge.ConversationClient(address="http://127.0.0.1:9999", csrf_token="t")

        def _fake_call(method: str, payload: dict[str, Any], *, timeout_sec: float | None = None) -> dict[str, Any]:
            del timeout_sec
            captured.append((method, payload))
            return {"conversation": {"id": payload["conversationId"], "annotations": payload["annotations"]}}

        with mock.patch.object(client, "_call", side_effect=_fake_call):
            client.archive_conversation(
                "conv-l8",
                preserve_annotations={
                    "title": "My Thread",
                    "pinned": False,
                    "starred": True,
                    "tags": ["important", "release"],
                    "conversationGroupId": "grp-42",
                    "unknownField": "ignored",
                },
            )
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][0], "UpdateConversation")
        sent_ann = captured[0][1]["annotations"]
        self.assertEqual(
            sent_ann,
            {
                "title": "My Thread",
                "pinned": False,
                "starred": True,
                "tags": ["important", "release"],
                "conversationGroupId": "grp-42",
                "archived": True,
            },
        )

    def test_low9_rewind_planner_steps_empty_fences_and_subrepo_confirm_missing_cwd(self) -> None:
        # 9a. Rewind rolls back planner_steps & dead _default_plugin_data_dir removed
        state = context_health._default_state("2026-12-13T00:00:00Z")
        state["planner_steps"] = 65
        state["last_step_index"] = 120
        context_health._apply_rewind(state, 4)
        self.assertLessEqual(state["planner_steps"], 4)
        self.assertFalse(hasattr(context_health, "_default_plugin_data_dir"))

        # 9b. Empty fenced code block alone does NOT satisfy non-empty section validation
        empty_fence_pkt = _make_valid_packet(goal_body="```\n```")
        res_ef = handoff_packet.validate_packet_text(empty_fence_pkt)
        self.assertFalse(res_ef["valid"], "Empty fenced code block must not bypass empty-section check")

        # 9c. Multi-repo parent root: confirm without --cwd from matched_root must NOT poison state to BLOCKED(regression)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent_ws = root / "container"
            parent_ws.mkdir()
            subrepo = parent_ws / "subrepo"
            _init_git_repo(subrepo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            c_p, o_p, e_p = _run_cli(
                [
                    "prepare",
                    "--cwd", str(subrepo),
                    "--workspace-root", str(parent_ws),
                    "--handoff-id", "hoff-l9-sub",
                    "--chain-id", "chain-l9",
                    "--source-id", "src-l9",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_p, 0, e_p)
            prep = json.loads(o_p)
            sp = handoff_core.handoff_state_path(data_dir, "hoff-l9-sub")
            handoff_state.record_dispatched(
                sp,
                destination_id="dest-l9",
                title="Handoff: sub",
                model=None,
                archival_authorized=False,
                workspace=prep["workspace"],
                backup_packet_path=prep["backup_packet_path"],
                source_id="src-l9",
                project_id=None,
                chain_id="chain-l9",
                handoff_id="hoff-l9-sub",
            )
            handoff_state.record_visibility(sp, visibility_verified=True, transcript_path="/tmp/tx", blockers=[])

            old_cwd = os.getcwd()
            try:
                os.chdir(str(parent_ws))
                c_cf, o_cf, e_cf = _run_cli(
                    [
                        "confirm",
                        "--handoff-id", "hoff-l9-sub",
                        "--permissions-verified",
                        "--data-dir", str(data_dir),
                    ],
                    env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-l9"},
                )
            finally:
                os.chdir(old_cwd)
            self.assertEqual(c_cf, 1)
            self.assertIn("--cwd", (e_cf + o_cf))
            st_after = handoff_core.read_json_safe(sp)
            self.assertEqual(
                st_after["lifecycle_state"],
                "VISIBLE",
                "Missing --cwd from parent root must NOT prematurely poison VISIBLE state to BLOCKED(regression)",
            )

    def test_low10_logo_svg_foreground_card_has_subtle_cross_theme_stroke(self) -> None:
        svg_text = (REPO_ROOT / "assets" / "logo.svg").read_text(encoding="utf-8")
        self.assertIn("stroke", svg_text.split(".dst-card", 1)[1].split("}", 1)[0])

    def test_followup_new1_early_non_capacity_alert_does_not_swallow_70pct_ratio_l1(self) -> None:
        data_dir = Path(tempfile.gettempdir()) / "dr-new1"
        # Case A: early 10% objective_degradation_l1 -> signals clear -> later crosses 72.3% ratio_l1
        st_a = context_health._default_state("2026-12-13T00:00:00Z")
        st_a["model"] = "gemini-4-neon-high"
        st_a["context_window"] = 512_000
        st_a["last_context_tokens"] = 52_000
        st_a["context_ratio"] = 52_000 / 512_000
        st_a["auto_signals"] = ["tool_thrashing", "long_trajectory"]

        r_early = context_health._decide_notification(
            st_a, {}, is_new_turn=True, eff_delta=5_000, conv_id="c-new1-a", data_dir=data_dir
        )
        self.assertTrue(r_early)
        self.assertIn("reason=objective_degradation_l1", r_early["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertFalse(st_a.get("ratio_l1_notified"))

        # Signals clear and occupancy climbs past 70%
        st_a["auto_signals"] = []
        st_a["last_context_tokens"] = 370_000  # 72.3%
        st_a["context_ratio"] = 370_000 / 512_000
        r_cap = context_health._decide_notification(
            st_a, {}, is_new_turn=True, eff_delta=5_000, conv_id="c-new1-a", data_dir=data_dir
        )
        self.assertTrue(r_cap, "70% capacity ratio_l1 must NOT be swallowed by early objective_degradation_l1")
        self.assertIn("reason=ratio_l1", r_cap["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertTrue(st_a.get("ratio_l1_notified"))

        # Subsequent turns in L1 band must NOT re-emit ratio_l1
        r_cap_dup = context_health._decide_notification(
            st_a, {}, is_new_turn=True, eff_delta=5_000, conv_id="c-new1-a", data_dir=data_dir
        )
        self.assertFalse(r_cap_dup, "ratio_l1 must fire only once")

        # Case B: early 25% transient burst_headroom_l2 -> later crosses 72.3% ratio_l1
        st_b = context_health._default_state("2026-12-13T00:00:00Z")
        st_b["model"] = "gemini-4-neon-high"
        st_b["context_window"] = 512_000
        st_b["last_context_tokens"] = 128_000  # 25%
        st_b["context_ratio"] = 128_000 / 512_000
        r_burst = context_health._decide_notification(
            st_b, {}, is_new_turn=True, eff_delta=310_000, conv_id="c-new1-b", data_dir=data_dir
        )
        self.assertTrue(r_burst)
        self.assertIn("reason=burst_headroom_l2", r_burst["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertFalse(st_b.get("ratio_l1_notified"))

        # Burst subsides, later grows to 72.3% ratio_l1
        st_b["last_context_tokens"] = 370_000
        st_b["context_ratio"] = 370_000 / 512_000
        r_cap_b = context_health._decide_notification(
            st_b, {}, is_new_turn=True, eff_delta=5_000, conv_id="c-new1-b", data_dir=data_dir
        )
        self.assertTrue(r_cap_b, "70% capacity ratio_l1 must NOT be swallowed by early low-occupancy burst_headroom_l2")
        self.assertIn("reason=ratio_l1", r_cap_b["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Case C: burst_headroom_l2 already at >=70% marks ratio_l1_notified so falling back to 72% does NOT re-emit
        st_c = context_health._default_state("2026-12-13T00:00:00Z")
        st_c["model"] = "gemini-4-neon-high"
        st_c["context_window"] = 512_000
        st_c["last_context_tokens"] = 370_000
        st_c["context_ratio"] = 370_000 / 512_000
        r_c1 = context_health._decide_notification(
            st_c, {}, is_new_turn=True, eff_delta=75_000, conv_id="c-new1-c", data_dir=data_dir
        )
        self.assertTrue(r_c1)
        self.assertTrue(st_c.get("ratio_l1_notified"))
        r_c2 = context_health._decide_notification(
            st_c, {}, is_new_turn=True, eff_delta=5_000, conv_id="c-new1-c", data_dir=data_dir
        )
        self.assertFalse(r_c2, "After L2 at >=70%, dropping to L1 on next turn must NOT emit ratio_l1")

    def test_followup_new2_confirm_call_allows_global_rpc_flags_and_subshell_parens(self) -> None:
        self.assertTrue(
            conversation_bridge._is_real_confirm_call(
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": (
                            "python3 /opt/handoff_cli.py --ls-address http://127.0.0.1:9999 "
                            "--csrf-token tok-123 confirm --handoff-id hoff-new2 --permissions-verified"
                        )
                    },
                }
            )
        )
        self.assertTrue(
            conversation_bridge._is_real_confirm_call(
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": "(python3 /opt/handoff_cli.py confirm --handoff-id hoff-new2 --permissions-verified)"
                    },
                }
            )
        )
        # Help inside subshell must still be rejected
        self.assertFalse(
            conversation_bridge._is_real_confirm_call(
                {
                    "name": "run_command",
                    "args": {"CommandLine": "(python3 /opt/handoff_cli.py confirm --help)"},
                }
            )
        )

    def test_followup_new3_apply_rewind_scales_planner_steps_proportionally(self) -> None:
        state = context_health._default_state("2026-12-13T00:00:00Z")
        state["last_step_index"] = 300
        state["planner_steps"] = 62
        context_health._apply_rewind(state, 120)
        self.assertEqual(state["planner_steps"], 25)

        # Edge: rewind to 0 yields 0
        state2 = context_health._default_state("2026-12-13T00:00:00Z")
        state2["last_step_index"] = 300
        state2["planner_steps"] = 62
        context_health._apply_rewind(state2, 0)
        self.assertEqual(state2["planner_steps"], 0)


if __name__ == "__main__":
    unittest.main()
