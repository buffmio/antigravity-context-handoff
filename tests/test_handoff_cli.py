from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = (
    Path(__file__).resolve().parent.parent / "skills" / "context-handoff" / "scripts"
)
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import handoff_core  # noqa: E402


def _make_valid_packet(
    *,
    goal: str = "Implement the handoff core engine safely and cleanly.",
    criteria: str = "- All unit tests pass without warnings.",
    reply_language: str = "English",
    locale_tz: str = "UTC",
    path: str = "/workspace/project",
    goal_status: str = "active",
    completed: str = "- VERIFIED — Core primitives tested via unittest.",
    unverified: str = "- UNVERIFIED — End-to-end integration pending.",
    extra_body: str = "",
) -> str:
    sections = [
        "# Context Handoff Packet",
        "",
        "- Created: 2026-12-02T13:00:00Z",
        "- Handoff ID: hoff-test-001",
        "- Chain ID: chain-test-001",
        "- Source conversation: conv-src-001",
        "- Source project: proj-test-001",
        "",
        "## Goal",
        goal,
        "",
        "## Acceptance criteria",
        criteria,
        "",
        "## Communication preferences",
        f"- Reply language: {reply_language}",
        f"- Locale or time zone: {locale_tz}",
        "",
        "## Applicable constraints",
        "- Pure Python 3 stdlib only; explicit UTF-8 I/O.",
        "",
        "## Workspace identity",
        f"- Path: {path}",
        "- Source workspace kind: primary git checkout",
        "- Destination compatibility: compatible",
        "- Repository or artifact: antigravity-context-handoff",
        "- Branch and HEAD, or equivalent identity: feat/antigravity-context-handoff @ 1e94575",
        "- Working-state summary and hash when applicable: clean @ e3b0c442",
        "",
        "## Source lifecycle",
        f"- Goal status: {goal_status}",
        "- Source archival authorization: authorized after verified handshake",
        "- Source closure status: open pending handoff",
        "",
        "## Goal continuity",
        "- Objective: Complete Task 1 and verify all unit tests.",
        "- Goal authorization: user-approved task plan",
        "- Remaining budget: 1 session",
        "- Resume policy: continue from Next action after sentinel check",
        "",
        "## Authorization and permissions",
        "- Authorized scope and evidence: workspace read/write granted",
        "- Pending approvals and exclusions: none",
        "- Runtime permissions: standard workspace permissions",
        "- Destination permission check: match source workspace permissions",
        "",
        "## Handoff accounting",
        "- Chain and prior transfer: chain-test-001; prior transfer: none",
        "- Trigger evidence: context utilization >= 85%",
        "- Usage evidence: 120000 input / 4000 output tokens",
        "- Comparable baseline: none",
        "",
        "## Completed and verified",
        completed,
        "",
        "## Unverified and open",
        unverified,
        "",
        "## Failures and discarded approaches",
        "- None so far." + (f"\n{extra_body}" if extra_body else ""),
        "",
        "## Next action",
        "- Run destination verification sentinel and proceed with Task 2.",
        "",
        "## Destination sentinel",
        "- Confirm cwd matches Path and run python3 -m unittest discover -s tests -v.",
        "",
        "## Recovery",
        "- Source remains intact: yes, archived only after handshake confirmation",
        "- Backup packet: /tmp/backup-hoff-test-001.md (source recovery only; do not open from destination)",
    ]
    return "\n".join(sections) + "\n"


