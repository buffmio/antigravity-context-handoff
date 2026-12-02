from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "context-handoff" / "scripts"
HOOK_SCRIPT = REPO_ROOT / "hooks" / "context_health.py"
HOOKS_JSON = REPO_ROOT / "hooks.json"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import handoff_core  # noqa: E402


def _run_hook(
    payload: dict | list | str,
    *,
    env_overrides: dict[str, str | None] | None = None,
    cwd: Path | None = None,
) -> tuple[int, dict, str, str]:
    stdin_text = payload if isinstance(payload, str) else json.dumps(payload)
    env = os.environ.copy()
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


def _append_jsonl(path: Path, entries: list[dict | str], *, trailing_newline: bool = True) -> None:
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


class TestContextHealthHook(unittest.TestCase):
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

    def test_session_start_initializes_state_and_prunes_30_day_stale_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            sessions_dir = plugin_data / "sessions"
            sessions_dir.mkdir(parents=True, exist_ok=True)

            now = datetime.now(timezone.utc)
            stale_ts = (now - timedelta(days=35)).isoformat().replace("+00:00", "Z")
            recent_ts = (now - timedelta(days=5)).isoformat().replace("+00:00", "Z")

            stale_file = sessions_dir / ("a" * 64 + ".json")
            recent_file = sessions_dir / ("b" * 64 + ".json")
            stale_file.write_text(
                json.dumps({"schema_version": 1, "updated_at": stale_ts}),
                encoding="utf-8",
            )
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
            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            self.assertEqual(out, {})

            self.assertFalse(stale_file.exists(), "35-day-old stale file should be pruned")
            self.assertTrue(recent_file.exists(), "5-day-old recent file must be kept")

            expected_state_path = handoff_core.session_state_path(plugin_data, conv_id)
            self.assertTrue(expected_state_path.is_file())
            state = json.loads(expected_state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["schema_version"], 1)
            self.assertEqual(state["byte_offset"], 0)
            self.assertEqual(state["compactions"], 0)
            self.assertEqual(state["last_level"], 0)
            self.assertEqual(state["turns_since_notice"], 0)
            self.assertEqual(state["model"], "gemini-4-hydrogen-tiered-high")
            self.assertIn("updated_at", state)

    def test_pre_invocation_incremental_tail_and_incomplete_trailing_line(self) -> None:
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

            # Append an incomplete 3rd line without a trailing newline
            partial_line3 = '{"step_index": 3, "type": "PLANNER_RESPONSE", "input_tokens": 30'
            _append_jsonl(transcript, [partial_line3], trailing_newline=False)

            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "modelName": "gemini-4-hydrogen",
                    "invocationNum": 1,
                    "lastUserInput": "step one",
                },
                env_overrides={"PLUGIN_DATA": str(plugin_data)},
            )
            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            self.assertEqual(out, {})

            state_path = handoff_core.session_state_path(plugin_data, conv_id)
            state1 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state1["byte_offset"], complete_offset)
            self.assertEqual(state1["last_step_index"], 2)
            self.assertEqual(state1["last_context_tokens"], 20_000)

            # Complete the 3rd line on disk and invoke again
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
                    "invocationNum": 1,
                    "lastUserInput": "step two",
                },
                env_overrides={"PLUGIN_DATA": str(plugin_data)},
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(err2, "")
            self.assertEqual(out2, {})

            state2 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state2["byte_offset"], full_size)
            self.assertEqual(state2["last_step_index"], 3)
            self.assertEqual(state2["last_context_tokens"], 40_000)
            self.assertEqual(state2["peak_context_tokens"], 40_000)

    def test_pre_invocation_threshold_escalation_l1_and_l2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            conv_id = "conv-thresh-001"
            transcript = Path(tmp) / "transcript.jsonl"
            env = {
                "PLUGIN_DATA": str(plugin_data),
                "AGY_HANDOFF_CONTEXT_WINDOW": "100000",
            }

            # 84,000 -> silent
            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 44_000,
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
                    "invocationNum": 1,
                    "lastUserInput": "turn 1",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err, out), (0, "", {}))

            # 86,000 (86%) -> L1
            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 46_000,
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
                    "invocationNum": 1,
                    "lastUserInput": "turn 2",
                },
                env_overrides=env,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            self.assertIn("injectSteps", out)
            sys_msg_obj = out["injectSteps"][0]["systemMessage"]
            self.assertTrue(
                sys_msg_obj["systemMessage"].startswith("CONTEXT HANDOFF HEALTH CHECK")
            )
            self.assertLessEqual(len(sys_msg_obj["systemMessage"]), 900)
            self.assertIn("86000", sys_msg_obj["systemMessage"].replace(",", ""))
            self.assertNotIn("metadata", sys_msg_obj)

            # 88,000 -> stays silent (already at L1)
            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 48_000,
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
                    "invocationNum": 1,
                    "lastUserInput": "turn 3",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err, out), (0, "", {}))

            # 96,000 (96%) -> L2 with metadata.user_markdown
            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 4,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 56_000,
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
                    "invocationNum": 1,
                    "lastUserInput": "turn 4",
                },
                env_overrides=env,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            self.assertIn("injectSteps", out)
            l2_obj = out["injectSteps"][0]["systemMessage"]
            self.assertTrue(
                l2_obj["systemMessage"].startswith("CONTEXT HANDOFF HEALTH CHECK")
            )
            self.assertLessEqual(len(l2_obj["systemMessage"]), 900)
            self.assertIn("metadata", l2_obj)
            user_md = l2_obj["metadata"]["user_markdown"]
            self.assertIsInstance(user_md, str)
            self.assertTrue(user_md.strip())
            self.assertNotIn("\n", user_md.strip())

    def test_compaction_escalation_1st_3rd_and_4th_no_re_escalate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            conv_id = "conv-compact-001"
            transcript = Path(tmp) / "transcript.jsonl"
            env = {
                "PLUGIN_DATA": str(plugin_data),
                "AGY_HANDOFF_CONTEXT_WINDOW": None,
            }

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
                        "invocationNum": 1,
                        "lastUserInput": turn,
                    },
                    env_overrides=env,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(err, "")
                return out

            self.assertEqual(_send_tokens(1, 80_000, "t1"), {})

            # 1st compaction drop -> L1
            out1 = _send_tokens(2, 30_000, "t2")
            self.assertIn("injectSteps", out1)
            self.assertNotIn("metadata", out1["injectSteps"][0]["systemMessage"])

            # Climb back and 2nd drop -> silent
            self.assertEqual(_send_tokens(3, 80_000, "t3"), {})
            self.assertEqual(_send_tokens(4, 30_000, "t4"), {})

            # Climb back and 3rd drop -> L2
            self.assertEqual(_send_tokens(5, 80_000, "t5"), {})
            out3 = _send_tokens(6, 30_000, "t6")
            self.assertIn("injectSteps", out3)
            self.assertIn("metadata", out3["injectSteps"][0]["systemMessage"])
            self.assertIn("user_markdown", out3["injectSteps"][0]["systemMessage"]["metadata"])

            # Climb back and 4th drop -> silent (no immediate re-escalation)
            self.assertEqual(_send_tokens(7, 80_000, "t7"), {})
            self.assertEqual(_send_tokens(8, 30_000, "t8"), {})

            state = json.loads(
                handoff_core.session_state_path(plugin_data, conv_id).read_text(encoding="utf-8")
            )
            self.assertEqual(state["compactions"], 4)
            self.assertEqual(state["last_level"], 2)
            self.assertIsNone(state["context_window"])
            self.assertIsNone(state["context_ratio"])

    def test_8_turn_throttle_ignores_multi_tool_steps_in_same_user_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            conv_id = "conv-throttle-001"
            transcript = Path(tmp) / "transcript.jsonl"
            env = {
                "PLUGIN_DATA": str(plugin_data),
                "AGY_HANDOFF_CONTEXT_WINDOW": "100000",
            }
            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 86_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )

            # Trigger L1 on turn-0
            rc, out0, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "modelName": "custom-model",
                    "invocationNum": 1,
                    "lastUserInput": "turn-0",
                },
                env_overrides=env,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            self.assertIn("injectSteps", out0)

            # 10 multi-tool calls in the SAME user turn (invocationNum 2..11) -> all silent
            for inv in range(2, 12):
                rc, out_step, _, err = _run_hook(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": conv_id,
                        "transcriptPath": str(transcript),
                        "modelName": "custom-model",
                        "invocationNum": inv,
                        "lastUserInput": "turn-0",
                    },
                    env_overrides=env,
                )
                self.assertEqual((rc, err, out_step), (0, "", {}))

            # 8 distinct user turns -> silent on 1..7, emits on 8, silent on 9..15, emits on 16
            for turn_idx in range(1, 17):
                rc, out_turn, _, err = _run_hook(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": conv_id,
                        "transcriptPath": str(transcript),
                        "modelName": "custom-model",
                        "invocationNum": 1,
                        "lastUserInput": f"turn-{turn_idx}",
                    },
                    env_overrides=env,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(err, "")
                if turn_idx in (8, 16):
                    self.assertIn("injectSteps", out_turn, f"Expected reminder on turn {turn_idx}")
                else:
                    self.assertEqual(out_turn, {}, f"Expected silence on turn {turn_idx}")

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
                    {
                        "step_index": 1,
                        "type": "USER_INPUT",
                        "content": secret_transcript_prose,
                    },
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
                    "invocationNum": 1,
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
            rc, out, _, err = _run_hook(
                "{not-valid-json",
                env_overrides={"PLUGIN_DATA": str(plugin_data)},
            )
            self.assertEqual((rc, err, out), (0, "", {}))

            # 2. Non-dict JSON ([])
            rc, out, _, err = _run_hook(
                [],
                env_overrides={"PLUGIN_DATA": str(plugin_data)},
            )
            self.assertEqual((rc, err, out), (0, "", {}))

            # 3. Corrupt state file on disk
            conv_id = "conv-corrupt-001"
            state_path = handoff_core.session_state_path(plugin_data, conv_id)
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text("{corrupt state json", encoding="utf-8")
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "invocationNum": 1,
                    "lastUserInput": "hello",
                },
                env_overrides={"PLUGIN_DATA": str(plugin_data)},
            )
            self.assertEqual((rc, err, out), (0, "", {}))
            recovered = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(recovered["schema_version"], 1)

            # 4. Missing PLUGIN_DATA env var (falls back cleanly, exits 0)
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-no-plugin-data",
                    "invocationNum": 1,
                },
                env_overrides={
                    "PLUGIN_DATA": None,
                    "ANTIGRAVITY_APP_DATA_DIR": None,
                    "HOME": str(fake_home),
                },
            )
            self.assertEqual((rc, err, out), (0, "", {}))

            # 5. Read-only PLUGIN_DATA directory (chmod 0500)
            ro_dir = Path(tmp) / "readonly_plugin_data"
            ro_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(ro_dir, 0o500)
            try:
                rc, out, _, err = _run_hook(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "conv-readonly-001",
                        "invocationNum": 1,
                    },
                    env_overrides={"PLUGIN_DATA": str(ro_dir)},
                )
                self.assertEqual((rc, err, out), (0, "", {}))
            finally:
                os.chmod(ro_dir, 0o700)

    def test_session_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            transcript_a = Path(tmp) / "a.jsonl"
            transcript_b = Path(tmp) / "b.jsonl"
            env = {
                "PLUGIN_DATA": str(plugin_data),
                "AGY_HANDOFF_CONTEXT_WINDOW": "100000",
            }

            _append_jsonl(
                transcript_a,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m",
                        "input_tokens": 90_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )
            _append_jsonl(
                transcript_b,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "m",
                        "input_tokens": 10_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )

            rc_a, out_a, _, err_a = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-iso-a",
                    "transcriptPath": str(transcript_a),
                    "modelName": "m",
                    "invocationNum": 1,
                    "lastUserInput": "a1",
                },
                env_overrides=env,
            )
            rc_b, out_b, _, err_b = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-iso-b",
                    "transcriptPath": str(transcript_b),
                    "modelName": "m",
                    "invocationNum": 1,
                    "lastUserInput": "b1",
                },
                env_overrides=env,
            )
            self.assertEqual((rc_a, err_a), (0, ""))
            self.assertEqual((rc_b, err_b), (0, ""))
            self.assertIn("injectSteps", out_a)
            self.assertEqual(out_b, {})

            state_a = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-iso-a").read_text(
                    encoding="utf-8"
                )
            )
            state_b = json.loads(
                handoff_core.session_state_path(plugin_data, "conv-iso-b").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(state_a["last_level"], 1)
            self.assertEqual(state_a["last_context_tokens"], 90_000)
            self.assertEqual(state_b["last_level"], 0)
            self.assertEqual(state_b["last_context_tokens"], 10_000)

    def test_cwd_independence_explicit_compaction_and_truncation_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            transcript = Path(tmp) / "transcript.jsonl"
            conv_id = "conv-cwd-trunc-001"
            env = {
                "PLUGIN_DATA": str(plugin_data),
                "AGY_HANDOFF_CONTEXT_WINDOW": None,
            }

            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "unknown-model",
                        "input_tokens": 20_000,
                        "cache_read_tokens": 0,
                    },
                    {
                        "step_index": 2,
                        "type": "CONTEXT_COMPACTION",
                    },
                ],
            )
            # Run from /tmp (outside repo root) to verify sys.path independence
            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "invocationNum": 1,
                },
                env_overrides=env,
                cwd=Path(tmp),
            )
            self.assertEqual((rc, err), (0, ""))
            self.assertIn("injectSteps", out)

            # Truncate transcript to a smaller file and verify offset resets cleanly
            transcript.write_text(
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "unknown-model",
                        "input_tokens": 5_000,
                        "cache_read_tokens": 0,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            rc2, out2, _, err2 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "invocationNum": 2,
                },
                env_overrides=env,
                cwd=Path(tmp),
            )
            self.assertEqual((rc2, err2, out2), (0, "", {}))
            state = json.loads(
                handoff_core.session_state_path(plugin_data, conv_id).read_text(encoding="utf-8")
            )
            self.assertEqual(state["byte_offset"], transcript.stat().st_size)
            self.assertEqual(state["last_step_index"], 1)
            self.assertEqual(state["last_context_tokens"], 5_000)

    def test_8_turn_throttle_counts_repeated_identical_prompts_and_preserves_hash_on_omitted_input(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            conv_id = "conv-repeat-omit-001"
            transcript = Path(tmp) / "transcript.jsonl"
            env = {
                "PLUGIN_DATA": str(plugin_data),
                "AGY_HANDOFF_CONTEXT_WINDOW": "100000",
            }
            _append_jsonl(
                transcript,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "custom-model",
                        "input_tokens": 86_000,
                        "cache_read_tokens": 0,
                    }
                ],
            )

            # Turn 0 triggers L1
            rc, out0, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "modelName": "custom-model",
                    "invocationNum": 1,
                    "lastUserInput": "continue",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err), (0, ""))
            self.assertIn("injectSteps", out0)

            # Multi-tool follow-ups in the same turn that omit lastUserInput and then repeat it
            # must NOT wipe last_user_input_hash or trigger a false turn increment.
            for inv, include_input in [(2, False), (3, True), (4, False), (5, True)]:
                payload = {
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

            # Repeated identical "continue" prompts with invocationNum == 1 must still count turns
            # and fire the 8-turn throttle on turn 8.
            for turn_idx in range(1, 9):
                rc_t, out_t, _, err_t = _run_hook(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": conv_id,
                        "transcriptPath": str(transcript),
                        "modelName": "custom-model",
                        "invocationNum": 1,
                        "lastUserInput": "continue",
                    },
                    env_overrides=env,
                )
                self.assertEqual((rc_t, err_t), (0, ""))
                if turn_idx == 8:
                    self.assertIn("injectSteps", out_t)
                else:
                    self.assertEqual(out_t, {})

    def test_partial_truncation_reset_and_unicode_line_separators(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plugin_data = Path(tmp) / "plugin_data"
            transcript = Path(tmp) / "transcript.jsonl"
            conv_id = "conv-partial-trunc-001"
            env = {
                "PLUGIN_DATA": str(plugin_data),
                "AGY_HANDOFF_CONTEXT_WINDOW": "100000",
            }
            state_path = handoff_core.session_state_path(plugin_data, conv_id)

            # Include unescaped U+2028/U+2029 inside JSON string to verify split("\n") keeps record intact.
            line1 = (
                '{"step_index": 1, "type": "PLANNER_RESPONSE", "model": "custom-model", '
                '"content": "line\\nsep\u2028and\u2029end", "input_tokens": 10000, "cache_read_tokens": 0}\n'
            )
            line2 = (
                '{"step_index": 2, "type": "PLANNER_RESPONSE", "model": "custom-model", '
                '"input_tokens": 20000, "cache_read_tokens": 0}\n'
            )
            transcript.write_text(line1 + line2, encoding="utf-8")

            rc, out, _, err = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "invocationNum": 1,
                    "lastUserInput": "init",
                },
                env_overrides=env,
            )
            self.assertEqual((rc, err, out), (0, "", {}))
            s1 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(s1["byte_offset"], transcript.stat().st_size)
            self.assertEqual(s1["last_step_index"], 2)
            self.assertEqual(s1["last_context_tokens"], 20_000)

            # 1) Truncate to 0 bytes -> byte_offset must immediately reset to 0.
            transcript.write_text("", encoding="utf-8")
            rc0, out0, _, err0 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "invocationNum": 2,
                },
                env_overrides=env,
            )
            self.assertEqual((rc0, err0, out0), (0, "", {}))
            s0 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(s0["byte_offset"], 0)
            self.assertIsNone(s0["last_step_index"])

            # 2) Write a larger file again, then truncate to a smaller incomplete trailing line (no \n).
            transcript.write_text(line1 + line2, encoding="utf-8")
            _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "invocationNum": 1,
                    "lastUserInput": "refill",
                },
                env_overrides=env,
            )
            transcript.write_text('{"step_index": 1, "type": "PLANNER_RESPONSE"', encoding="utf-8")
            rc_p, out_p, _, err_p = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "invocationNum": 2,
                },
                env_overrides=env,
            )
            self.assertEqual((rc_p, err_p, out_p), (0, "", {}))
            sp = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(sp["byte_offset"], 0)
            self.assertIsNone(sp["last_step_index"])

            # Complete the truncated line and verify it is read from byte 0.
            with open(transcript, "a", encoding="utf-8") as handle:
                handle.write(', "model": "custom-model", "input_tokens": 7000, "cache_read_tokens": 0}\n')
            rc_c, out_c, _, err_c = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": conv_id,
                    "transcriptPath": str(transcript),
                    "invocationNum": 3,
                },
                env_overrides=env,
            )
            self.assertEqual((rc_c, err_c, out_c), (0, "", {}))
            sc = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(sc["byte_offset"], transcript.stat().st_size)
            self.assertEqual(sc["last_step_index"], 1)
            self.assertEqual(sc["last_context_tokens"], 7_000)


if __name__ == "__main__":
    unittest.main()
