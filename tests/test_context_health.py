from __future__ import annotations

import ast
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "context-handoff" / "scripts"
HOOKS_DIR = REPO_ROOT / "hooks"
HOOK_SCRIPT = HOOKS_DIR / "context_health.py"
CLI_SCRIPT = SCRIPTS_DIR / "handoff_cli.py"
HOOKS_JSON = REPO_ROOT / "hooks.json"

for _p in (str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import context_health  # noqa: E402
import handoff_core  # noqa: E402


def _run_hook(
    payload: dict | list | str,
    *,
    env_overrides: dict[str, str | None] | None = None,
    cwd: Path | None = None,
) -> tuple[int, dict, str, str]:
    stdin_text = payload if isinstance(payload, str) else json.dumps(payload)
    env = os.environ.copy()
    env.pop("AGY_CLI_AUTO_COMPACT_OVERRIDE", None)
    if env_overrides:
        for key, value in env_overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=stdin_text,
        text=True,
        capture_output=True,
        env=env,
        cwd=str(cwd or REPO_ROOT),
        check=False,
    )
    parsed = json.loads(proc.stdout.strip())
    return proc.returncode, parsed, proc.stdout, proc.stderr


def _append_jsonl(
    path: Path,
    entries: list[dict | str],
    *,
    trailing_newline: bool = True,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = [
        entry if isinstance(entry, str) else json.dumps(entry, ensure_ascii=False)
        for entry in entries
    ]
    chunk = "\n".join(rendered)
    if trailing_newline:
        chunk += "\n"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(chunk)


def _write_config(plugin_data: Path, data: dict) -> None:
    plugin_data.mkdir(parents=True, exist_ok=True)
    (plugin_data / "config.json").write_text(
        json.dumps(data, ensure_ascii=False),
        encoding="utf-8",
    )


def _expected_assess_cmd(conv_id: str, data_dir: Path | None = None) -> str:
    base = (
        f"python3 {shlex.quote(str(CLI_SCRIPT.resolve()))} assess "
        f"--from-state --conversation-id {shlex.quote(conv_id)}"
    )
    if data_dir is not None:
        base += f" --data-dir {shlex.quote(str(data_dir))}"
    return base


class TestContextHealthHook(unittest.TestCase):
    def test_zero_import_of_handoff_evidence_and_single_config_read(self) -> None:
        tree = ast.parse(HOOK_SCRIPT.read_text(encoding="utf-8"), filename=str(HOOK_SCRIPT))
        imported_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module.split(".", 1)[0])
        self.assertNotIn("handoff_evidence", imported_modules)
        self.assertIn("handoff_core", imported_modules)

        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            _write_config(
                plugin_data,
                {
                    "context_windows": {"custom-single-read": 100_000},
                    "quality_check_tokens": 50_000,
                    "l1_ratio": 0.70,
                    "l2_ratio": 0.80,
                    "burst_l2_ratio": 0.85,
                },
            )
            transcript = Path(tmp) / "transcript.jsonl"
            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-single-read",
                        "input_tokens": 55_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )
            real_load = handoff_core.load_plugin_config
            with (
                mock.patch.dict(os.environ, {"PLUGIN_DATA": str(plugin_data)}, clear=False),
                mock.patch.object(context_health, "load_plugin_config", wraps=real_load) as spy_ctx_load,
                mock.patch.object(handoff_core, "load_plugin_config", wraps=real_load) as spy_core_load,
            ):
                res_ss = context_health.process_hook_payload(
                    json.dumps(
                        {
                            "hookEventName": "SessionStart",
                            "conversationId": "conv-cfg-once",
                            "modelName": "custom-single-read",
                        }
                    )
                )
                self.assertEqual(res_ss, {})
                self.assertEqual(spy_ctx_load.call_count, 1)
                self.assertEqual(spy_core_load.call_count, 0)

                spy_ctx_load.reset_mock()
                spy_core_load.reset_mock()

                res_pre = context_health.process_hook_payload(
                    json.dumps(
                        {
                            "hookEventName": "PreInvocation",
                            "conversationId": "conv-cfg-once",
                            "transcriptPath": str(transcript),
                            "modelName": "custom-single-read",
                            "invocationNum": 0,
                            "lastUserInput": "turn 1",
                        }
                    )
                )
                self.assertIn("injectSteps", res_pre)
                self.assertEqual(spy_ctx_load.call_count, 1)
                self.assertEqual(spy_core_load.call_count, 0)

    def test_hooks_json_format_and_hook_script_executable(self) -> None:
        self.assertTrue(HOOKS_JSON.is_file(), "root hooks.json must exist")
        config = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
        self.assertIn("context-handoff-health", config)
        entry = config["context-handoff-health"]
        self.assertNotIn("Stop", entry)
        self.assertEqual(
            entry["SessionStart"],
            [
                {
                    "type": "command",
                    "command": "python3 ./hooks/context_health.py",
                    "timeout": 3,
                }
            ],
        )
        self.assertEqual(
            entry["PreInvocation"],
            [
                {
                    "type": "command",
                    "command": "python3 ./hooks/context_health.py",
                    "timeout": 5,
                }
            ],
        )
        self.assertTrue(HOOK_SCRIPT.is_file(), "hooks/context_health.py must exist")
        first_line = HOOK_SCRIPT.read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(first_line, "#!/usr/bin/env python3")
        self.assertTrue(os.access(HOOK_SCRIPT, os.X_OK), "hooks/context_health.py must be executable")

    def test_session_start_initializes_state_without_peak_and_prunes_30_day_stale_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            sessions_dir = plugin_data / "sessions"
            sessions_dir.mkdir(parents=True, exist_ok=True)

            now = datetime.now(timezone.utc)
            stale_ts = (now - timedelta(days=35)).isoformat().replace("+00:00", "Z")
            recent_ts = (now - timedelta(days=5)).isoformat().replace("+00:00", "Z")

            stale_file = sessions_dir / ("a" * 64 + ".json")
            stale_lock = sessions_dir / ("a" * 64 + ".json.lock")
            recent_file = sessions_dir / ("b" * 64 + ".json")
            stale_file.write_text(
                json.dumps({"schema_version": 1, "updated_at": stale_ts}),
                encoding="utf-8",
            )
            stale_lock.write_text("", encoding="utf-8")
            recent_file.write_text(
                json.dumps({"schema_version": 1, "updated_at": recent_ts}),
                encoding="utf-8",
            )

            conv_id = "conv-session-start-001"
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "SessionStart",
                    "conversationId": conv_id,
                    "modelName": "gemini-4-hydrogen-tiered-high",
                },
                env_overrides={"PLUGIN_DATA": str(plugin_data)},
            )
            self.assertEqual((rc, err, out), (0, "", {}))

            self.assertFalse(stale_file.exists(), "35-day-old stale file should be pruned")
            self.assertFalse(stale_lock.exists(), "35-day-old stale lock file should be pruned")
            self.assertTrue(recent_file.exists(), "5-day-old recent file must be kept")

            expected_state_path = handoff_core.session_state_path(plugin_data, conv_id)
            self.assertTrue(expected_state_path.is_file())
            state = json.loads(expected_state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["schema_version"], 2)
            self.assertEqual(state["byte_offset"], 0)
            self.assertEqual(state["compactions"], 0)
            self.assertEqual(state["last_level"], 0)
            self.assertEqual(state["turns_since_notice"], 0)
            self.assertEqual(state["model"], "gemini-4-hydrogen-tiered-high")
            self.assertNotIn("peak_context_tokens", state)
            self.assertIn("updated_at", state)

    def test_pre_invocation_incremental_tail_incomplete_line_and_no_peak_field(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            conv_id = "conv-tail-001"
            transcript = Path(tmp) / "transcript.jsonl"

            line1 = {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen",
                "input_tokens": 10_000,
                "cache_read_tokens": 5_000,
                "output_tokens": 100,
            }
            line2 = {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "model": "gemini-4-hydrogen",
                "input_tokens": 12_000,
                "cache_read_tokens": 8_000,
                "output_tokens": 120,
            }
            _append_jsonl(transcript, [line1, line2], trailing_newline=True)
            complete_offset = transcript.stat().st_size

            partial_line3 = '{"step_index": 3, "type": "PLANNER_RESPONSE", "input_tokens": 30'
            _append_jsonl(transcript, [partial_line3], trailing_newline=False)

            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "modelName": "gemini-4-hydrogen",
                    "invocationNum": 0,
                    "lastUserInput": "step one",
                },
                env_overrides={"PLUGIN_DATA": str(plugin_data)},
            )
            self.assertEqual((rc, err, out), (0, "", {}))

            state_path = handoff_core.session_state_path(plugin_data, conv_id)
            state1 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state1["byte_offset"], complete_offset)
            self.assertEqual(state1["last_step_index"], 2)
            self.assertEqual(state1["last_context_tokens"], 20_120)
            self.assertNotIn("peak_context_tokens", state1)

            _append_jsonl(
                transcript,
                ['000, "cache_read_tokens": 10000, "output_tokens": 50}'],
                trailing_newline=True,
            )
            full_size = transcript.stat().st_size

            rc2, out2, _, err2 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "modelName": "gemini-4-hydrogen",
                    "invocationNum": 0,
                    "lastUserInput": "step two",
                },
                env_overrides={"PLUGIN_DATA": str(plugin_data)},
            )
            self.assertEqual((rc2, err2, out2), (0, "", {}))

            state2 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state2["byte_offset"], full_size)
            self.assertEqual(state2["last_step_index"], 3)
            self.assertEqual(state2["last_context_tokens"], 40_050)
            self.assertNotIn("peak_context_tokens", state2)

    def test_pre_invocation_l1_l2_escalation_exact_runnable_cli_and_length_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            _write_config(plugin_data, {"context_windows": {"custom-model": 100_000}})
            conv_id = "conv-thresh-001"
            transcript = Path(tmp) / "transcript.jsonl"
            env = {"PLUGIN_DATA": str(plugin_data)}

            # 69,000 (69%) -> silent
            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 29_000,
                        "cache_read_tokens": 40_000,
                    }
                ],
            )
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "modelName": "custom-model",
                    "invocationNum": 0,
                    "lastUserInput": "turn 1",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err, out), (0, "", {}))

            # 72,000 (72%) -> L1 one-shot, plain systemMessage, no metadata
            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 32_000,
                        "cache_read_tokens": 40_000,
                    }
                ],
            )
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "modelName": "custom-model",
                    "invocationNum": 0,
                    "lastUserInput": "turn 2",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err), (0, ""))
            self.assertIn("injectSteps", out)
            sys_msg_obj = out["injectSteps"][0]["systemMessage"]
            self.assertEqual(set(sys_msg_obj.keys()), {"systemMessage"})
            self.assertTrue(
                sys_msg_obj["systemMessage"].startswith("CONTEXT HANDOFF HEALTH CHECK [L1]")
            )
            self.assertIn("reason=ratio_l1", sys_msg_obj["systemMessage"])
            self.assertIn("window_source=config_file", sys_msg_obj["systemMessage"])
            self.assertLessEqual(len(sys_msg_obj["systemMessage"]), 900)
            self.assertIn("72000", sys_msg_obj["systemMessage"].replace(",", ""))
            self.assertNotIn("metadata", sys_msg_obj)

            # Stay in L1 across 10 user turns -> stays silent
            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 34_000,
                        "cache_read_tokens": 40_000,
                    }
                ],
            )
            for idx in range(3, 13):
                rc, out, _, err = _run_hook(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": conv_id,
                        "transcriptPath": str(transcript),
                        "modelName": "custom-model",
                        "invocationNum": 0,
                        "lastUserInput": f"turn {idx}",
                    },
                    env_overrides=env,
                )
                self.assertEqual((rc, err, out), (0, "", {}))

            # 81,000 (81%) -> L2 with exact runnable abs CLI path + --conversation-id
            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 4,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 41_000,
                        "cache_read_tokens": 40_000,
                    }
                ],
            )
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "modelName": "custom-model",
                    "invocationNum": 0,
                    "lastUserInput": "turn 14",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err), (0, ""))
            l2_obj = out["injectSteps"][0]["systemMessage"]
            self.assertEqual(set(l2_obj.keys()), {"systemMessage"})
            self.assertTrue(
                l2_obj["systemMessage"].startswith("CONTEXT HANDOFF HEALTH CHECK [L2]")
            )
            self.assertIn("reason=ratio_l2", l2_obj["systemMessage"])
            self.assertIn(_expected_assess_cmd(conv_id, plugin_data), l2_obj["systemMessage"])
            self.assertLessEqual(len(l2_obj["systemMessage"]), 900)
            self.assertNotIn("metadata", l2_obj)
            self.assertIn("ACTION:", l2_obj["systemMessage"])

            # Verify truncation guard caps message at <= 900 chars even with huge conversation_id
            huge_conv = "conv-" + ("x" * 1000)
            rc_big, out_big, _, err_big = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": huge_conv,
                    "transcriptPath": str(transcript),
                    "modelName": "custom-model",
                    "invocationNum": 0,
                    "lastUserInput": "huge conv",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_big, err_big), (0, ""))
            big_msg = out_big["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertLessEqual(len(big_msg), 900)
            self.assertTrue(big_msg.endswith("..."))

    def test_burst_headroom_l2_and_custom_config_thresholds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            _write_config(plugin_data, {"context_windows": {"custom-model": 100_000}})
            conv_id = "conv-burst-001"
            transcript = Path(tmp) / "transcript.jsonl"
            env = {"PLUGIN_DATA": str(plugin_data)}

            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 52_000,
                        "cache_read_tokens": 0,
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 72_000,
                        "cache_read_tokens": 0,
                    },
                ],
            )
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "modelName": "custom-model",
                    "invocationNum": 0,
                    "lastUserInput": "burst turn",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err), (0, ""))
            l2_obj = out["injectSteps"][0]["systemMessage"]
            self.assertIn("[L2]", l2_obj["systemMessage"])
            self.assertIn("reason=burst_headroom_l2", l2_obj["systemMessage"])
            self.assertIn("recent_max_delta=20000", l2_obj["systemMessage"])
            self.assertIn(_expected_assess_cmd(conv_id, plugin_data), l2_obj["systemMessage"])
            self.assertNotIn("metadata", l2_obj)

            # Custom config.json thresholds override defaults
            _write_config(
                plugin_data,
                {
                    "context_windows": {"custom-model": 100_000},
                    "l1_ratio": 0.50,
                    "l2_ratio": 0.60,
                    "burst_l2_ratio": 0.65,
                },
            )
            transcript2 = Path(tmp) / "transcript2.jsonl"
            _append_jsonl(
                transcript2,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 52_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )
            rc2, out2, _, err2 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-custom-cfg",
                    "transcriptPath": str(transcript2),
                    "modelName": "custom-model",
                    "invocationNum": 0,
                    "lastUserInput": "cfg turn",
                },
                env_overrides=env,
            )
            self.assertEqual((rc2, err2), (0, ""))
            self.assertIn("[L1]", out2["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_compaction_escalation_1st_and_subsequent_loss_immediate_l2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            conv_id = "conv-compact-001"
            transcript = Path(tmp) / "transcript.jsonl"
            env = {"PLUGIN_DATA": str(plugin_data)}

            def _send_tokens(step: int, tokens: int, turn: str) -> dict:
                _append_jsonl(
                    transcript,
                    [
                        {
                            "step_index": step,
                            "type": "PLANNER_RESPONSE",
                            "model": "unknown-model-x",
                            "input_tokens": tokens,
                            "cache_read_tokens": 0,
                        }
                    ],
                )
                rc, out, _, err = _run_hook(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": conv_id,
                        "transcriptPath": str(transcript),
                        "modelName": "unknown-model-x",
                        "invocationNum": 0,
                        "lastUserInput": turn,
                    },
                    env_overrides=env,
                )
                self.assertEqual((rc, err), (0, ""))
                return out

            self.assertEqual(_send_tokens(1, 80_000, "t1"), {})

            # 1st compaction drop -> immediate L2 stop-loss with runnable CLI + UNVERIFIED note
            out1 = _send_tokens(2, 30_000, "t2")
            msg1 = out1["injectSteps"][0]["systemMessage"]
            self.assertIn("[L2]", msg1["systemMessage"])
            self.assertIn("reason=compaction_loss", msg1["systemMessage"])
            self.assertIn("UNVERIFIED", msg1["systemMessage"])
            self.assertIn(_expected_assess_cmd(conv_id, plugin_data), msg1["systemMessage"])
            self.assertNotIn("metadata", msg1)
            self.assertLessEqual(len(msg1["systemMessage"]), 900)

            # Non-compaction turn stays throttled (silent)
            self.assertEqual(_send_tokens(3, 80_000, "t3"), {})

            # 2nd compaction drop -> immediate L2 re-alert
            out2 = _send_tokens(4, 30_000, "t4")
            self.assertIn("compactions=2", out2["injectSteps"][0]["systemMessage"]["systemMessage"])
            self.assertNotIn("metadata", out2["injectSteps"][0]["systemMessage"])

            state = json.loads(
                handoff_core.session_state_path(plugin_data, conv_id).read_text(encoding="utf-8")
            )
            self.assertEqual(state["compactions"], 2)
            self.assertEqual(state["last_level"], 2)
            self.assertEqual(state["last_trigger_reason"], "compaction_loss")
            self.assertEqual(state["window_source"], "unknown")
            self.assertIsNone(state["context_window"])
            self.assertIsNone(state["context_ratio"])
            self.assertNotIn("peak_context_tokens", state)

    def test_8_turn_throttle_ignores_0_indexed_tool_continuations_and_counts_repeated_prompts(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            _write_config(plugin_data, {"context_windows": {"custom-model": 100_000}})
            conv_id = "conv-throttle-001"
            transcript = Path(tmp) / "transcript.jsonl"
            env = {"PLUGIN_DATA": str(plugin_data)}
            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 30_000,
                        "cache_read_tokens": 0,
                    },
                    {
                        "step_index": 2,
                        "type": "CHECKPOINT",
                        "status": "DONE",
                    },
                ],
            )

            # Turn 0 triggers post-compaction low-occupancy L2 (8-turn cadence)
            rc, out0, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "modelName": "custom-model",
                    "invocationNum": 0,
                    "lastUserInput": "continue",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err), (0, ""))
            self.assertIn("injectSteps", out0)

            # Multi-tool continuations (invocationNum 1..6), some omitting lastUserInput -> silent, hash preserved
            for inv, include_input in [(1, True), (2, False), (3, True), (4, False), (5, True), (6, True)]:
                payload: dict[str, object] = {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "modelName": "custom-model",
                    "invocationNum": inv,
                }
                if include_input:
                    payload["lastUserInput"] = "continue"
                rc_step, out_step, _, err_step = _run_hook(payload, env_overrides=env)
                self.assertEqual((rc_step, err_step, out_step), (0, "", {}))

            state_mid = json.loads(
                handoff_core.session_state_path(plugin_data, conv_id).read_text(encoding="utf-8")
            )
            self.assertEqual(state_mid["turns_since_notice"], 0)
            self.assertEqual(
                state_mid["last_user_input_hash"],
                handoff_core.sha256_text("continue"),
            )

            # Repeated identical "continue" prompts with 0-indexed invocationNum=0 count turns; fires on 8 and 16
            for turn_idx in range(1, 17):
                rc_t, out_t, _, err_t = _run_hook(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": conv_id,
                        "transcriptPath": str(transcript),
                        "modelName": "custom-model",
                        "invocationNum": 0,
                        "lastUserInput": "continue",
                    },
                    env_overrides=env,
                )
                self.assertEqual((rc_t, err_t), (0, ""))
                if turn_idx in (8, 16):
                    self.assertIn("injectSteps", out_t, f"Expected reminder on turn {turn_idx}")
                else:
                    self.assertEqual(out_t, {}, f"Expected silence on turn {turn_idx}")

    def test_l2_high_pressure_fast_3_turn_cadence_and_5pct_ratio_jump(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            _write_config(plugin_data, {"context_windows": {"custom-model": 100_000}})
            transcript = Path(tmp) / "transcript.jsonl"
            conv_id = "conv-l2-fast-001"
            env = {"PLUGIN_DATA": str(plugin_data)}
            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 80_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )

            rc0, out0, _, err0 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "modelName": "custom-model",
                    "invocationNum": 0,
                    "lastUserInput": "t0",
                },
                env_overrides=env,
            )
            self.assertEqual((rc0, err0), (0, ""))
            self.assertIn("injectSteps", out0)

            for idx in (1, 2):
                for inv in (0, 1):
                    rc_s, out_s, _, err_s = _run_hook(
                        {
                            "hookEventName": "PreInvocation",
                            "conversationId": conv_id,
                            "transcriptPath": str(transcript),
                            "modelName": "custom-model",
                            "invocationNum": inv,
                            "lastUserInput": f"t{idx}",
                        },
                        env_overrides=env,
                    )
                    self.assertEqual((rc_s, err_s, out_s), (0, "", {}))

            rc3, out3, _, err3 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "modelName": "custom-model",
                    "invocationNum": 0,
                    "lastUserInput": "t3",
                },
                env_overrides=env,
            )
            self.assertEqual((rc3, err3), (0, ""))
            self.assertIn("injectSteps", out3)

            # +5% ratio jump immediately penetrates 3-turn cadence
            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 85_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )
            rc4, out4, _, err4 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "modelName": "custom-model",
                    "invocationNum": 0,
                    "lastUserInput": "t4",
                },
                env_overrides=env,
            )
            self.assertEqual((rc4, err4), (0, ""))
            self.assertIn("85.0%", out4["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_checkpoint_dedup_across_invocations_and_ignores_cancelled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            transcript = Path(tmp) / "transcript.jsonl"
            conv_id = "conv-ckpt-dedup-001"
            env = {"PLUGIN_DATA": str(plugin_data)}
            state_path = handoff_core.session_state_path(plugin_data, conv_id)

            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 10_000,
                        "cache_read_tokens": 150_000,
                    },
                    {"step_index": 2, "type": "CHECKPOINT", "status": "DONE"},
                    {"step_index": 3, "type": "CHECKPOINT", "status": "CANCELLED"},
                ],
            )
            rc1, out1, _, err1 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "invocationNum": 0,
                    "lastUserInput": "turn 1",
                },
                env_overrides=env,
            )
            self.assertEqual((rc1, err1), (0, ""))
            self.assertIn("injectSteps", out1)
            s1 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(s1["compactions"], 1)
            self.assertTrue(s1["pending_explicit_compaction"])

            # Post-compaction drop arrives in next invocation -> must NOT double-count
            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 4,
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 5_000,
                        "cache_read_tokens": 25_000,
                    }
                ],
            )
            rc2, out2, _, err2 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "invocationNum": 1,
                    "lastUserInput": "turn 2",
                },
                env_overrides=env,
            )
            self.assertEqual((rc2, err2, out2), (0, "", {}))
            s2 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(s2["compactions"], 1)
            self.assertFalse(s2["pending_explicit_compaction"])
            self.assertEqual(s2["last_context_tokens"], 30_000)

    def test_quality_check_200k_one_shot_exact_cli_cmd_and_256k_no_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            plugin_data.mkdir(parents=True, exist_ok=True)
            env = {
                "PLUGIN_DATA": str(plugin_data),
                "AGY_CLI_AUTO_COMPACT_OVERRIDE": None,
            }

            # 1. 512K model: silent at 195K -> one-shot quality check at 205K -> silent at 260K -> L1 at 360K
            conv_512 = "conv-qc-512k"
            t512 = Path(tmp) / "t512.jsonl"
            _append_jsonl(
                t512,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 195_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_512,
                    "transcriptPath": str(t512),
                    "modelName": "gemini-4-neon-high",
                    "invocationNum": 0,
                    "lastUserInput": "t1",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err, out), (0, "", {}))

            _append_jsonl(
                t512,
                [
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 205_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_512,
                    "transcriptPath": str(t512),
                    "modelName": "gemini-4-neon-high",
                    "invocationNum": 0,
                    "lastUserInput": "t2",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err), (0, ""))
            qc_obj = out["injectSteps"][0]["systemMessage"]
            self.assertEqual(set(qc_obj.keys()), {"systemMessage"})
            self.assertTrue(qc_obj["systemMessage"].startswith("CONTEXT HANDOFF QUALITY CHECK"))
            self.assertIn("reason=quality_check_tokens", qc_obj["systemMessage"])
            self.assertIn(
                f"`{_expected_assess_cmd(conv_512, plugin_data)} --degradation-signals <n>`",
                qc_obj["systemMessage"],
            )
            self.assertNotIn("metadata", qc_obj)
            self.assertLessEqual(len(qc_obj["systemMessage"]), 900)

            # Still below 70% at 260K -> stays silent (one-shot only)
            _append_jsonl(
                t512,
                [
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 260_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_512,
                    "transcriptPath": str(t512),
                    "modelName": "gemini-4-neon-high",
                    "invocationNum": 0,
                    "lastUserInput": "t3",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err, out), (0, "", {}))

            # Crossing 70% gently (360K, small delta) -> L1
            _append_jsonl(
                t512,
                [
                    {"step_index": 4, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 290_000, "cache_read_tokens": 0},
                    {"step_index": 5, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 310_000, "cache_read_tokens": 0},
                    {"step_index": 6, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 330_000, "cache_read_tokens": 0},
                    {"step_index": 7, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 345_000, "cache_read_tokens": 0},
                    {"step_index": 8, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 360_000, "cache_read_tokens": 0},
                ],
            )
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_512,
                    "transcriptPath": str(t512),
                    "modelName": "gemini-4-neon-high",
                    "invocationNum": 0,
                    "lastUserInput": "t4",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err), (0, ""))
            self.assertTrue(
                out["injectSteps"][0]["systemMessage"]["systemMessage"].startswith(
                    "CONTEXT HANDOFF HEALTH CHECK [L1]"
                )
            )

            # 2. 200K custom model hits L1 at 145K (72.5%) first -> never emits separate quality check
            _write_config(plugin_data, {"context_windows": {"small-200k": 200_000}})
            conv_200 = "conv-qc-200k"
            t200 = Path(tmp) / "t200.jsonl"
            _append_jsonl(
                t200,
                [{"step_index": 1, "type": "PLANNER_RESPONSE", "model": "small-200k", "input_tokens": 145_000, "cache_read_tokens": 0}],
            )
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_200,
                    "transcriptPath": str(t200),
                    "modelName": "small-200k",
                    "invocationNum": 0,
                    "lastUserInput": "c1",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err), (0, ""))
            self.assertTrue(
                out["injectSteps"][0]["systemMessage"]["systemMessage"].startswith(
                    "CONTEXT HANDOFF HEALTH CHECK [L1]"
                )
            )
            s200 = json.loads(
                handoff_core.session_state_path(plugin_data, conv_200).read_text(encoding="utf-8")
            )
            self.assertTrue(s200["quality_check_emitted"])

            # 3. Disabled via config.json (null) -> silent at 250K on 512K model
            _write_config(plugin_data, {"quality_check_tokens": None})
            t_off = Path(tmp) / "toff.jsonl"
            _append_jsonl(
                t_off,
                [{"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high", "input_tokens": 250_000, "cache_read_tokens": 0}],
            )
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-qc-off",
                    "transcriptPath": str(t_off),
                    "modelName": "gemini-4-neon-high",
                    "invocationNum": 0,
                    "lastUserInput": "off",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err, out), (0, "", {}))

    def test_zero_prose_and_path_leakage_in_state_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            conv_id = "conv-secret-leak-check-001"
            transcript = Path(tmp) / "transcript.jsonl"
            secret_prompt = "TOP_SECRET_USER_INPUT_PHRASE_9911"
            secret_cwd = "/private/secret/cwd/path/alpha"
            secret_ws = "/private/secret/workspace/beta"
            secret_transcript_prose = "CONFIDENTIAL_TRANSCRIPT_BODY_8822"

            _append_jsonl(
                transcript,
                [
                    {"step_index": 1, "type": "USER_INPUT", "content": secret_transcript_prose},
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-hydrogen",
                        "input_tokens": 5_000,
                        "cache_read_tokens": 5_000,
                    },
                ],
            )

            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "modelName": "gemini-4-hydrogen",
                    "invocationNum": 0,
                    "lastUserInput": secret_prompt,
                    "cwd": secret_cwd,
                    "workspacePaths": [secret_ws],
                },
                env_overrides={"PLUGIN_DATA": str(plugin_data)},
            )
            self.assertEqual((rc, err, out), (0, "", {}))

            expected_name = f"{handoff_core.sha256_text(conv_id)}.json"
            sessions_dir = plugin_data / "sessions"
            json_files = list(sessions_dir.glob("*.json"))
            self.assertEqual([p.name for p in json_files], [expected_name])

            for p in sessions_dir.iterdir():
                if p.is_file():
                    raw = p.read_text(encoding="utf-8")
                    self.assertNotIn(secret_prompt, raw)
                    self.assertNotIn(secret_cwd, raw)
                    self.assertNotIn(secret_ws, raw)
                    self.assertNotIn(secret_transcript_prose, raw)
                    self.assertNotIn(conv_id, raw)

    def test_fail_open_on_bad_json_non_dict_corrupt_state_missing_plugin_data_and_readonly_dir(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            fake_home = Path(tmp) / "home"
            fake_home.mkdir(parents=True, exist_ok=True)

            # 1. Invalid stdin JSON
            rc, out, _, err = _run_hook("{not-valid-json", env_overrides={"PLUGIN_DATA": str(plugin_data)})
            self.assertEqual((rc, err, out), (0, "", {}))

            # 2. Non-dict JSON
            rc, out, _, err = _run_hook([], env_overrides={"PLUGIN_DATA": str(plugin_data)})
            self.assertEqual((rc, err, out), (0, "", {}))

            # 3. Unknown event name & missing conversationId
            rc, out, _, err = _run_hook(
                {"hookEventName": "Stop", "conversationId": "c-stop"},
                env_overrides={"PLUGIN_DATA": str(plugin_data)},
            )
            self.assertEqual((rc, err, out), (0, "", {}))
            rc, out, _, err = _run_hook(
                {"hookEventName": "PreInvocation"},
                env_overrides={"PLUGIN_DATA": str(plugin_data)},
            )
            self.assertEqual((rc, err, out), (0, "", {}))

            # 4. Corrupt state file on disk recovers cleanly
            conv_id = "conv-corrupt-001"
            state_path = handoff_core.session_state_path(plugin_data, conv_id)
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text("{corrupt state json", encoding="utf-8")
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "lastUserInput": "hello",
                },
                env_overrides={"PLUGIN_DATA": str(plugin_data)},
            )
            self.assertEqual((rc, err, out), (0, "", {}))
            recovered = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(recovered["schema_version"], 2)

            # 5. Missing PLUGIN_DATA falls back cleanly
            rc, out, _, err = _run_hook(
                {"hookEventName": "PreInvocation", "conversationId": "conv-no-plugin-data", "invocationNum": 0},
                env_overrides={"PLUGIN_DATA": None, "ANTIGRAVITY_APP_DATA_DIR": None, "HOME": str(fake_home)},
            )
            self.assertEqual((rc, err, out), (0, "", {}))

            # 6. Read-only PLUGIN_DATA directory (chmod 0500) fails open
            ro_dir = Path(tmp) / "readonly_plugin_data"
            ro_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(ro_dir, 0o500)
            try:
                rc, out, _, err = _run_hook(
                    {"hookEventName": "PreInvocation", "conversationId": "conv-readonly-001", "invocationNum": 0},
                    env_overrides={"PLUGIN_DATA": str(ro_dir)},
                )
                self.assertEqual((rc, err, out), (0, "", {}))
            finally:
                os.chmod(ro_dir, 0o700)

    def test_session_isolation_cwd_independence_and_truncation_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            _write_config(plugin_data, {"context_windows": {"m": 100_000}})
            transcript_a = Path(tmp) / "a.jsonl"
            transcript_b = Path(tmp) / "b.jsonl"
            env = {"PLUGIN_DATA": str(plugin_data)}

            # Include unescaped U+2028/U+2029 inside JSON string
            transcript_a.write_text(
                '{"step_index": 1, "type": "PLANNER_RESPONSE", "model": "m", '
                '"content": "sep\u2028and\u2029ok", "input_tokens": 90000, "cache_read_tokens": 0}\n',
                encoding="utf-8",
            )
            _append_jsonl(
                transcript_b,
                [{"step_index": 1, "type": "PLANNER_RESPONSE", "model": "m", "input_tokens": 10_000, "cache_read_tokens": 0}],
            )

            # Run from /tmp (cwd outside repo root)
            rc_a, out_a, _, err_a = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-iso-a",
                    "transcriptPath": str(transcript_a),
                    "modelName": "m",
                    "invocationNum": 0,
                    "lastUserInput": "a1",
                },
                env_overrides=env,
                cwd=Path(tmp),
            )
            rc_b, out_b, _, err_b = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-iso-b",
                    "transcriptPath": str(transcript_b),
                    "modelName": "m",
                    "invocationNum": 0,
                    "lastUserInput": "b1",
                },
                env_overrides=env,
                cwd=Path(tmp),
            )
            self.assertEqual((rc_a, err_a), (0, ""))
            self.assertEqual((rc_b, err_b), (0, ""))
            self.assertIn("injectSteps", out_a)
            self.assertEqual(out_b, {})

            # Truncate transcript_b to 0 bytes -> byte_offset resets to 0
            transcript_b.write_text("", encoding="utf-8")
            rc_b0, out_b0, _, err_b0 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-iso-b",
                    "transcriptPath": str(transcript_b),
                    "invocationNum": 1,
                },
                env_overrides=env,
            )
            self.assertEqual((rc_b0, err_b0, out_b0), (0, "", {}))
            state_b0 = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-iso-b").read_text(encoding="utf-8")
            )
            self.assertEqual(state_b0["byte_offset"], 0)
            self.assertIsNone(state_b0["last_step_index"])

            # Refill and verify reading from byte 0
            _append_jsonl(
                transcript_b,
                [{"step_index": 1, "type": "PLANNER_RESPONSE", "model": "m", "input_tokens": 7_000, "cache_read_tokens": 0}],
            )
            rc_b1, out_b1, _, err_b1 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-iso-b",
                    "transcriptPath": str(transcript_b),
                    "invocationNum": 2,
                },
                env_overrides=env,
            )
            self.assertEqual((rc_b1, err_b1, out_b1), (0, "", {}))
            state_b1 = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-iso-b").read_text(encoding="utf-8")
            )
            self.assertEqual(state_b1["byte_offset"], transcript_b.stat().st_size)
            self.assertEqual(state_b1["last_step_index"], 1)
            self.assertEqual(state_b1["last_context_tokens"], 7_000)

    def test_pack_a_hook_rewind_nocache_truncation_1step_lag_and_post_compaction_burst(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            _write_config(
                plugin_data,
                {"context_windows": {"m-100k": 100_000, "m-500k": 500_000}},
            )
            env = {"PLUGIN_DATA": str(plugin_data)}

            # 1. Revert/Rewind: Hook must track rewound branch and NOT miscount drop as compaction
            tr_rw = Path(tmp) / "rewind.jsonl"
            _append_jsonl(
                tr_rw,
                [
                    {
                        "step_index": 240,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 30_000,
                        "cache_read_tokens": 120_000,
                    }
                ],
            )
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-rw-1",
                    "transcriptPath": str(tr_rw),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "turn 1",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err, out), (0, "", {}))

            _append_jsonl(
                tr_rw,
                [
                    {"step_index": 200, "type": "USER_INPUT", "content": "rewound"},
                    {
                        "step_index": 201,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 10_000,
                        "cache_read_tokens": 50_000,
                    },
                ],
            )
            rc2, out2, _, err2 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-rw-1",
                    "transcriptPath": str(tr_rw),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "rewound",
                },
                env_overrides=env,
            )
            self.assertEqual((rc2, err2, out2), (0, "", {}))
            s_rw = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-rw-1").read_text(encoding="utf-8")
            )
            self.assertEqual(s_rw["last_step_index"], 201)
            self.assertEqual(s_rw["last_context_tokens"], 60_000)
            self.assertEqual(s_rw["compactions"], 0)

            # 2. Missing cache_read_tokens falls back to 0 instead of blinding monitoring
            tr_nc = Path(tmp) / "nocache.jsonl"
            _append_jsonl(
                tr_nc,
                [{"step_index": 1, "type": "PLANNER_RESPONSE", "model": "m-100k", "input_tokens": 72_000}],
            )
            rc_nc, out_nc, _, err_nc = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-nc-1",
                    "transcriptPath": str(tr_nc),
                    "modelName": "m-100k",
                    "invocationNum": 0,
                    "lastUserInput": "hi",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_nc, err_nc), (0, ""))
            msg_nc = out_nc["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[L1]", msg_nc)
            self.assertIn("model=m-100k", msg_nc)
            s_nc = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-nc-1").read_text(encoding="utf-8")
            )
            self.assertEqual(s_nc["last_context_tokens"], 72_000)
            self.assertTrue(s_nc["cache_field_missing"])

            # 3. Truncation resets compactions (no double-counting on rewrite)
            tr_tr = Path(tmp) / "trunc.jsonl"
            _append_jsonl(
                tr_tr,
                [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "m-100k", "input_tokens": 60_000, "cache_read_tokens": 0},
                    {"step_index": 2, "type": "CHECKPOINT", "status": "DONE"},
                ],
            )
            _run_hook(
                {"hookEventName": "PreInvocation", "conversationId": "conv-trunc-1", "transcriptPath": str(tr_tr), "modelName": "m-100k", "invocationNum": 0},
                env_overrides=env,
            )
            tr_tr.write_text(
                json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "model": "m-100k", "input_tokens": 10_000, "cache_read_tokens": 0}) + "\n",
                encoding="utf-8",
            )
            _run_hook(
                {"hookEventName": "PreInvocation", "conversationId": "conv-trunc-1", "transcriptPath": str(tr_tr), "modelName": "m-100k", "invocationNum": 0},
                env_overrides=env,
            )
            s_tr = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-trunc-1").read_text(encoding="utf-8")
            )
            self.assertEqual(s_tr["compactions"], 0)

            # 4. 1-step lag: huge pending tool output (~80KB -> ~20K est tokens) pushes 70K -> 90K (>= 85% burst L2)
            tr_lag = Path(tmp) / "lag.jsonl"
            _append_jsonl(
                tr_lag,
                [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "m-100k", "input_tokens": 70_000, "cache_read_tokens": 0, "output_tokens": 1_000},
                    {"step_index": 2, "type": "GENERIC", "content": "A" * 80_000},
                ],
            )
            rc_lag, out_lag, _, err_lag = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-lag-1",
                    "transcriptPath": str(tr_lag),
                    "modelName": "m-100k",
                    "invocationNum": 1,
                },
                env_overrides=env,
            )
            self.assertEqual((rc_lag, err_lag), (0, ""))
            msg_lag = out_lag["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[L2]", msg_lag)
            self.assertIn("reason=burst_headroom_l2", msg_lag)

            # 5. Post-compaction secondary burst restores fast 3-turn cadence
            tr_pb = Path(tmp) / "post_burst.jsonl"
            _append_jsonl(
                tr_pb,
                [
                    {"step_index": 1, "type": "CHECKPOINT", "status": "DONE"},
                    {"step_index": 2, "type": "PLANNER_RESPONSE", "model": "m-100k", "input_tokens": 60_000, "cache_read_tokens": 0},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "model": "m-100k", "input_tokens": 75_000, "cache_read_tokens": 0},
                ],
            )
            rc0, out0, _, _ = _run_hook(
                {"hookEventName": "PreInvocation", "conversationId": "conv-pb-1", "transcriptPath": str(tr_pb), "modelName": "m-100k", "invocationNum": 0, "lastUserInput": "t0"},
                env_overrides=env,
            )
            self.assertEqual(rc0, 0)
            self.assertIn("injectSteps", out0)
            # Turns 1 and 2 silent; turn 3 MUST re-alert because 75K + 15K delta >= 85K burst L2
            for turn_i in (1, 2):
                _, o_s, _, _ = _run_hook(
                    {"hookEventName": "PreInvocation", "conversationId": "conv-pb-1", "transcriptPath": str(tr_pb), "modelName": "m-100k", "invocationNum": 0, "lastUserInput": f"t{turn_i}"},
                    env_overrides=env,
                )
                self.assertEqual(o_s, {})
            _, o_3, _, _ = _run_hook(
                {"hookEventName": "PreInvocation", "conversationId": "conv-pb-1", "transcriptPath": str(tr_pb), "modelName": "m-100k", "invocationNum": 0, "lastUserInput": "t3"},
                env_overrides=env,
            )
            self.assertIn("injectSteps", o_3)

    def test_pack_b_objective_pollution_and_attention_decay_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            _write_config(plugin_data, {"context_windows": {"m-500k": 500_000}})
            env = {"PLUGIN_DATA": str(plugin_data)}

            # 1. Tool thrashing (3 identical retries without write) -> 1 auto signal -> QUALITY CHECK with objective summary
            tr_thrash = Path(tmp) / "thrash.jsonl"
            _append_jsonl(
                tr_thrash,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 50_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_a.py"}}],
                    },
                    {"step_index": 2, "type": "GENERIC", "content": "Command exited with code 1.\nAssertionError"},
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 52_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_a.py"}}],
                    },
                    {"step_index": 4, "type": "GENERIC", "content": "Command exited with code 1.\nAssertionError"},
                    {
                        "step_index": 5,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 54_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest tests/test_a.py"}}],
                    },
                    {"step_index": 6, "type": "GENERIC", "content": "Command exited with code 1.\nAssertionError"},
                ],
            )
            rc_t, out_t, _, err_t = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-thrash-1",
                    "transcriptPath": str(tr_thrash),
                    "modelName": "m-500k",
                    "invocationNum": 3,
                    "lastUserInput": "fix it",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_t, err_t), (0, ""))
            msg_t = out_t["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("CONTEXT HANDOFF QUALITY CHECK", msg_t)
            self.assertIn("tool_thrashing", msg_t)
            s_t = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-thrash-1").read_text(encoding="utf-8")
            )
            self.assertIn("tool_thrashing", s_t["auto_signals"])
            # Privacy: raw command string must NEVER appear in session state file
            self.assertNotIn("pytest tests/test_a.py", json.dumps(s_t))

            # 2. Dual independent objective signals (tool_thrashing + long_trajectory via invocationNum>=25) -> escalates L0 to L1!
            rc_t2, out_t2, _, err_t2 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-thrash-1",
                    "transcriptPath": str(tr_thrash),
                    "modelName": "m-500k",
                    "invocationNum": 25,
                    "lastUserInput": "fix it",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_t2, err_t2), (0, ""))
            msg_t2 = out_t2["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[L1]", msg_t2)
            self.assertIn("reason=objective_degradation_l1", msg_t2)
            self.assertIn("long_trajectory", msg_t2)
            self.assertIn("tool_thrashing", msg_t2)

            # 3. Redundant reads (4 repeats >= 3 steps apart without intervening write) + privacy check
            tr_rr = Path(tmp) / "rereads.jsonl"
            rr_steps: list[dict] = []
            step_no = 1
            for idx in range(4):
                rr_steps.append(
                    {
                        "step_index": step_no,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 40_000 + idx * 1_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "read_file", "args": {"Path": f"/secret/repo/file_{idx}.py"}}],
                    }
                )
                step_no += 1
                rr_steps.append({"step_index": step_no, "type": "GENERIC", "content": "ok"})
                step_no += 1
            for idx in range(4):
                rr_steps.append(
                    {
                        "step_index": step_no,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 50_000 + idx * 1_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "read_file", "args": {"Path": f"/secret/repo/file_{idx}.py"}}],
                    }
                )
                step_no += 1
                rr_steps.append({"step_index": step_no, "type": "GENERIC", "content": "ok"})
                step_no += 1
            _append_jsonl(tr_rr, rr_steps)
            rc_rr, out_rr, _, err_rr = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-rr-1",
                    "transcriptPath": str(tr_rr),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "check",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_rr, err_rr), (0, ""))
            self.assertIn("redundant_reads", out_rr["injectSteps"][0]["systemMessage"]["systemMessage"])
            s_rr_raw = handoff_core.session_state_path(plugin_data, "conv-rr-1").read_text(encoding="utf-8")
            self.assertNotIn("/secret/repo/file_0.py", s_rr_raw)

            # 4. Output noise pressure (3 truncated GENERIC steps at >= 120K) + soft_trim_loss (2 rolling trims)
            tr_np = Path(tmp) / "noise_trim.jsonl"
            _append_jsonl(
                tr_np,
                [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "model": "m-500k", "input_tokens": 130_000, "cache_read_tokens": 0},
                    {"step_index": 2, "type": "GENERIC", "content": "The tool's output was truncated due to being too long."},
                    {"step_index": 3, "type": "GENERIC", "content": "The tool's output was truncated due to being too long."},
                    {"step_index": 4, "type": "GENERIC", "content": "The tool's output was truncated due to being too long."},
                    {"step_index": 5, "type": "PLANNER_RESPONSE", "model": "m-500k", "input_tokens": 100_000, "cache_read_tokens": 0},
                    {"step_index": 6, "type": "PLANNER_RESPONSE", "model": "m-500k", "input_tokens": 140_000, "cache_read_tokens": 0},
                    {"step_index": 7, "type": "PLANNER_RESPONSE", "model": "m-500k", "input_tokens": 120_000, "cache_read_tokens": 0},
                ],
            )
            rc_np, out_np, _, err_np = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-np-1",
                    "transcriptPath": str(tr_np),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "next",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_np, err_np), (0, ""))
            s_np = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-np-1").read_text(encoding="utf-8")
            )
            self.assertIn("output_noise_pressure", s_np["auto_signals"])
            self.assertIn("soft_trim_loss", s_np["auto_signals"])
            self.assertIn("[L1]", out_np["injectSteps"][0]["systemMessage"]["systemMessage"])

            # 5. Stale exploration phase transition (>= 25 read calls -> first write tool) triggers QUALITY CHECK
            tr_ph = Path(tmp) / "phase.jsonl"
            ph_steps: list[dict] = []
            sn = 1
            for idx in range(25):
                ph_steps.append(
                    {
                        "step_index": sn,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 30_000 + idx * 500,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "read_file", "args": {"Path": f"/p/f_{idx}.py"}}],
                    }
                )
                sn += 1
                ph_steps.append({"step_index": sn, "type": "GENERIC", "content": "ok"})
                sn += 1
            ph_steps.append(
                {
                    "step_index": sn,
                    "type": "PLANNER_RESPONSE",
                    "model": "m-500k",
                    "input_tokens": 45_000,
                    "cache_read_tokens": 0,
                    "tool_calls": [{"name": "edit_file", "args": {"Path": "/p/f_0.py"}}],
                }
            )
            _append_jsonl(tr_ph, ph_steps)
            rc_ph, out_ph, _, err_ph = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-phase-1",
                    "transcriptPath": str(tr_ph),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "implement",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_ph, err_ph), (0, ""))
            msg_ph = out_ph["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("CONTEXT HANDOFF QUALITY CHECK", msg_ph)
            self.assertIn("stale_exploration_phase", msg_ph)

    def test_p0_1_default_data_dir_omits_flag_and_900_char_budget_preserves_assess_cmd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Default plugin data dir omits --data-dir in assess command
            fake_home = Path(tmp) / "fake_home"
            default_data_dir = (
                fake_home / ".gemini" / "antigravity" / "plugin_data" / "context-handoff"
            )
            _write_config(default_data_dir, {"context_windows": {"custom-m": 100_000}})
            tr_def = Path(tmp) / "tr_def.jsonl"
            _append_jsonl(
                tr_def,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-m",
                        "input_tokens": 85_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-default-dir",
                    "transcriptPath": str(tr_def),
                    "modelName": "custom-m",
                    "invocationNum": 0,
                    "lastUserInput": "go",
                },
                env_overrides={
                    "HOME": str(fake_home),
                    "PLUGIN_DATA": None,
                    "ANTIGRAVITY_APP_DATA_DIR": None,
                },
            )
            self.assertEqual((rc, err), (0, ""))
            msg_def = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn(_expected_assess_cmd("conv-default-dir", None), msg_def)
            self.assertNotIn("--data-dir", msg_def)

            # 2. Long non-default data_dir + all 6 auto_signals preserves full assess command within <= 900 chars
            long_dir = Path(tmp) / ("a" * 80) / ("b" * 80) / ("c" * 80) / "plugin_data"
            long_dir.mkdir(parents=True, exist_ok=True)
            conv_id = "conv-long-budget-001"
            expected_cmd = _expected_assess_cmd(conv_id, long_dir)
            state = context_health._default_state("2026-01-01T00:00:00Z")
            state.update(
                {
                    "last_context_tokens": 85_000,
                    "context_window": 100_000,
                    "context_ratio": 0.85,
                    "model": "very-long-model-name-" + ("m" * 40),
                    "window_source": "config_file",
                    "planner_steps": 120,
                    "recent_max_delta": 12_000,
                    "compactions": 1,
                    "auto_signals": [
                        "long_trajectory",
                        "output_noise_pressure",
                        "redundant_reads",
                        "rewind_churn",
                        "soft_trim_loss",
                        "tool_thrashing",
                    ],
                }
            )
            notif = context_health._build_notification(
                2, "compaction_loss", state, conv_id, long_dir
            )
            msg = notif["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertLessEqual(len(msg), 900)
            self.assertIn(expected_cmd, msg)
            self.assertFalse(msg.endswith("..."))

            qc_notif = context_health._build_quality_check_notification(
                state, "quality_check_tokens", "threshold=200000", conv_id, long_dir
            )
            qc_msg = qc_notif["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertLessEqual(len(qc_msg), 900)
            self.assertIn(f"{expected_cmd} --degradation-signals <n>", qc_msg)
            self.assertFalse(qc_msg.endswith("..."))

    def test_p0_2_oversized_line_no_deadlock_and_uncaught_up_suppresses_intermediate_alert(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            _write_config(plugin_data, {"context_windows": {"m-100k": 100_000}})
            tr_big = Path(tmp) / "oversized.jsonl"
            conv_id = "conv-oversized-001"

            # 1. Oversized incomplete line at EOF must NOT advance byte_offset
            _append_jsonl(
                tr_big,
                [{"step_index": 1, "type": "GENERIC", "content": "X" * 800}],
                trailing_newline=False,
            )
            with (
                mock.patch.dict(os.environ, {"PLUGIN_DATA": str(plugin_data)}, clear=False),
                mock.patch.object(context_health, "MAX_LINE_BYTES", 512),
            ):
                res0 = context_health.process_hook_payload(
                    json.dumps(
                        {
                            "hookEventName": "PreInvocation",
                            "conversationId": conv_id,
                            "transcriptPath": str(tr_big),
                            "modelName": "m-100k",
                            "invocationNum": 0,
                            "lastUserInput": "t0",
                        }
                    )
                )
            self.assertEqual(res0, {})
            state_path = handoff_core.session_state_path(plugin_data, conv_id)
            s0 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(s0["byte_offset"], 0)
            self.assertEqual(s0["recent_truncated"], [])

            # Finish oversized line with newline and append normal L2 step after it
            with open(tr_big, "a", encoding="utf-8") as fh:
                fh.write("\n")
            _append_jsonl(
                tr_big,
                [
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-100k",
                        "input_tokens": 82_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )
            with (
                mock.patch.dict(os.environ, {"PLUGIN_DATA": str(plugin_data)}, clear=False),
                mock.patch.object(context_health, "MAX_LINE_BYTES", 512),
            ):
                res1 = context_health.process_hook_payload(
                    json.dumps(
                        {
                            "hookEventName": "PreInvocation",
                            "conversationId": conv_id,
                            "transcriptPath": str(tr_big),
                            "modelName": "m-100k",
                            "invocationNum": 0,
                            "lastUserInput": "t1",
                        }
                    )
                )
            self.assertIn("injectSteps", res1)
            s1 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(s1["byte_offset"], tr_big.stat().st_size)
            self.assertEqual(s1["recent_truncated"], [1])
            self.assertEqual(s1["last_context_tokens"], 82_000)

            # 2. Multi-chunk tailing (MAX_TAIL_BYTES_PER_CALL=512): suppress intermediate alert until caught up
            tr_chunk = Path(tmp) / "chunked.jsonl"
            conv_chunk = "conv-chunked-001"
            entries = [
                {
                    "step_index": i + 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "m-100k",
                    "input_tokens": 85_000,
                    "cache_read_tokens": 0,
                    "content": "P" * 200,
                }
                for i in range(5)
            ]
            _append_jsonl(tr_chunk, entries)
            chunk_state_path = handoff_core.session_state_path(plugin_data, conv_chunk)
            with (
                mock.patch.dict(os.environ, {"PLUGIN_DATA": str(plugin_data)}, clear=False),
                mock.patch.object(context_health, "MAX_TAIL_BYTES_PER_CALL", 512),
            ):
                r_first = context_health.process_hook_payload(
                    json.dumps(
                        {
                            "hookEventName": "PreInvocation",
                            "conversationId": conv_chunk,
                            "transcriptPath": str(tr_chunk),
                            "modelName": "m-100k",
                            "invocationNum": 0,
                            "lastUserInput": "chunked",
                        }
                    )
                )
                # Not caught up yet -> silent despite intermediate step already at 85K
                self.assertEqual(r_first, {})
                sc1 = json.loads(chunk_state_path.read_text(encoding="utf-8"))
                self.assertGreater(sc1["byte_offset"], 0)
                self.assertLess(sc1["byte_offset"], tr_chunk.stat().st_size)
                self.assertEqual(sc1["last_level"], 0)

                # Keep advancing until caught up; final caught-up call emits L2
                emitted = {}
                for _ in range(10):
                    r_next = context_health.process_hook_payload(
                        json.dumps(
                            {
                                "hookEventName": "PreInvocation",
                                "conversationId": conv_chunk,
                                "transcriptPath": str(tr_chunk),
                                "modelName": "m-100k",
                                "invocationNum": 1,
                                "lastUserInput": "chunked",
                            }
                        )
                    )
                    if r_next:
                        emitted = r_next
                        break
                self.assertIn("injectSteps", emitted)
                self.assertIn("[L2]", emitted["injectSteps"][0]["systemMessage"]["systemMessage"])
                sc_final = json.loads(chunk_state_path.read_text(encoding="utf-8"))
                self.assertEqual(sc_final["byte_offset"], tr_chunk.stat().st_size)

    def test_p0_3_transient_missing_cache_field_and_null_input_tokens_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            _write_config(plugin_data, {"context_windows": {"m-500k": 500_000}})
            env = {"PLUGIN_DATA": str(plugin_data)}
            tr = Path(tmp) / "cache_drop.jsonl"
            conv_id = "conv-cache-transient"

            # Step 1 observes cache_read_tokens -> seen_cache_field=True, ctx=160K
            # Step 2 transiently omits cache_read_tokens -> must NOT forge L2 compaction!
            _append_jsonl(
                tr,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 10_000,
                        "cache_read_tokens": 150_000,
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 12_000,
                    },
                ],
            )
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(tr),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "t1",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err, out), (0, "", {}))
            st = json.loads(
                handoff_core.session_state_path(plugin_data, conv_id).read_text(encoding="utf-8")
            )
            self.assertTrue(st["seen_cache_field"])
            self.assertTrue(st["cache_field_missing"])
            self.assertEqual(st["last_context_tokens"], 160_000)
            self.assertEqual(st["compactions"], 0)
            self.assertEqual(st["soft_trims"], 0)

            # Explicit CHECKPOINT followed by input_tokens=None step followed by post-compaction drop -> count 1, NOT 2!
            _append_jsonl(
                tr,
                [
                    {"step_index": 3, "type": "CHECKPOINT", "status": "DONE"},
                    {"step_index": 4, "type": "PLANNER_RESPONSE", "model": "m-500k", "status": "CANCELLED"},
                    {
                        "step_index": 5,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 5_000,
                        "cache_read_tokens": 25_000,
                    },
                ],
            )
            rc2, out2, _, err2 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(tr),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "t2",
                },
                env_overrides=env,
            )
            self.assertEqual((rc2, err2), (0, ""))
            self.assertIn("compactions=1", out2["injectSteps"][0]["systemMessage"]["systemMessage"])
            st2 = json.loads(
                handoff_core.session_state_path(plugin_data, conv_id).read_text(encoding="utf-8")
            )
            self.assertEqual(st2["compactions"], 1)
            self.assertFalse(st2["pending_explicit_compaction"])
            self.assertEqual(st2["last_context_tokens"], 30_000)

    def test_p1_1_tool_thrashing_reset_on_success_queue_cleanup_and_read_tool_error_text(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            _write_config(plugin_data, {"context_windows": {"m-500k": 500_000}})
            env = {"PLUGIN_DATA": str(plugin_data)}
            tr = Path(tmp) / "tool_reset.jsonl"
            conv_id = "conv-tool-reset"

            # Same call fails twice, then SUCCEEDS on 3rd attempt -> streak MUST reset to 0;
            # then fails once more -> streak is 1 (not 3!).
            # Also include a failed PLANNER_RESPONSE (must not enqueue or increment counts)
            # and a read_file returning "Traceback (most recent call last):\nError: ..." (must NOT count as failure).
            _append_jsonl(
                tr,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 30_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [
                            {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
                            {"name": "run_command", "args": {"CommandLine": "stale_orphan_call"}},
                        ],
                    },
                    {"step_index": 2, "type": "GENERIC", "content": "Command exited with code 1"},
                    # Next PLANNER_RESPONSE clears stale_orphan_call from pending_tool_calls!
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 31_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}],
                    },
                    {"step_index": 4, "type": "GENERIC", "content": "Command exited with code 1"},
                    {
                        "step_index": 5,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 32_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}],
                    },
                    {"step_index": 6, "type": "GENERIC", "content": "all tests passed"},
                    # Failed PLANNER_RESPONSE must not enqueue or count tool_calls/read_hashes
                    {
                        "step_index": 7,
                        "type": "PLANNER_RESPONSE",
                        "status": "FAILED",
                        "model": "m-500k",
                        "tool_calls": [{"name": "read_file", "args": {"Path": "/ignored/file.py"}}],
                    },
                    # read_file returning logs with Error: and Traceback must NOT be marked failed
                    {
                        "step_index": 8,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 33_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "read_file", "args": {"Path": "/repo/app.log"}}],
                    },
                    {
                        "step_index": 9,
                        "type": "GENERIC",
                        "status": "DONE",
                        "content": "Traceback (most recent call last):\nError: historical log line\nCommand exited with code 2",
                    },
                    # One more failure of pytest -q -> streak should be 1, NOT 3
                    {
                        "step_index": 10,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 34_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}],
                    },
                    {"step_index": 11, "type": "GENERIC", "content": "Command exited with code 1"},
                ],
            )
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(tr),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "check",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err, out), (0, "", {}))
            st = json.loads(
                handoff_core.session_state_path(plugin_data, conv_id).read_text(encoding="utf-8")
            )
            self.assertEqual(st["same_call_retry_streak"], 1)
            self.assertEqual(st["consecutive_tool_failures"], 1)
            self.assertEqual(st["auto_signals"], [])
            # 5 tool calls from successful planner responses (2 + 1 + 1 + 1 + 1 = 6? Wait: step1=2, step3=1, step5=1, step8=1, step10=1 => 6; step7 failed ignored)
            self.assertEqual(st["tool_calls_total"], 6)
            # Only /repo/app.log read hash recorded (NOT /ignored/file.py)
            self.assertEqual(len(st["read_hashes"]), 1)
            # recent_tool_outcomes: [1, 1, 0, 0, 1] (step 9 read_file was 0, NOT 1)
            self.assertEqual(st["recent_tool_outcomes"], [1, 1, 0, 0, 1])

    def test_p1_2_model_switch_immediate_window_and_no_false_compaction_or_soft_trim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            env = {"PLUGIN_DATA": str(plugin_data)}
            tr = Path(tmp) / "model_switch.jsonl"
            conv_id = "conv-model-switch"

            # Step 1 on claude-opus-5-5 (840K window) at 420K tokens (50%)
            _write_config(plugin_data, {"quality_check_tokens": None})
            _append_jsonl(
                tr,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "claude-opus-5-5",
                        "input_tokens": 420_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )
            rc1, out1, _, err1 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(tr),
                    "modelName": "claude-opus-5-5",
                    "invocationNum": 0,
                    "lastUserInput": "t1",
                },
                env_overrides=env,
            )
            self.assertEqual((rc1, err1, out1), (0, "", {}))

            # User switches modelName to gemini-4-neon-high (512K window) BEFORE gemini step is in transcript:
            # 420K / 512K = 82.0% -> MUST immediately alert L2 on 512K window!
            rc2, out2, _, err2 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(tr),
                    "modelName": "gemini-4-neon-high",
                    "invocationNum": 0,
                    "lastUserInput": "switch to gemini",
                },
                env_overrides=env,
            )
            self.assertEqual((rc2, err2), (0, ""))
            msg2 = out2["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[L2]", msg2)
            self.assertIn("context_window=512000", msg2)
            self.assertIn("model=gemini-4-neon-high", msg2)

            # First gemini-4-neon-high step reports lower token count (250K vs 420K due to tokenizer diff):
            # MUST NOT count as compaction_drop or soft_trim!
            _append_jsonl(
                tr,
                [
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 250_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )
            rc3, out3, _, err3 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(tr),
                    "modelName": "gemini-4-neon-high",
                    "invocationNum": 1,
                    "lastUserInput": "switch to gemini",
                },
                env_overrides=env,
            )
            self.assertEqual((rc3, err3, out3), (0, "", {}))
            st3 = json.loads(
                handoff_core.session_state_path(plugin_data, conv_id).read_text(encoding="utf-8")
            )
            self.assertEqual(st3["last_step_model"], "gemini-4-neon-high")
            self.assertEqual(st3["compactions"], 0)
            self.assertEqual(st3["soft_trims"], 0)

    def test_p1_3_large_last_user_input_not_recounted_on_same_turn_or_already_tailed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            _write_config(plugin_data, {"context_windows": {"m-100k": 100_000}})
            env = {"PLUGIN_DATA": str(plugin_data)}
            tr = Path(tmp) / "burst_input.jsonl"
            conv_id = "conv-burst-input"
            big_prompt = "Z" * 64_000  # ~16K estimated tokens

            # Turn 1: initial low usage 50K with big_prompt -> 50K + 16K = 66K (silent)
            _append_jsonl(
                tr,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-100k",
                        "input_tokens": 50_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )
            rc1, out1, _, err1 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(tr),
                    "modelName": "m-100k",
                    "invocationNum": 0,
                    "lastUserInput": big_prompt,
                },
                env_overrides=env,
            )
            self.assertEqual((rc1, err1, out1), (0, "", {}))

            # Same turn continuation (invocationNum=1): tokens rise to 69K (delta 19K -> wait: use 70K with 55K->69K, let's keep delta small!)
            # Step 2: 58K, Step 3: 68K -> recent_max_delta = 10K; 68K + 10K = 78K < 85K.
            # If big_prompt (16K) were erroneously added on invocationNum=1, 68K + 16K = 84K (or with 70K -> 86K >= 85K burst L2!).
            _append_jsonl(
                tr,
                [
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-100k",
                        "input_tokens": 59_000,
                        "cache_read_tokens": 0,
                    },
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-100k",
                        "input_tokens": 68_000,
                        "cache_read_tokens": 0,
                    },
                    {
                        "step_index": 4,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-100k",
                        "input_tokens": 69_500,
                        "cache_read_tokens": 0,
                    },
                ],
            )
            # On invocationNum=1, 69.5K + 9K delta = 78.5K (< 85K), whereas 69.5K + 16K = 85.5K (>= 85K burst L2!)
            rc2, out2, _, err2 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(tr),
                    "modelName": "m-100k",
                    "invocationNum": 1,
                    "lastUserInput": big_prompt,
                },
                env_overrides=env,
            )
            self.assertEqual((rc2, err2, out2), (0, "", {}))

            # Next new turn (invocationNum=0) where USER_INPUT (40KB -> ~10K tok) IS ALREADY in transcript:
            # 69.5K + 10K = 79.5K (< 85K). If double-counted, 69.5K + 20K = 89.5K (>= 85K burst L2!).
            medium_prompt = "Y" * 40_000
            _append_jsonl(
                tr,
                [{"step_index": 5, "type": "USER_INPUT", "content": medium_prompt}],
            )
            rc3, out3, _, err3 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(tr),
                    "modelName": "m-100k",
                    "invocationNum": 0,
                    "lastUserInput": medium_prompt,
                },
                env_overrides=env,
            )
            self.assertEqual((rc3, err3, out3), (0, "", {}))

    def test_p1_4_rewind_cleans_abandoned_branch_and_truncation_resets_notice_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            _write_config(plugin_data, {"context_windows": {"m-500k": 500_000}})
            env = {"PLUGIN_DATA": str(plugin_data)}
            tr = Path(tmp) / "rewind_clean.jsonl"
            conv_id = "conv-rewind-clean"

            # Branch 1: read file A at step 1, compaction at step 10, read file B at step 12, 2 tool failures at step 14-17
            _append_jsonl(
                tr,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 60_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "read_file", "args": {"Path": "/keep/a.py"}}],
                    },
                    {"step_index": 2, "type": "GENERIC", "content": "ok"},
                    {"step_index": 10, "type": "CHECKPOINT", "status": "DONE"},
                    {
                        "step_index": 12,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 25_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "read_file", "args": {"Path": "/drop/b.py"}}],
                    },
                    {"step_index": 13, "type": "GENERIC", "content": "ok", "truncated_fields": ["content"]},
                    {
                        "step_index": 14,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 40_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "fail_cmd"}}],
                    },
                    {"step_index": 15, "type": "GENERIC", "content": "Command exited with code 1"},
                ],
            )
            rc1, out1, _, err1 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(tr),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "branch 1",
                },
                env_overrides=env,
            )
            self.assertEqual((rc1, err1), (0, ""))
            self.assertIn("compactions=1", out1["injectSteps"][0]["systemMessage"]["systemMessage"])

            # Rewind to step_index=5 (before compaction@10 and read@12, after read@1)
            _append_jsonl(
                tr,
                [
                    {"step_index": 5, "type": "USER_INPUT", "content": "rewind to 5"},
                    {
                        "step_index": 6,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 62_000,
                        "cache_read_tokens": 0,
                    },
                ],
            )
            rc2, out2, _, err2 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(tr),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "rewind to 5",
                },
                env_overrides=env,
            )
            self.assertEqual((rc2, err2, out2), (0, "", {}))
            st2 = json.loads(
                handoff_core.session_state_path(plugin_data, conv_id).read_text(encoding="utf-8")
            )
            self.assertEqual(st2["compactions"], 0)
            self.assertEqual(st2["compaction_steps"], [])
            self.assertEqual(len(st2["read_hashes"]), 1)  # kept /keep/a.py (step 1), dropped /drop/b.py (step 12)
            self.assertEqual(st2["recent_tool_outcomes"], [])
            self.assertEqual(st2["consecutive_tool_failures"], 0)
            self.assertEqual(st2["same_call_retry_streak"], 0)
            self.assertEqual(st2["recent_truncated"], [])
            self.assertEqual(st2["recent_deltas"], [])
            self.assertEqual(st2["recent_max_delta"], 0)
            self.assertEqual(st2["exploration_read_calls"], 0)
            self.assertEqual(st2["exploration_delta_tokens"], 0)
            self.assertFalse(st2["phase_transition_detected"])
            self.assertFalse(st2["prev_step_was_read"])

            # File truncation resets notification state too (last_level, emitted_qc_reasons, etc.)
            tr.write_text(
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 10_000,
                        "cache_read_tokens": 0,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            rc3, out3, _, err3 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(tr),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "fresh",
                },
                env_overrides=env,
            )
            self.assertEqual((rc3, err3, out3), (0, "", {}))
            st3 = json.loads(
                handoff_core.session_state_path(plugin_data, conv_id).read_text(encoding="utf-8")
            )
            self.assertEqual(st3["last_level"], 0)
            self.assertEqual(st3["last_notified_compactions"], 0)
            self.assertIsNone(st3["last_notified_ratio"])
            self.assertEqual(st3["emitted_qc_reasons"], [])
            self.assertFalse(st3["quality_check_emitted"])
            self.assertEqual(st3["turns_since_notice"], 0)
            self.assertEqual(st3["compaction_steps"], [])

    def test_v040_missing_branches_rewind_churn_post_compaction_rereads_qc_steps_write_invalidation_and_l1_degradation_l2(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            _write_config(
                plugin_data,
                {"context_windows": {"m-500k": 500_000, "m-100k": 100_000}},
            )
            env = {"PLUGIN_DATA": str(plugin_data)}

            # 1. rewind_churn: rewind_count >= 2 and tokens >= 100K
            tr_rc = Path(tmp) / "rewind_churn.jsonl"
            _append_jsonl(
                tr_rc,
                [
                    {"step_index": 20, "type": "PLANNER_RESPONSE", "model": "m-500k", "input_tokens": 110_000, "cache_read_tokens": 0},
                    {"step_index": 15, "type": "USER_INPUT", "content": "rw1"},
                    {"step_index": 18, "type": "PLANNER_RESPONSE", "model": "m-500k", "input_tokens": 115_000, "cache_read_tokens": 0},
                    {"step_index": 12, "type": "USER_INPUT", "content": "rw2"},
                    {"step_index": 13, "type": "PLANNER_RESPONSE", "model": "m-500k", "input_tokens": 120_000, "cache_read_tokens": 0},
                ],
            )
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-rewind-churn",
                    "transcriptPath": str(tr_rc),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "rw2",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err), (0, ""))
            msg_rc = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("rewind_churn", msg_rc)

            # 2. post_compaction_rereads (>=2) -> redundant_reads AND accelerates L2 reminder cadence to 3 turns even at low occupancy
            tr_pcr = Path(tmp) / "pcr.jsonl"
            _append_jsonl(
                tr_pcr,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 60_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": "/p/one.py"}},
                            {"name": "read_file", "args": {"Path": "/p/two.py"}},
                        ],
                    },
                    {"step_index": 2, "type": "GENERIC", "content": "ok"},
                    {"step_index": 3, "type": "GENERIC", "content": "ok"},
                    {"step_index": 4, "type": "CHECKPOINT", "status": "DONE"},
                    {
                        "step_index": 5,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 25_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": "/p/one.py"}},
                            {"name": "read_file", "args": {"Path": "/p/two.py"}},
                        ],
                    },
                    {"step_index": 6, "type": "GENERIC", "content": "ok"},
                    {"step_index": 7, "type": "GENERIC", "content": "ok"},
                ],
            )
            rc_p0, out_p0, _, err_p0 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-pcr",
                    "transcriptPath": str(tr_pcr),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "p0",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_p0, err_p0), (0, ""))
            self.assertIn("redundant_reads", out_p0["injectSteps"][0]["systemMessage"]["systemMessage"])
            st_pcr = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-pcr").read_text(encoding="utf-8")
            )
            self.assertEqual(st_pcr["post_compaction_rereads"], 2)
            # Turns 1 and 2 silent; turn 3 MUST re-alert (3-turn accelerated L2 cadence despite 25K/500K=5% occupancy!)
            for ti in (1, 2):
                _, o_s, _, _ = _run_hook(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "conv-pcr",
                        "transcriptPath": str(tr_pcr),
                        "modelName": "m-500k",
                        "invocationNum": 0,
                        "lastUserInput": f"p{ti}",
                    },
                    env_overrides=env,
                )
                self.assertEqual(o_s, {})
            _, o_3, _, _ = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-pcr",
                    "transcriptPath": str(tr_pcr),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "p3",
                },
                env_overrides=env,
            )
            self.assertIn("injectSteps", o_3)

            # 3. quality_check_steps (60 steps + 60K baseline; silent below 60K, fires at >= 60K)
            tr_qcs = Path(tmp) / "qcs.jsonl"
            qcs_steps = [
                {
                    "step_index": i + 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "m-500k",
                    "input_tokens": 50_000,
                    "cache_read_tokens": 0,
                }
                for i in range(60)
            ]
            _append_jsonl(tr_qcs, qcs_steps)
            rc_q0, out_q0, _, err_q0 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-qcs",
                    "transcriptPath": str(tr_qcs),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "q0",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_q0, err_q0, out_q0), (0, "", {}))  # 50K < 60K baseline

            _append_jsonl(
                tr_qcs,
                [
                    {
                        "step_index": 61,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 62_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )
            rc_q1, out_q1, _, err_q1 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-qcs",
                    "transcriptPath": str(tr_qcs),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "q1",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_q1, err_q1), (0, ""))
            self.assertIn("quality_check_steps", out_q1["injectSteps"][0]["systemMessage"]["systemMessage"])

            # 4. Write tool resets same_call_retry_streak, invalidates read_hashes by path_hash,
            #    and single massive read (>80K delta) followed by edit_file triggers phase_transition!
            tr_wr = Path(tmp) / "write_reset.jsonl"
            _append_jsonl(
                tr_wr,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 30_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}],
                    },
                    {"step_index": 2, "type": "GENERIC", "content": "Command exited with code 1"},
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 31_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}],
                    },
                    {"step_index": 4, "type": "GENERIC", "content": "Command exited with code 1"},
                    # Read file /repo/target.py (huge read adds 85K tokens to next planner step!)
                    {
                        "step_index": 5,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 32_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "read_file", "args": {"Path": "/repo/target.py"}}],
                    },
                    {"step_index": 6, "type": "GENERIC", "content": "file body"},
                    # Edit /repo/target.py: delta=+85K settled BEFORE write check -> phase_transition_detected!
                    # Also resets same_call_retry_streak and invalidates /repo/target.py read_hash.
                    {
                        "step_index": 7,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 117_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "edit_file", "args": {"Path": "/repo/target.py"}}],
                    },
                    {"step_index": 8, "type": "GENERIC", "content": "edited"},
                    # Re-reading /repo/target.py after write must NOT be counted as redundant (recent_read_outcomes=[0, 0])
                    {
                        "step_index": 9,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 118_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "read_file", "args": {"Path": "/repo/target.py"}}],
                    },
                    {"step_index": 10, "type": "GENERIC", "content": "updated body"},
                ],
            )
            rc_w, out_w, _, err_w = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-write-reset",
                    "transcriptPath": str(tr_wr),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "edit",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_w, err_w), (0, ""))
            self.assertIn("stale_exploration_phase", out_w["injectSteps"][0]["systemMessage"]["systemMessage"])
            st_w = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-write-reset").read_text(encoding="utf-8")
            )
            self.assertEqual(st_w["same_call_retry_streak"], 0)
            self.assertEqual(st_w["recent_read_outcomes"], [0, 0])
            self.assertTrue(st_w["phase_transition_detected"])

            # 5. L1 + >=1 auto_signal -> L2 (l1_degradation_l2), AND low-occupancy objective_degradation_l1 does NOT swallow 200K QC
            tr_l1d = Path(tmp) / "l1_deg.jsonl"
            _append_jsonl(
                tr_l1d,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-100k",
                        "input_tokens": 72_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )
            rc_l2d, out_l2d, _, err_l2d = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-l1-deg-l2",
                    "transcriptPath": str(tr_l1d),
                    "modelName": "m-100k",
                    "invocationNum": 25,  # triggers long_trajectory (1 auto_signal) at 72% L1!
                    "lastUserInput": "long",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_l2d, err_l2d), (0, ""))
            msg_l2d = out_l2d["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[L2]", msg_l2d)
            self.assertIn("reason=l1_degradation_l2", msg_l2d)

            # Low-occupancy objective_degradation_l1 (at 50K on 500K model) must NOT mark quality_check_tokens;
            # once signals subside and tokens cross 200K, quality_check_tokens still fires!
            tr_noswallow = Path(tmp) / "no_swallow.jsonl"
            _append_jsonl(
                tr_noswallow,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 50_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "fail1"}}],
                    },
                    {"step_index": 2, "type": "GENERIC", "content": "Command exited with code 1"},
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 51_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "fail1"}}],
                    },
                    {"step_index": 4, "type": "GENERIC", "content": "Command exited with code 1"},
                    {
                        "step_index": 5,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 52_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "fail1"}}],
                    },
                    {"step_index": 6, "type": "GENERIC", "content": "Command exited with code 1"},
                ],
            )
            rc_ns1, out_ns1, _, err_ns1 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-no-swallow",
                    "transcriptPath": str(tr_noswallow),
                    "modelName": "m-500k",
                    "invocationNum": 25,  # tool_thrashing + long_trajectory -> objective_degradation_l1 at 52K!
                    "lastUserInput": "t1",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_ns1, err_ns1), (0, ""))
            self.assertIn("reason=objective_degradation_l1", out_ns1["injectSteps"][0]["systemMessage"]["systemMessage"])
            st_ns1 = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-no-swallow").read_text(encoding="utf-8")
            )
            self.assertNotIn("quality_check_tokens", st_ns1["emitted_qc_reasons"])

            # Tool succeeds (clears tool_thrashing), invocationNum=0 (clears long_trajectory), tokens climb to 205K -> 200K QC fires!
            _append_jsonl(
                tr_noswallow,
                [
                    {
                        "step_index": 7,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-500k",
                        "input_tokens": 205_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ok_cmd"}}],
                    },
                    {"step_index": 8, "type": "GENERIC", "content": "ok"},
                ],
            )
            # After QC cooldown (3 turns), 200K quality_check_tokens fires without being swallowed by earlier L1!
            for turn_idx in (2, 3):
                _run_hook(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "conv-no-swallow",
                        "transcriptPath": str(tr_noswallow),
                        "modelName": "m-500k",
                        "invocationNum": 0,
                        "lastUserInput": f"t{turn_idx}",
                    },
                    env_overrides=env,
                )
            rc_ns2, out_ns2, _, err_ns2 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-no-swallow",
                    "transcriptPath": str(tr_noswallow),
                    "modelName": "m-500k",
                    "invocationNum": 0,
                    "lastUserInput": "t4",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_ns2, err_ns2), (0, ""))
            self.assertIn(
                "reason=quality_check_tokens",
                out_ns2["injectSteps"][0]["systemMessage"]["systemMessage"],
            )

    def test_p1_6_and_p2_lock_timeout_and_prune_caps_lock_and_tmp_entries(self) -> None:
        self.assertEqual(context_health.HOOK_LOCK_TIMEOUT_SEC, 0.75)
        with tempfile.TemporaryDirectory() as tmp:
            sessions_dir = Path(tmp) / "sessions"
            sessions_dir.mkdir(parents=True, exist_ok=True)
            keep = sessions_dir / "keep.json"
            keep.write_text("{}", encoding="utf-8")
            old_ts = (datetime.now(timezone.utc) - timedelta(days=40)).timestamp()
            # Create 80 stale .tmp files; _prune_stale_sessions must stop at MAX_PRUNE_ENTRIES_PER_CALL (50)
            for idx in range(80):
                p = sessions_dir / f"stale_{idx:03d}.tmp"
                p.write_text("", encoding="utf-8")
                os.utime(p, (old_ts, old_ts))
            context_health._prune_stale_sessions(sessions_dir, keep, datetime.now(timezone.utc))
            remaining_tmp = list(sessions_dir.glob("*.tmp"))
            self.assertEqual(len(remaining_tmp), 80 - context_health.MAX_PRUNE_ENTRIES_PER_CALL)
            self.assertTrue(keep.is_file())

    def test_convergence_oversized_line_queue_eof_partial_absolutepath_cache_switch_rewind_and_burst_parity(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            _write_config(
                plugin_data,
                {
                    "context_windows": {
                        "m-200k": 200_000,
                        "m-nocache": 200_000,
                    }
                },
            )
            env = {"PLUGIN_DATA": str(plugin_data)}

            # 1. Oversized GENERIC line increments pending_bytes AND pops pending_tool_calls
            tr_ov = Path(tmp) / "ov_queue.jsonl"
            _append_jsonl(
                tr_ov,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-200k",
                        "input_tokens": 150_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": "/repo/big.log"}},
                            {"name": "run_command", "args": {"CommandLine": "make test"}},
                        ],
                    },
                    {"step_index": 2, "type": "GENERIC", "content": "B" * 2000},
                    {"step_index": 3, "type": "GENERIC", "content": "Command exited with code 1"},
                ],
            )
            with (
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch.object(context_health, "MAX_LINE_BYTES", 512),
            ):
                context_health.process_hook_payload(
                    json.dumps(
                        {
                            "hookEventName": "PreInvocation",
                            "conversationId": "conv-ov-q",
                            "transcriptPath": str(tr_ov),
                            "modelName": "m-200k",
                            "invocationNum": 0,
                            "lastUserInput": "check",
                        }
                    )
                )
            st_ov = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-ov-q").read_text(encoding="utf-8")
            )
            self.assertGreaterEqual(st_ov["pending_bytes"], 2000)
            self.assertEqual(st_ov["pending_tool_calls"], [])
            self.assertEqual(st_ov["recent_tool_outcomes"][-1], 1)

            # 2. Incomplete trailing line at EOF does NOT suppress L2 from prior complete line
            tr_eof = Path(tmp) / "eof_partial.jsonl"
            _append_jsonl(
                tr_eof,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-200k",
                        "input_tokens": 170_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )
            with open(tr_eof, "a", encoding="utf-8") as fh:
                fh.write('{"step_index": 2, "type": "GENERIC"')  # unterminated trailing fragment
            rc_eof, out_eof, _, err_eof = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-eof-part",
                    "transcriptPath": str(tr_eof),
                    "modelName": "m-200k",
                    "invocationNum": 0,
                    "lastUserInput": "go",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_eof, err_eof), (0, ""))
            self.assertIn("injectSteps", out_eof)
            self.assertIn("reason=ratio_l2", out_eof["injectSteps"][0]["systemMessage"]["systemMessage"])

            # 3. view_file(AbsolutePath=...) write-invalidated by replace_file_content(TargetFile=...)
            tr_abs = Path(tmp) / "abs_path.jsonl"
            _append_jsonl(
                tr_abs,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-200k",
                        "input_tokens": 10_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "view_file", "args": {"AbsolutePath": "/repo/app.py"}}],
                    },
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-200k",
                        "input_tokens": 11_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [
                            {"name": "replace_file_content", "args": {"TargetFile": "/repo/app.py"}}
                        ],
                    },
                    {
                        "step_index": 5,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-200k",
                        "input_tokens": 12_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "view_file", "args": {"AbsolutePath": "/repo/app.py"}}],
                    },
                ],
            )
            rc_abs, _, _, err_abs = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-abs-path",
                    "transcriptPath": str(tr_abs),
                    "modelName": "m-200k",
                    "invocationNum": 0,
                    "lastUserInput": "edit",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_abs, err_abs), (0, ""))
            st_abs = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-abs-path").read_text(encoding="utf-8")
            )
            self.assertEqual(st_abs["recent_read_outcomes"], [0, 0])

            # 4. Switching to a model that omits cache_read_tokens must NOT freeze last_context_tokens
            tr_ms = Path(tmp) / "cache_switch.jsonl"
            _append_jsonl(
                tr_ms,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-200k",
                        "input_tokens": 10_000,
                        "cache_read_tokens": 5_000,
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-nocache",
                        "input_tokens": 175_000,
                    },
                ],
            )
            rc_ms, out_ms, _, err_ms = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-cache-sw",
                    "transcriptPath": str(tr_ms),
                    "modelName": "m-nocache",
                    "invocationNum": 0,
                    "lastUserInput": "next",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_ms, err_ms), (0, ""))
            st_ms = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-cache-sw").read_text(encoding="utf-8")
            )
            self.assertEqual(st_ms["last_context_tokens"], 175_000)
            self.assertEqual(st_ms["last_step_model"], "m-nocache")
            self.assertIn("injectSteps", out_ms)

            # 5. Rewind resets recent_read_outcomes, last_level, and last_notified_ratio
            tr_rw = Path(tmp) / "rewind_reset.jsonl"
            _append_jsonl(
                tr_rw,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-200k",
                        "input_tokens": 180_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "read_file", "args": {"Path": "/repo/x.py"}}],
                    },
                    {
                        "step_index": 5,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-200k",
                        "input_tokens": 182_000,
                        "cache_read_tokens": 0,
                        "tool_calls": [{"name": "read_file", "args": {"Path": "/repo/x.py"}}],
                    },
                ],
            )
            _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-rw-rst",
                    "transcriptPath": str(tr_rw),
                    "modelName": "m-200k",
                    "invocationNum": 0,
                    "lastUserInput": "t1",
                },
                env_overrides=env,
            )
            _append_jsonl(
                tr_rw,
                [
                    {"step_index": 2, "type": "USER_INPUT", "content": "rewind here"},
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-200k",
                        "input_tokens": 162_000,
                        "cache_read_tokens": 0,
                    },
                ],
            )
            rc_rw2, out_rw2, _, err_rw2 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-rw-rst",
                    "transcriptPath": str(tr_rw),
                    "modelName": "m-200k",
                    "invocationNum": 1,
                    "lastUserInput": "t2",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_rw2, err_rw2), (0, ""))
            st_rw2 = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-rw-rst").read_text(encoding="utf-8")
            )
            self.assertEqual(st_rw2["recent_read_outcomes"], [])
            self.assertIn("injectSteps", out_rw2)

            # 6. burst_headroom_l2 banner shows effective burst delta AND persists it for assess --from-state
            tr_bh = Path(tmp) / "burst_parity.jsonl"
            _append_jsonl(
                tr_bh,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m-200k",
                        "input_tokens": 150_000,
                        "cache_read_tokens": 0,
                        "output_tokens": 500,
                    },
                    {"step_index": 2, "type": "GENERIC", "content": "Z" * 160_000},
                ],
            )
            rc_bh, out_bh, _, err_bh = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-bh-par",
                    "transcriptPath": str(tr_bh),
                    "modelName": "m-200k",
                    "invocationNum": 0,
                    "lastUserInput": "go",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_bh, err_bh), (0, ""))
            msg_bh = out_bh["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("reason=burst_headroom_l2", msg_bh)
            self.assertNotIn("recent_max_delta=0", msg_bh)
            st_bh = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-bh-par").read_text(encoding="utf-8")
            )
            self.assertGreaterEqual(st_bh.get("effective_burst_delta", 0), 40_000)
            import handoff_cli  # noqa: PLC0415

            assess_res = handoff_cli._evaluate_assess(
                used_tokens=None,
                context_window=None,
                compactions=None,
                degradation_signals=0,
                requested=False,
                standing_authorization=False,
                unsafe=[],
                from_state=True,
                conversation_id="conv-bh-par",
                chain_id=None,
                data_dir=plugin_data,
            )
            self.assertEqual(assess_res["decision"], "handoff-needs-authorization")
            self.assertTrue(
                any("compaction ceiling" in r for r in assess_res["handoff_reasons"]),
                assess_res,
            )

    def test_notifications_require_plain_language_without_internal_codes(self) -> None:
        state = context_health._default_state("2026-01-01T00:00:00Z")
        state.update(
            {
                "last_context_tokens": 390_000,
                "context_window": 512_000,
                "context_ratio": 390_000 / 512_000,
                "model": "gemini-4-neon-high",
                "window_source": "builtin_default",
                "planner_steps": 48,
                "recent_max_delta": 18_000,
                "compactions": 1,
                "auto_signals": ["long_trajectory", "output_noise_pressure"],
            }
        )
        conv_id = "conv-plain-lang-001"
        expected_cmd = _expected_assess_cmd(conv_id, None)

        cases = [
            (
                "l2_compaction_loss",
                context_health._build_notification(2, "compaction_loss", state, conv_id),
                expected_cmd,
            ),
            (
                "l2_ratio",
                context_health._build_notification(2, "ratio_l2", state, conv_id),
                expected_cmd,
            ),
            (
                "l2_degradation",
                context_health._build_notification(2, "l1_degradation_l2", state, conv_id),
                expected_cmd,
            ),
            (
                "l1_objective_degradation",
                context_health._build_notification(1, "objective_degradation_l1", state, conv_id),
                expected_cmd,
            ),
            (
                "l1_ratio",
                context_health._build_notification(1, "ratio_l1", state, conv_id),
                None,
            ),
            (
                "qc_tokens",
                context_health._build_quality_check_notification(
                    state, "quality_check_tokens", "threshold=200000", conv_id
                ),
                f"{expected_cmd} --degradation-signals <n>",
            ),
            (
                "qc_steps",
                context_health._build_quality_check_notification(
                    state, "quality_check_steps", "steps=25", conv_id
                ),
                f"{expected_cmd} --degradation-signals <n>",
            ),
        ]

        for label, notif, req_cmd in cases:
            with self.subTest(case=label):
                msg = notif["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertLessEqual(len(msg), context_health.MAX_SYSTEM_MESSAGE_CHARS)
                self.assertFalse(msg.endswith("..."), msg)
                lowered = msg.lower()
                self.assertIn("action:", lowered)
                self.assertIn("plain natural language", lowered)
                self.assertIn("internal codes", lowered)
                self.assertIn("l1/l2", lowered)
                if req_cmd is not None:
                    self.assertIn(req_cmd, msg)

    def test_session_start_prunes_stale_terminal_handoffs_and_orphan_backups_safely(self) -> None:
        import fcntl  # noqa: PLC0415

        now = datetime.now(timezone.utc)
        old_dt = now - timedelta(days=45)
        old_iso = handoff_core.format_utc_z(old_dt)
        old_ts = old_dt.timestamp()
        fresh_dt = now - timedelta(days=2)
        fresh_iso = handoff_core.format_utc_z(fresh_dt)
        fresh_ts = fresh_dt.timestamp()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin_data = root / "plugin_data"
            handoffs_dir = plugin_data / "handoffs"
            backups_dir = plugin_data / "backups"
            handoffs_dir.mkdir(parents=True, exist_ok=True)
            backups_dir.mkdir(parents=True, exist_ok=True)
            external_backup = root / "user-custom-outside.md"
            external_backup.write_text("# external\n", encoding="utf-8")
            os.utime(external_backup, (old_ts, old_ts))

            def _seed_handoff(
                hid: str,
                lifecycle: str,
                updated_iso: str,
                mtime: float,
                *,
                backup_path: Path | None = None,
                create_lock: bool = False,
            ) -> tuple[Path, Path]:
                bp = backup_path if backup_path is not None else (backups_dir / f"{hid}.md")
                if not bp.exists():
                    bp.write_text(f"# packet {hid}\n", encoding="utf-8")
                os.utime(bp, (mtime, mtime))
                hp = handoffs_dir / f"{hid}.json"
                hp.write_text(
                    json.dumps(
                        {
                            "schema_version": 2,
                            "handoff_id": hid,
                            "lifecycle_state": lifecycle,
                            "backup_packet_path": str(bp),
                            "created_at": updated_iso,
                            "updated_at": updated_iso,
                        }
                    ),
                    encoding="utf-8",
                )
                os.utime(hp, (mtime, mtime))
                if create_lock:
                    lp = handoffs_dir / f"{hid}.json.lock"
                    lp.write_text("", encoding="utf-8")
                    os.utime(lp, (mtime, mtime))
                return hp, bp

            # 1. Stale prunable states: ARCHIVED, BLOCKED, abandoned PREPARED
            h_arch, b_arch = _seed_handoff("hoff-old-archived", "ARCHIVED", old_iso, old_ts, create_lock=True)
            h_blk, b_blk = _seed_handoff("hoff-old-blocked", "BLOCKED", old_iso, old_ts)
            h_prep, b_prep = _seed_handoff("hoff-old-prepared", "PREPARED", old_iso, old_ts)

            # 2. Stale active/in-flight states MUST be preserved (along with their backups)
            custom_active_bp = backups_dir / "custom-named-active.md"
            h_ver, b_ver = _seed_handoff(
                "hoff-old-verified", "VERIFIED", old_iso, old_ts, backup_path=custom_active_bp
            )
            h_disp, b_disp = _seed_handoff("hoff-old-dispatched", "DISPATCHED", old_iso, old_ts)
            h_vis, b_vis = _seed_handoff("hoff-old-visible", "VISIBLE", old_iso, old_ts)

            # 3. Fresh ARCHIVED within retention MUST be preserved
            h_fresh, b_fresh = _seed_handoff("hoff-fresh-archived", "ARCHIVED", fresh_iso, fresh_ts)

            # 4. External backup outside backups_dir MUST NOT be deleted even when state is pruned
            h_ext, _ = _seed_handoff(
                "hoff-old-ext", "ARCHIVED", old_iso, old_ts, backup_path=external_backup
            )

            # 5. Contended (locked) stale ARCHIVED handoff MUST preserve both state and backup
            h_locked, b_locked = _seed_handoff("hoff-old-locked", "ARCHIVED", old_iso, old_ts, create_lock=True)
            locked_lp = handoffs_dir / "hoff-old-locked.json.lock"

            # 6. Orphan backups / orphan lock / stale tmp files
            orphan_old_md = backups_dir / "hoff-orphan-old.md"
            orphan_old_md.write_text(
                "# Context Handoff Packet\n\n- Created: 2026-01-01T00:00:00Z\n- Handoff ID: hoff-orphan-old\n",
                encoding="utf-8",
            )
            os.utime(orphan_old_md, (old_ts, old_ts))

            orphan_fresh_md = backups_dir / "hoff-orphan-fresh.md"
            orphan_fresh_md.write_text("# orphan fresh\n", encoding="utf-8")
            os.utime(orphan_fresh_md, (fresh_ts, fresh_ts))

            orphan_lock = handoffs_dir / "hoff-orphan-old.json.lock"
            orphan_lock.write_text("", encoding="utf-8")
            os.utime(orphan_lock, (old_ts, old_ts))

            stale_h_tmp = handoffs_dir / ".hoff-old.tmp"
            stale_h_tmp.write_text("tmp", encoding="utf-8")
            os.utime(stale_h_tmp, (old_ts, old_ts))

            stale_b_tmp = backups_dir / ".bak-old.tmp"
            stale_b_tmp.write_text("tmp", encoding="utf-8")
            os.utime(stale_b_tmp, (old_ts, old_ts))

            with open(locked_lp, "rb") as held_lock:
                fcntl.flock(held_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    rc, out, _, err = _run_hook(
                        {
                            "hookEventName": "SessionStart",
                            "conversationId": "conv-prune-handoffs-001",
                            "modelName": "gemini-4-neon-high",
                        },
                        env_overrides={"PLUGIN_DATA": str(plugin_data)},
                    )
                finally:
                    fcntl.flock(held_lock.fileno(), fcntl.LOCK_UN)

            self.assertEqual((rc, out, err), (0, {}, ""))

            # Pruned
            self.assertFalse(h_arch.exists())
            self.assertFalse(b_arch.exists())
            self.assertFalse((handoffs_dir / "hoff-old-archived.json.lock").exists())
            self.assertFalse(h_blk.exists())
            self.assertFalse(b_blk.exists())
            self.assertFalse(h_prep.exists())
            self.assertFalse(b_prep.exists())
            self.assertFalse(h_ext.exists())
            self.assertFalse(orphan_old_md.exists())
            self.assertFalse(orphan_lock.exists())
            self.assertFalse(stale_h_tmp.exists())
            self.assertFalse(stale_b_tmp.exists())

            # Preserved
            self.assertTrue(h_ver.exists())
            self.assertTrue(b_ver.exists())
            self.assertTrue(h_disp.exists())
            self.assertTrue(b_disp.exists())
            self.assertTrue(h_vis.exists())
            self.assertTrue(b_vis.exists())
            self.assertTrue(h_fresh.exists())
            self.assertTrue(b_fresh.exists())
            self.assertTrue(external_backup.exists())
            self.assertTrue(h_locked.exists())
            self.assertTrue(b_locked.exists())
            self.assertTrue(orphan_fresh_md.exists())

            # 7. Disabled via config (handoff_retention_days = 0) preserves even stale ARCHIVED
            plugin_data_off = root / "plugin_data_off"
            _write_config(plugin_data_off, {"handoff_retention_days": 0})
            (plugin_data_off / "handoffs").mkdir(parents=True, exist_ok=True)
            (plugin_data_off / "backups").mkdir(parents=True, exist_ok=True)
            bp_off = plugin_data_off / "backups" / "hoff-off.md"
            bp_off.write_text("# off\n", encoding="utf-8")
            os.utime(bp_off, (old_ts, old_ts))
            hp_off = plugin_data_off / "handoffs" / "hoff-off.json"
            hp_off.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "handoff_id": "hoff-off",
                        "lifecycle_state": "ARCHIVED",
                        "backup_packet_path": str(bp_off),
                        "updated_at": old_iso,
                    }
                ),
                encoding="utf-8",
            )
            os.utime(hp_off, (old_ts, old_ts))
            rc_off, out_off, _, err_off = _run_hook(
                {
                    "hookEventName": "SessionStart",
                    "conversationId": "conv-prune-off-001",
                    "modelName": "gemini-4-neon-high",
                },
                env_overrides={"PLUGIN_DATA": str(plugin_data_off)},
            )
            self.assertEqual((rc_off, out_off, err_off), (0, {}, ""))
            self.assertTrue(hp_off.exists())
            self.assertTrue(bp_off.exists())

            # 8. Custom retention (7 days): 10-day ARCHIVED pruned, 3-day ARCHIVED kept
            plugin_data_7d = root / "plugin_data_7d"
            _write_config(plugin_data_7d, {"handoff_retention_days": 7})
            (plugin_data_7d / "handoffs").mkdir(parents=True, exist_ok=True)
            (plugin_data_7d / "backups").mkdir(parents=True, exist_ok=True)
            d10_dt = now - timedelta(days=10)
            d3_dt = now - timedelta(days=3)
            for hid, dt_obj in (("hoff-10d", d10_dt), ("hoff-3d", d3_dt)):
                bp_c = plugin_data_7d / "backups" / f"{hid}.md"
                bp_c.write_text(f"# {hid}\n", encoding="utf-8")
                os.utime(bp_c, (dt_obj.timestamp(), dt_obj.timestamp()))
                hp_c = plugin_data_7d / "handoffs" / f"{hid}.json"
                hp_c.write_text(
                    json.dumps(
                        {
                            "schema_version": 2,
                            "handoff_id": hid,
                            "lifecycle_state": "ARCHIVED",
                            "backup_packet_path": str(bp_c),
                            "updated_at": handoff_core.format_utc_z(dt_obj),
                        }
                    ),
                    encoding="utf-8",
                )
                os.utime(hp_c, (dt_obj.timestamp(), dt_obj.timestamp()))
            rc_7d, out_7d, _, err_7d = _run_hook(
                {
                    "hookEventName": "SessionStart",
                    "conversationId": "conv-prune-7d-001",
                    "modelName": "gemini-4-neon-high",
                },
                env_overrides={"PLUGIN_DATA": str(plugin_data_7d)},
            )
            self.assertEqual((rc_7d, out_7d, err_7d), (0, {}, ""))
            self.assertFalse((plugin_data_7d / "handoffs" / "hoff-10d.json").exists())
            self.assertFalse((plugin_data_7d / "backups" / "hoff-10d.md").exists())
            self.assertTrue((plugin_data_7d / "handoffs" / "hoff-3d.json").exists())
            self.assertTrue((plugin_data_7d / "backups" / "hoff-3d.md").exists())


if __name__ == "__main__":
    unittest.main()