class TestHandoffCore(unittest.TestCase):
    def test_resolve_plugin_data_dir_priority(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "PLUGIN_DATA": "/tmp/custom-plugin-data",
                "ANTIGRAVITY_APP_DATA_DIR": "/tmp/custom-app-data",
            },
            clear=False,
        ):
            self.assertEqual(
                handoff_core.resolve_plugin_data_dir(),
                Path("/tmp/custom-plugin-data"),
            )

        with mock.patch.dict(
            os.environ,
            {"ANTIGRAVITY_APP_DATA_DIR": "/tmp/custom-app-data"},
            clear=False,
        ):
            os.environ.pop("PLUGIN_DATA", None)
            self.assertEqual(
                handoff_core.resolve_plugin_data_dir(),
                Path("/tmp/custom-app-data/plugin_data/context-handoff"),
            )

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PLUGIN_DATA", None)
            os.environ.pop("ANTIGRAVITY_APP_DATA_DIR", None)
            self.assertEqual(
                handoff_core.resolve_plugin_data_dir(),
                Path.home()
                / ".gemini"
                / "antigravity"
                / "plugin_data"
                / "context-handoff",
            )

    def test_locked_update_json_preserves_concurrent_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "state.json"
            barrier = threading.Barrier(2)
            errors: list[BaseException] = []

            def worker(key: str, value: str) -> None:
                try:
                    barrier.wait(timeout=5)
                    for idx in range(10):
                        def updater(data: dict[str, object], k=key, v=value, i=idx) -> dict[str, object]:
                            out = dict(data)
                            out[f"{k}_{i}"] = v
                            return out

                        handoff_core.locked_update_json(target, updater)
                except BaseException as exc:  # pragma: no cover - diagnostic
                    errors.append(exc)

            t1 = threading.Thread(target=worker, args=("alpha", "one"))
            t2 = threading.Thread(target=worker, args=("beta", "two"))
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)

            self.assertEqual(errors, [])
            loaded = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(len(loaded), 20)
            for idx in range(10):
                self.assertEqual(loaded[f"alpha_{idx}"], "one")
                self.assertEqual(loaded[f"beta_{idx}"], "two")

    def test_parse_iso_utc_handles_z_offsets_and_fractional_seconds(self) -> None:
        dt_frac = handoff_core.parse_iso_utc("2026-10-15T10:00:00.500Z")
        dt_whole = handoff_core.parse_iso_utc("2026-10-15T10:00:00Z")
        dt_offset = handoff_core.parse_iso_utc("2026-10-15T18:00:00+08:00")

        self.assertGreater(dt_frac, dt_whole)
        self.assertEqual(dt_offset, dt_whole)
        self.assertEqual(dt_offset.utcoffset().total_seconds(), 0)

    def test_extract_json_objects_pretty_printed_and_jsonl(self) -> None:
        pretty = json.dumps({"event": "handoff", "nested": {"ok": True}}, indent=2)
        pretty_objs = list(handoff_core.extract_json_objects(pretty))
        self.assertEqual(
            pretty_objs,
            [{"event": "handoff", "nested": {"ok": True}}, {"ok": True}],
        )

        jsonl_with_prose = "\n".join(
            [
                "Just some plain prose line",
                json.dumps({"step": 1, "valid": True}),
                "Another non-json explanation",
                json.dumps({"step": 2, "items": [{"sub": "a"}]}),
            ]
        )
        jsonl_objs = list(handoff_core.extract_json_objects(jsonl_with_prose))
        self.assertEqual(
            jsonl_objs,
            [
                {"step": 1, "valid": True},
                {"step": 2, "items": [{"sub": "a"}]},
                {"sub": "a"},
            ],
        )

    def test_validate_packet_rejects_unverified_in_verified_section(self) -> None:
        packet = _make_valid_packet(completed="- UNVERIFIED — nothing yet")
        result = handoff_core.validate_packet_text(packet)
        self.assertFalse(result["valid"])
        self.assertTrue(
            any("VERIFIED" in err for err in result["errors"]),
            f"Expected VERIFIED boundary error in {result['errors']}",
        )

    def test_validate_packet_accepts_single_char_path_and_chinese_utf8(self) -> None:
        packet = _make_valid_packet(
            goal="完成上下文交接核心引擎并保持零第三方依赖。",
            criteria="- 全部单元测试通过且无编码异常。",
            reply_language="中文",
            locale_tz="Asia/Shanghai",
            path="/",
        )
        result = handoff_core.validate_packet_text(packet)
        self.assertTrue(result["valid"], f"Unexpected errors: {result['errors']}")
        self.assertEqual(result["errors"], [])

    def test_validate_packet_ignores_fenced_headings_and_rejects_duplicate_headings(self) -> None:
        fenced_example = (
            "Example markdown snippet:\n"
            "```markdown\n"
            "## Goal\n"
            "This fenced heading must not count as a real section.\n"
            "```\n"
            "~~~\n"
            "## Next action\n"
            "Also fenced with tildes.\n"
            "~~~"
        )
        packet_with_fences = _make_valid_packet(extra_body=fenced_example)
        res_fenced = handoff_core.validate_packet_text(packet_with_fences)
        self.assertTrue(res_fenced["valid"], f"Unexpected errors: {res_fenced['errors']}")
        self.assertIn("Implement the handoff core engine", res_fenced["sections"]["Goal"])

        packet_dup = _make_valid_packet() + "\n## Goal\nDuplicate goal outside fence.\n"
        res_dup = handoff_core.validate_packet_text(packet_dup)
        self.assertFalse(res_dup["valid"])
        self.assertTrue(
            any("Goal" in err and "Duplicate" in err for err in res_dup["errors"]),
            f"Expected duplicate Goal error in {res_dup['errors']}",
        )

    def test_validate_packet_enforces_15_sections_6_goal_enums_limits_and_10_secrets(self) -> None:
        self.assertEqual(len(handoff_core.REQUIRED_SECTIONS), 15)
        self.assertEqual(
            handoff_core.GOAL_STATUSES,
            ("active", "paused", "complete", "blocked", "none", "unknown"),
        )
        self.assertEqual(len(handoff_core.SECRET_PATTERNS), 10)

        # Missing section
        missing_goal = _make_valid_packet().replace("## Goal\n", "## NotGoal\n")
        res_missing = handoff_core.validate_packet_text(missing_goal)
        self.assertFalse(res_missing["valid"])
        self.assertTrue(any("Goal" in err for err in res_missing["errors"]))

        # Placeholders TODO / TBD / FILL
        for placeholder in ("[TODO: finish]", "[TBD]", "[FILL: missing]"):
            res_ph = handoff_core.validate_packet_text(_make_valid_packet(extra_body=placeholder))
            self.assertFalse(res_ph["valid"], f"Placeholder {placeholder} should fail")

        # All 6 valid Goal statuses
        for status in handoff_core.GOAL_STATUSES:
            res_status = handoff_core.validate_packet_text(_make_valid_packet(goal_status=status))
            self.assertTrue(res_status["valid"], f"Status {status} failed: {res_status['errors']}")
            self.assertEqual(res_status["goal_status"], status)

        # Invalid Goal status
        res_bad_status = handoff_core.validate_packet_text(_make_valid_packet(goal_status="absent"))
        self.assertFalse(res_bad_status["valid"])
        self.assertIsNone(res_bad_status["goal_status"])

        # > 12000 error
        oversized = _make_valid_packet(extra_body="x" * 12_500)
        res_big = handoff_core.validate_packet_text(oversized)
        self.assertFalse(res_big["valid"])
        self.assertGreater(res_big["chars"], 12_000)

        # < 400 warning
        short_packet = "## Goal\nShort.\n"
        res_short = handoff_core.validate_packet_text(short_packet)
        self.assertFalse(res_short["valid"])
        self.assertTrue(res_short["warnings"], "Expected short-packet warning for <400 chars")

        # All 10 secret patterns
        secret_samples = [
            ("pem", "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----"),
            ("openai", "sk-proj-abcdefghijklmnopqrstuvwxyz123456"),
            ("gh-classic", "ghp_1234567890abcdefghij1234567890"),
            ("gh-pat", "github_pat_1234567890abcdefghij1234567890"),
            ("aws", "AKIAIOSFODNN7EXAMPLE"),
            ("google", "AIzaSyDummyKeyValue12345678901234567890"),
            ("slack", "xoxb-1234567890-1234567890-abcdefghij"),
            ("bearer", "Bearer eySomeOpaqueTokenValue1234567890"),
            ("jwt", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF1234567890"),
            ("api-key-assign", "api_key = 'superSecretValue1234567890'"),
        ]
        for label, sample in secret_samples:
            res_secret = handoff_core.validate_packet_text(_make_valid_packet(extra_body=sample))
            self.assertFalse(res_secret["valid"], f"Secret sample {label} was not rejected")

    def test_template_fails_until_filled_and_passes_when_filled(self) -> None:
        blank_result = handoff_core.validate_packet_text(handoff_core.TEMPLATE)
        self.assertFalse(blank_result["valid"])
        self.assertEqual(len(blank_result["sections"]), 15)

        filled = handoff_core.TEMPLATE
        replacements = {
            "[FILL: UTC ISO-8601 timestamp]": "2026-12-02T13:30:00Z",
            "[FILL: handoff ID]": "hoff-tpl-001",
            "[FILL: chain ID]": "chain-tpl-001",
            "[FILL: source conversation ID]": "conv-tpl-001",
            "[FILL: source project ID]": "proj-tpl-001",
            "[FILL: concise goal statement]": "Verify template can be filled into a valid packet.",
            "[FILL: verifiable acceptance criteria]": "- Template passes validation after filling.",
            "[FILL: exact reply language, e.g. English or 中文]": "English",
            "[FILL: explicit locale or time zone, e.g. UTC]": "UTC",
            "[FILL: constraints, invariants, and boundaries]": "- Pure Python 3 stdlib only.",
            "[FILL: absolute workspace path]": "/workspace/repo",
            "[FILL: primary git checkout | linked worktree | projectless]": "primary git checkout",
            "[FILL: compatible | needs-compatible-workspace | portable-projectless]": "compatible",
            "[FILL: repository name or artifact identity]": "antigravity-context-handoff",
            "[FILL: branch and HEAD commit, or equivalent identity]": "main @ abc1234",
            "[FILL: clean/dirty summary and diff hash when applicable]": "clean @ none",
            "[FILL: active|paused|complete|blocked|none|unknown]": "active",
            "[FILL: authorized | not-authorized | conditional]": "authorized",
            "[FILL: open | archive-pending | archived]": "open",
            "[FILL: goal objective]": "Finish core module.",
            "[FILL: authorization basis for continuing goal]": "user request",
            "[FILL: remaining budget or time/token limits]": "none",
            "[FILL: resume policy on handoff]": "continue immediately",
            "[FILL: authorized scope and evidence]": "workspace write",
            "[FILL: pending approvals or exclusions]": "none",
            "[FILL: runtime permissions summary]": "standard",
            "[FILL: destination permission compatibility check]": "compatible",
            "[FILL: chain ID and prior transfer count/timestamp]": "chain-tpl-001; prior: none",
            "[FILL: threshold or user request trigger evidence]": "user requested",
            "[FILL: observed token/compaction usage evidence]": "10000 input / 500 output",
            "[FILL: comparable baseline or none]": "none",
            "[FILL: VERIFIED — items verified with exact checks]": "VERIFIED — template placeholders checked",
            "[FILL: UNVERIFIED — open or unverified items]": "UNVERIFIED — later tasks pending",
            "[FILL: failed or discarded approaches]": "None",
            "[FILL: concrete immediate next action]": "Proceed to next task",
            "[FILL: destination verification sentinel checks]": "Run unit tests",
            "[FILL: yes, archived only after handshake confirmation]": "yes, archived only after handshake confirmation",
            "[FILL: backup packet path (source recovery only; destination must not open)]": "/tmp/backup-tpl.md (source recovery only)",
        }
        for placeholder, replacement in replacements.items():
            self.assertIn(placeholder, filled)
            filled = filled.replace(placeholder, replacement)

        filled_result = handoff_core.validate_packet_text(filled)
        self.assertTrue(filled_result["valid"], f"Filled template errors: {filled_result['errors']}")

    def test_lookup_context_window_and_state_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            (data_dir / "config.json").write_text(
                json.dumps(
                    {
                        "context_windows": {
                            "custom-exact": 300_000,
                            "custom-prefix-": 150_000,
                            "bad-bool": True,
                            "bad-neg": -100,
                        }
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_HANDOFF_CONTEXT_WINDOW", None)
                self.assertEqual(handoff_core.lookup_context_window("gemini-2.5-pro", data_dir), 1_000_000)
                self.assertEqual(handoff_core.lookup_context_window("claude-sonnet-4", data_dir), 200_000)
                self.assertEqual(handoff_core.lookup_context_window("gpt-5.1", data_dir), 400_000)
                self.assertEqual(handoff_core.lookup_context_window("gpt-6", data_dir), 400_000)
                self.assertEqual(handoff_core.lookup_context_window("custom-exact", data_dir), 300_000)
                self.assertEqual(handoff_core.lookup_context_window("custom-prefix-v2", data_dir), 150_000)
                self.assertIsNone(handoff_core.lookup_context_window("bad-bool", data_dir))
                self.assertIsNone(handoff_core.lookup_context_window("bad-neg", data_dir))
                self.assertIsNone(handoff_core.lookup_context_window("unknown-model", data_dir))
                self.assertIsNone(handoff_core.lookup_context_window(None, data_dir))

            with mock.patch.dict(os.environ, {"AGY_HANDOFF_CONTEXT_WINDOW": "512000"}, clear=False):
                self.assertEqual(handoff_core.lookup_context_window("gemini-2.5-pro", data_dir), 512_000)

            s_path = handoff_core.session_state_path(data_dir, "conv-123")
            self.assertEqual(s_path.parent, data_dir / "sessions")
            self.assertEqual(s_path.name, f"{handoff_core.sha256_text('conv-123')}.json")
            self.assertEqual(
                handoff_core.handoff_state_path(data_dir, "hoff-1"),
                data_dir / "handoffs" / "hoff-1.json",
            )
            self.assertEqual(
                handoff_core.chain_state_path(data_dir, "chain-1"),
                data_dir / "chains" / "chain-1.json",
            )


if __name__ == "__main__":
    unittest.main()
