from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = (
    Path(__file__).resolve().parent.parent / "skills" / "context-handoff" / "scripts"
)
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import handoff_core  # noqa: E402
import handoff_evidence  # noqa: E402


def _write_jsonl(path: Path, lines: list[dict | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = [
        line if isinstance(line, str) else json.dumps(line, ensure_ascii=False)
        for line in lines
    ]
    path.write_text("\n".join(rendered) + "\n", encoding="utf-8")


class TestHandoffEvidence(unittest.TestCase):
    def test_pure_library_no_cli_and_no_codex_scraping_artifacts(self) -> None:
        self.assertFalse(hasattr(handoff_evidence, "main"))
        self.assertFalse(hasattr(handoff_evidence, "interval"))
        self.assertFalse(hasattr(handoff_evidence, "SAFE_RECEIPT_KEYS"))

        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "plain.jsonl"
            _write_jsonl(
                transcript,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 100,
                        "cache_read_tokens": 50,
                        "output_tokens": 20,
                    }
                ],
            )
            snap = handoff_evidence.snapshot(transcript, conversation_id="conv-pure")
            self.assertNotIn("handoff_events", snap)
            self.assertNotIn("goal_evidence", snap)

    def test_snapshot_computes_real_occupancy_cumulative_totals_and_tool_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conv_id = "conv-abc-123"
            transcript = (
                Path(tmp)
                / "brain"
                / conv_id
                / ".system_generated"
                / "logs"
                / "transcript.jsonl"
            )
            _write_jsonl(
                transcript,
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "created_at": "2026-12-02T10:00:00Z",
                        "content": "Sensitive user prompt prose that must never leak.",
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-02T10:00:05Z",
                        "model": "gemini-4-hydrogen-tiered-high",
                        "input_tokens": 1_000,
                        "cache_read_tokens": 0,
                        "output_tokens": 200,
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": "/a"}},
                            {"name": "run_command", "args": {"CommandLine": "pytest"}},
                        ],
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-02T10:00:10Z",
                        "model": "gemini-4-hydrogen-tiered-high",
                        "input_tokens": 500,
                        "cache_read_tokens": 1_200,
                        "output_tokens": 150,
                    },
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-02T10:00:15Z",
                        "model": "gemini-4-hydrogen-tiered-high",
                        "input_tokens": 300,
                        "cache_read_tokens": 2_000,
                        "output_tokens": 100,
                    },
                ],
            )

            resolved, inferred_id = handoff_evidence.resolve_transcript_path(transcript)
            self.assertEqual(resolved, transcript.resolve())
            self.assertEqual(inferred_id, conv_id)

            with self.assertRaises(ValueError):
                handoff_evidence.resolve_transcript_path(transcript, conversation_id="other-id")
            with self.assertRaises(ValueError):
                handoff_evidence.resolve_transcript_path(transcript, conversation_id="   ")

            outside = Path(tmp) / "outside.jsonl"
            _write_jsonl(outside, [])
            with self.assertRaises(ValueError):
                handoff_evidence.resolve_transcript_path(outside)
            with self.assertRaises(ValueError):
                handoff_evidence.resolve_transcript_path(Path(tmp) / "missing.jsonl", "conv-1")

            snap = handoff_evidence.snapshot(transcript)
            self.assertEqual(snap["conversation_id"], conv_id)
            self.assertEqual(snap["accounting_basis"], handoff_core.ACCOUNTING_BASIS)
            self.assertEqual(
                snap["accounting_basis"],
                "antigravity.transcript.planner_response.v1",
            )
            self.assertEqual(snap["model"], "gemini-4-hydrogen-tiered-high")
            self.assertEqual(snap["compactions"], 0)
            self.assertEqual(snap["tool_calls"], 2)
            self.assertEqual(snap["planner_steps"], 3)
            self.assertEqual(snap["steps_observed"], 4)
            self.assertEqual(snap["last_step_index"], 3)
            self.assertEqual(snap["latest_context_tokens"], 2_400)
            self.assertEqual(snap["peak_context_tokens"], 2_400)
            self.assertIsNone(snap["savings_percent"])
            self.assertEqual(
                snap["savings_status"],
                "unproven: no equivalent accepted-work control",
            )

            usage = snap["usage"]
            self.assertEqual(tuple(usage.keys()), handoff_evidence.USAGE_FIELDS)
            self.assertEqual(usage["uncached_input_tokens"], 1_800)
            self.assertEqual(usage["cached_input_tokens"], 3_200)
            self.assertEqual(usage["input_tokens"], 5_000)
            self.assertEqual(usage["output_tokens"], 450)
            self.assertEqual(usage["total_tokens"], 5_450)
            self.assertNotIn("Sensitive user prompt prose", json.dumps(snap))

    def test_snapshot_missing_optional_fields_remain_null(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "transcript.jsonl"
            _write_jsonl(
                transcript,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "timestamp": "2026-12-02T10:00:00Z",
                        "input_tokens": 1_000,
                        "cache_read_tokens": 500,
                        "output_tokens": 100,
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "timestamp": "2026-12-02T10:00:10Z",
                        "input_tokens": 400,
                        "output_tokens": 50,
                    },
                ],
            )

            snap = handoff_evidence.snapshot(transcript, conversation_id="conv-missing-cache")
            usage = snap["usage"]
            self.assertEqual(usage["uncached_input_tokens"], 1_400)
            self.assertIsNone(usage["cached_input_tokens"])
            self.assertIsNone(usage["input_tokens"])
            self.assertEqual(usage["output_tokens"], 150)
            self.assertIsNone(usage["total_tokens"])
            self.assertEqual(snap["peak_context_tokens"], 1_600)
            self.assertIsNone(snap["latest_context_tokens"])

    def test_ledger_and_snapshot_fail_closed_on_invalid_counters_and_structure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cases: list[tuple[str, list[dict | str]]] = [
                (
                    "truncated",
                    [
                        {"step_index": 0, "type": "USER_INPUT", "content": "hi"},
                        '{"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 10',
                    ],
                ),
                (
                    "bool_counter",
                    [
                        {
                            "step_index": 0,
                            "type": "PLANNER_RESPONSE",
                            "input_tokens": True,
                            "cache_read_tokens": 0,
                            "output_tokens": 10,
                        }
                    ],
                ),
                (
                    "neg_counter",
                    [
                        {
                            "step_index": 0,
                            "type": "PLANNER_RESPONSE",
                            "input_tokens": -1,
                            "cache_read_tokens": 0,
                            "output_tokens": 10,
                        }
                    ],
                ),
                (
                    "non_mono",
                    [
                        {"step_index": 5, "type": "USER_INPUT"},
                        {
                            "step_index": 3,
                            "type": "PLANNER_RESPONSE",
                            "input_tokens": 10,
                            "cache_read_tokens": 0,
                            "output_tokens": 5,
                        },
                    ],
                ),
                (
                    "duplicate_planner_step_index",
                    [
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "input_tokens": 10,
                            "cache_read_tokens": 0,
                            "output_tokens": 5,
                        },
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "input_tokens": 10,
                            "cache_read_tokens": 0,
                            "output_tokens": 5,
                        },
                    ],
                ),
                ("bool_step_index", [{"step_index": True, "type": "USER_INPUT"}]),
                ("neg_step_index", [{"step_index": -1, "type": "USER_INPUT"}]),
                ("non_dict", ["[1, 2, 3]"]),
                ("bad_step_type", [{"step_index": 0, "type": 123}]),
                ("bad_tool_calls_type", [{"step_index": 0, "type": "PLANNER_RESPONSE", "tool_calls": "not-a-list"}]),
                ("bad_tool_call_item", [{"step_index": 0, "type": "PLANNER_RESPONSE", "tool_calls": ["not-a-dict"]}]),
                ("bad_timestamp_type", [{"step_index": 0, "type": "USER_INPUT", "timestamp": 12345}]),
            ]
            for name, lines in cases:
                with self.subTest(case=name):
                    p = Path(tmp) / f"{name}.jsonl"
                    _write_jsonl(p, lines)
                    with self.assertRaises(ValueError):
                        handoff_evidence.snapshot(p, conversation_id=f"c-{name}")

            # Antigravity can re-emit non-token steps (e.g. USER_INPUT) at the same step_index; deduplicate safely.
            dup_user = Path(tmp) / "dup_user_input.jsonl"
            _write_jsonl(
                dup_user,
                [
                    {"step_index": 1, "type": "USER_INPUT", "created_at": "2026-12-04T06:19:31Z"},
                    {"step_index": 1, "type": "USER_INPUT", "created_at": "2026-12-04T06:19:45Z"},
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 100,
                        "cache_read_tokens": 400,
                        "output_tokens": 25,
                    },
                ],
            )
            snap_dup = handoff_evidence.snapshot(dup_user, conversation_id="c-dup-user")
            self.assertEqual(snap_dup["steps_observed"], 2)
            self.assertEqual(snap_dup["latest_context_tokens"], 525)
            self.assertEqual(snap_dup["last_step_index"], 2)

            # Antigravity Revert/Rewind appends a new USER_INPUT starting at an earlier step_index.
            rewind_tr = Path(tmp) / "rewind.jsonl"
            _write_jsonl(
                rewind_tr,
                [
                    {"step_index": 241, "type": "USER_INPUT", "created_at": "2026-12-07T03:17:08Z"},
                    {
                        "step_index": 242,
                        "type": "PLANNER_RESPONSE",
                        "status": "CANCELED",
                        "input_tokens": 200,
                        "cache_read_tokens": 800,
                        "output_tokens": 50,
                        "created_at": "2026-12-07T03:17:09Z",
                    },
                    {"step_index": 241, "type": "USER_INPUT", "created_at": "2026-12-07T03:18:47Z"},
                    {
                        "step_index": 242,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "input_tokens": 300,
                        "cache_read_tokens": 900,
                        "output_tokens": 60,
                        "created_at": "2026-12-07T03:18:48Z",
                    },
                ],
            )
            snap_rewind = handoff_evidence.snapshot(rewind_tr, conversation_id="c-rewind")
            self.assertEqual(snap_rewind["planner_steps"], 2)
            self.assertEqual(snap_rewind["latest_context_tokens"], 1_260)
            self.assertEqual(snap_rewind["usage"]["input_tokens"], 2200)
            self.assertEqual(snap_rewind["usage"]["output_tokens"], 110)
            self.assertEqual(snap_rewind["last_step_index"], 242)

            # Rewind from 150k down to 60k on an earlier step_index must NOT be miscounted as compaction.
            rewind_drop_tr = Path(tmp) / "rewind_drop.jsonl"
            _write_jsonl(
                rewind_drop_tr,
                [
                    {
                        "step_index": 240,
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 30_000,
                        "cache_read_tokens": 120_000,
                        "output_tokens": 200,
                    },
                    {"step_index": 200, "type": "USER_INPUT"},
                    {
                        "step_index": 201,
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 10_000,
                        "cache_read_tokens": 50_000,
                        "output_tokens": 100,
                    },
                ],
            )
            snap_rewind_drop = handoff_evidence.snapshot(rewind_drop_tr, conversation_id="c-rewind-drop")
            self.assertEqual(snap_rewind_drop["compactions"], 0)
            self.assertEqual(snap_rewind_drop["latest_context_tokens"], 60_100)
            self.assertEqual(snap_rewind_drop["peak_context_tokens"], 150_200)

    def test_compaction_heuristic_explicit_checkpoint_dedup_and_cancelled_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "checkpoint.jsonl"
            _write_jsonl(
                transcript,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 10_000,
                        "cache_read_tokens": 150_000,
                        "output_tokens": 100,
                    },
                    {
                        "step_index": 1,
                        "type": "CHECKPOINT",
                        "status": "DONE",
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 5_000,
                        "cache_read_tokens": 25_000,
                        "output_tokens": 80,
                    },
                    {
                        "step_index": 3,
                        "type": "CHECKPOINT",
                        "status": "CANCELLED",
                    },
                    {
                        "step_index": 4,
                        "type": "CHECKPOINT",
                        "status": "FAILED",
                    },
                    {
                        "step_index": 5,
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 20_000,
                        "cache_read_tokens": 60_000,
                        "output_tokens": 90,
                    },
                    {
                        # Heuristic drop: 80k -> 30k (<= 65% and prev >= 50k)
                        "step_index": 6,
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 10_000,
                        "cache_read_tokens": 20_000,
                        "output_tokens": 50,
                    },
                    {
                        "step_index": 7,
                        "type": "CONTEXT_COMPACTION",
                    },
                ],
            )
            snap = handoff_evidence.snapshot(transcript, conversation_id="conv-ckpt")
            # 1) step 1 DONE CHECKPOINT (deduped with step 2 drop)
            # 2) step 6 heuristic drop 80k -> 30k
            # 3) step 7 explicit CONTEXT_COMPACTION
            # CANCELLED & FAILED checkpoints ignored
            self.assertEqual(snap["compactions"], 3)
            self.assertEqual(snap["peak_context_tokens"], 160_100)
            self.assertEqual(snap["latest_context_tokens"], 30_050)

    def test_snapshot_until_timezone_cutoff_fractional_seconds_and_created_at_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "tz.jsonl"
            _write_jsonl(
                transcript,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "timestamp": "2026-10-15T09:59:59.000Z",
                        "input_tokens": 100,
                        "cache_read_tokens": 200,
                        "output_tokens": 50,
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "timestamp": None,
                        "created_at": "2026-10-15T09:59:59.999Z",
                        "input_tokens": 150,
                        "cache_read_tokens": 250,
                        "output_tokens": 60,
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "timestamp": "2026-10-15T10:00:00.500Z",
                        "input_tokens": 400,
                        "cache_read_tokens": 600,
                        "output_tokens": 90,
                    },
                    {
                        # No timestamp after cutoff -> skipped as past_cutoff
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 999,
                        "cache_read_tokens": 999,
                        "output_tokens": 99,
                    },
                ],
            )

            # 18:00:00+08:00 == 10:00:00Z -> includes steps 0 & 1, excludes steps 2 & 3
            start_snap = handoff_evidence.snapshot(
                transcript,
                conversation_id="conv-tz",
                until="2026-10-15T18:00:00+08:00",
            )
            self.assertEqual(start_snap["cutoff"], "2026-10-15T10:00:00Z")
            self.assertEqual(start_snap["planner_steps"], 2)
            self.assertEqual(start_snap["usage"]["uncached_input_tokens"], 250)
            self.assertEqual(start_snap["usage"]["cached_input_tokens"], 450)
            self.assertEqual(start_snap["usage"]["input_tokens"], 700)
            self.assertEqual(start_snap["usage"]["output_tokens"], 110)
            self.assertEqual(start_snap["usage"]["total_tokens"], 810)

            end_snap = handoff_evidence.snapshot(
                transcript,
                conversation_id="conv-tz",
                until="2026-10-15T10:00:01Z",
            )
            self.assertEqual(end_snap["planner_steps"], 4)
            self.assertEqual(end_snap["usage"]["uncached_input_tokens"], 1_649)
            self.assertEqual(end_snap["usage"]["cached_input_tokens"], 2_049)
            self.assertEqual(end_snap["usage"]["input_tokens"], 3_698)
            self.assertEqual(end_snap["usage"]["output_tokens"], 299)
            self.assertEqual(end_snap["usage"]["total_tokens"], 3_997)
            self.assertIsNone(end_snap["savings_percent"])

    def test_aggregate_usage_dedups_rejects_mixed_basis_invalid_counts_and_empty(self) -> None:
        # Empty list fails closed
        empty_payload, empty_code = handoff_evidence.aggregate_usage([])
        self.assertEqual(empty_code, 1)
        self.assertFalse(empty_payload["valid"])
        self.assertIsNone(empty_payload["savings_percent"])

        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "brain" / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
            p2 = Path(tmp) / "brain" / "conv-2" / ".system_generated" / "logs" / "transcript.jsonl"
            p2_dup_id = (
                Path(tmp) / "mirror" / "brain" / "conv-2" / ".system_generated" / "logs" / "transcript.jsonl"
            )
            _write_jsonl(
                p1,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 100,
                        "cache_read_tokens": 200,
                        "output_tokens": 30,
                        "tool_calls": [{"name": "read_file"}],
                    }
                ],
            )
            _write_jsonl(
                p2,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 400,
                        "cache_read_tokens": 100,
                        "output_tokens": 70,
                        "tool_calls": [{"name": "run_command"}, {"name": "edit_file"}],
                    }
                ],
            )
            _write_jsonl(
                p2_dup_id,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 400,
                        "cache_read_tokens": 100,
                        "output_tokens": 70,
                    }
                ],
            )

            ok_payload, ok_code = handoff_evidence.aggregate_usage([p1, p2])
            self.assertEqual(ok_code, 0)
            self.assertTrue(ok_payload["valid"])
            self.assertEqual(ok_payload["session_count"], 2)
            self.assertEqual(ok_payload["accounting_basis"], handoff_core.ACCOUNTING_BASIS)
            self.assertEqual(ok_payload["usage"]["uncached_input_tokens"], 500)
            self.assertEqual(ok_payload["usage"]["cached_input_tokens"], 300)
            self.assertEqual(ok_payload["usage"]["input_tokens"], 800)
            self.assertEqual(ok_payload["usage"]["output_tokens"], 100)
            self.assertEqual(ok_payload["usage"]["total_tokens"], 900)
            self.assertEqual(ok_payload["tool_calls"], 3)
            self.assertEqual(ok_payload["compactions"], 0)
            self.assertIsNone(ok_payload["savings_percent"])
            self.assertEqual(
                ok_payload["savings_status"],
                "unproven: no equivalent accepted-work control",
            )

            # Duplicate path fails
            dup_path_payload, dup_path_code = handoff_evidence.aggregate_usage([p1, p1])
            self.assertEqual(dup_path_code, 1)
            self.assertFalse(dup_path_payload["valid"])
            self.assertTrue(dup_path_payload["errors"])

            # Duplicate conversation_id across distinct paths fails
            dup_id_payload, dup_id_code = handoff_evidence.aggregate_usage([p2, p2_dup_id])
            self.assertEqual(dup_id_code, 1)
            self.assertFalse(dup_id_payload["valid"])
            self.assertTrue(dup_id_payload["errors"])

            # Missing transcript fails closed
            bad_payload, bad_code = handoff_evidence.aggregate_usage([p1, Path(tmp) / "missing.jsonl"])
            self.assertEqual(bad_code, 1)
            self.assertFalse(bad_payload["valid"])
            self.assertIsNone(bad_payload["savings_percent"])
            self.assertIsNone(bad_payload["usage"]["total_tokens"])

            # Mixed accounting_basis fails
            real_snapshot = handoff_evidence.snapshot

            def _mixed_snapshot(path: str | Path, **kwargs: object) -> dict:
                res = real_snapshot(path, **kwargs)
                if Path(path).resolve() == p2.resolve():
                    res["accounting_basis"] = "other.basis.v0"
                return res

            with mock.patch("handoff_evidence.snapshot", side_effect=_mixed_snapshot):
                mixed_payload, mixed_code = handoff_evidence.aggregate_usage([p1, p2])
            self.assertEqual(mixed_code, 1)
            self.assertFalse(mixed_payload["valid"])
            self.assertTrue(mixed_payload["errors"])

            # Invalid compactions / tool_calls in snapshot fail closed
            for bad_field, bad_val in (("compactions", True), ("tool_calls", -1)):
                def _bad_snap(path: str | Path, bf=bad_field, bv=bad_val, **kwargs: object) -> dict:
                    res = real_snapshot(path, **kwargs)
                    res[bf] = bv
                    return res

                with mock.patch("handoff_evidence.snapshot", side_effect=_bad_snap):
                    payload, code = handoff_evidence.aggregate_usage([p1])
                self.assertEqual(code, 1)
                self.assertFalse(payload["valid"])

    def test_cancelled_no_token_planner_ignored_until_consistency_and_aggregate_oserror_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. CANCELLED / FAILED PLANNER_RESPONSE with no token counters must NOT poison missing_* or occupancy
            tr_cancel = root / "cancelled_no_tokens.jsonl"
            _write_jsonl(
                tr_cancel,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "input_tokens": 1_000,
                        "cache_read_tokens": 2_000,
                        "output_tokens": 100,
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "status": "CANCELLED",
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "status": "FAILED",
                    },
                ],
            )
            snap_c = handoff_evidence.snapshot(tr_cancel, conversation_id="conv-cancel-clean")
            self.assertEqual(snap_c["planner_steps"], 1)
            self.assertEqual(snap_c["latest_context_tokens"], 3_100)
            self.assertEqual(snap_c["usage"]["input_tokens"], 3_000)
            self.assertEqual(snap_c["usage"]["output_tokens"], 100)
            self.assertEqual(snap_c["usage"]["total_tokens"], 3_100)

            # 2. until cutoff consistency: duplicate/non-monotonic steps AFTER cutoff still fail closed,
            # and duplicate non-token steps past cutoff trip past_cutoff
            tr_until_bad = root / "until_dup_after.jsonl"
            _write_jsonl(
                tr_until_bad,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "timestamp": "2026-10-15T09:00:00Z",
                        "input_tokens": 100,
                        "cache_read_tokens": 200,
                        "output_tokens": 10,
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "timestamp": "2026-10-15T11:00:00Z",
                        "input_tokens": 100,
                        "cache_read_tokens": 200,
                        "output_tokens": 10,
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "timestamp": "2026-10-15T11:05:00Z",
                        "input_tokens": 100,
                        "cache_read_tokens": 200,
                        "output_tokens": 10,
                    },
                ],
            )
            with self.assertRaises(ValueError):
                handoff_evidence.snapshot(
                    tr_until_bad,
                    conversation_id="conv-until-dup",
                    until="2026-10-15T10:00:00Z",
                )

            tr_until_dup_user = root / "until_dup_user.jsonl"
            _write_jsonl(
                tr_until_dup_user,
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "timestamp": "2026-10-15T09:00:00Z",
                    },
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "timestamp": "2026-10-15T11:00:00Z",
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 500,
                        "cache_read_tokens": 500,
                        "output_tokens": 50,
                    },
                ],
            )
            snap_du = handoff_evidence.snapshot(
                tr_until_dup_user,
                conversation_id="conv-until-dup-user",
                until="2026-10-15T10:00:00Z",
            )
            self.assertEqual(snap_du["planner_steps"], 0)
            self.assertEqual(snap_du["usage"]["total_tokens"], 0)

            # 3. aggregate_usage fails closed when Path.resolve raises OSError
            with mock.patch.object(Path, "resolve", side_effect=OSError("symlink loop")):
                err_payload, err_code = handoff_evidence.aggregate_usage([root / "a.jsonl"])
            self.assertEqual(err_code, 1)
            self.assertFalse(err_payload["valid"])
            self.assertTrue(err_payload["errors"])
            self.assertIn("symlink loop", err_payload["errors"][0]["error"])
            self.assertIsNone(err_payload["usage"]["total_tokens"])
            self.assertIsNone(err_payload["savings_percent"])

            # 4. Model switch drop is NOT counted as a compaction (matches hook parity)
            tr_model_switch = root / "model_switch.jsonl"
            _write_jsonl(
                tr_model_switch,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "model": "model-a",
                        "input_tokens": 100_000,
                        "cache_read_tokens": 0,
                        "output_tokens": 200,
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "model": "model-b",
                        "input_tokens": 60_000,
                        "cache_read_tokens": 0,
                        "output_tokens": 200,
                    },
                ],
            )
            snap_ms = handoff_evidence.snapshot(
                tr_model_switch, conversation_id="conv-model-switch"
            )
            self.assertEqual(snap_ms["compactions"], 0)
            self.assertEqual(snap_ms["model"], "model-b")


if __name__ == "__main__":
    unittest.main()
