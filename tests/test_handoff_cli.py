from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = (
    Path(__file__).resolve().parent.parent / "skills" / "context-handoff" / "scripts"
)
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import handoff_cli  # noqa: E402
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
                os.environ.pop("AGY_CLI_AUTO_COMPACT_OVERRIDE", None)
                self.assertEqual(handoff_core.lookup_context_window("gemini-4-neon-high", data_dir), 512_000)
                self.assertEqual(handoff_core.lookup_context_window("gemini-4-carbon-medium", data_dir), 512_000)
                self.assertEqual(handoff_core.lookup_context_window("gemini-4-hydrogen-tiered-high", data_dir), 512_000)
                self.assertEqual(handoff_core.lookup_context_window("gemini-4-argon-medium", data_dir), 256_000)
                self.assertEqual(handoff_core.lookup_context_window("gemini-2.5-pro", data_dir), 256_000)
                self.assertEqual(handoff_core.lookup_context_window("claude-opus-5.5", data_dir), 256_000)
                self.assertEqual(handoff_core.lookup_context_window("claude-sonnet-4", data_dir), 256_000)
                self.assertEqual(handoff_core.lookup_context_window("gpt-5.1", data_dir), 256_000)
                self.assertEqual(handoff_core.lookup_context_window("gpt-6", data_dir), 256_000)
                self.assertEqual(handoff_core.lookup_context_window("custom-exact", data_dir), 300_000)
                self.assertEqual(handoff_core.lookup_context_window("custom-prefix-v2", data_dir), 150_000)
                self.assertIsNone(handoff_core.lookup_context_window("bad-bool", data_dir))
                self.assertIsNone(handoff_core.lookup_context_window("bad-neg", data_dir))
                self.assertIsNone(handoff_core.lookup_context_window("unknown-model", data_dir))
                self.assertIsNone(handoff_core.lookup_context_window(None, data_dir))

            with mock.patch.dict(
                os.environ,
                {"AGY_HANDOFF_CONTEXT_WINDOW": "512000", "AGY_CLI_AUTO_COMPACT_OVERRIDE": "200K"},
                clear=False,
            ):
                self.assertEqual(handoff_core.lookup_context_window("gemini-2.5-pro", data_dir), 512_000)

            with mock.patch.dict(os.environ, {"AGY_CLI_AUTO_COMPACT_OVERRIDE": "80%"}, clear=False):
                os.environ.pop("AGY_HANDOFF_CONTEXT_WINDOW", None)
                self.assertEqual(handoff_core.lookup_context_window("gemini-4-neon-high", data_dir), 409_600)
                self.assertIsNone(handoff_core.lookup_context_window("unknown-model", data_dir))

            with mock.patch.dict(os.environ, {"AGY_CLI_AUTO_COMPACT_OVERRIDE": "700K"}, clear=False):
                os.environ.pop("AGY_HANDOFF_CONTEXT_WINDOW", None)
                self.assertEqual(handoff_core.lookup_context_window("gemini-4-neon-high", data_dir), 512_000)
                self.assertEqual(handoff_core.lookup_context_window("claude-opus-5.5", data_dir), 256_000)

            with mock.patch.dict(os.environ, {"AGY_CLI_AUTO_COMPACT_OVERRIDE": "0.3M"}, clear=False):
                os.environ.pop("AGY_HANDOFF_CONTEXT_WINDOW", None)
                self.assertEqual(handoff_core.lookup_context_window("gemini-4-carbon-high", data_dir), 300_000)

            with mock.patch.dict(os.environ, {"AGY_CLI_AUTO_COMPACT_OVERRIDE": "bad-value"}, clear=False):
                os.environ.pop("AGY_HANDOFF_CONTEXT_WINDOW", None)
                self.assertEqual(handoff_core.lookup_context_window("gemini-4-neon-high", data_dir), 512_000)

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

    def test_validate_packet_rejects_empty_field_newline_bleed(self) -> None:
        # Empty Reply language must not bleed into '- Locale or time zone: UTC'
        empty_reply_lf = _make_valid_packet(reply_language="")
        self.assertIn("- Reply language: \n- Locale or time zone: UTC", empty_reply_lf)
        res_lf = handoff_core.validate_packet_text(empty_reply_lf)
        self.assertFalse(res_lf["valid"])
        self.assertTrue(
            any("Reply language" in err for err in res_lf["errors"]),
            f"Expected missing Reply language error in {res_lf['errors']}",
        )

        # Same check without trailing space and with CRLF line endings
        empty_reply_crlf = _make_valid_packet().replace(
            "- Reply language: English\n- Locale or time zone: UTC\n",
            "- Reply language:\r\n- Locale or time zone: UTC\r\n",
        )
        res_crlf = handoff_core.validate_packet_text(empty_reply_crlf)
        self.assertFalse(res_crlf["valid"])
        self.assertTrue(
            any("Reply language" in err for err in res_crlf["errors"]),
            f"Expected missing Reply language error on CRLF in {res_crlf['errors']}",
        )

        # Empty Goal status must not bleed into '- Source archival authorization: ...'
        empty_goal = _make_valid_packet().replace(
            "- Goal status: active\n",
            "- Goal status:\n",
        )
        res_goal = handoff_core.validate_packet_text(empty_goal)
        self.assertFalse(res_goal["valid"])
        self.assertIsNone(res_goal["goal_status"])
        self.assertTrue(
            any("Goal status" in err for err in res_goal["errors"]),
            f"Expected missing Goal status error in {res_goal['errors']}",
        )
        self.assertFalse(
            any("Invalid Goal status" in err for err in res_goal["errors"]),
            f"Goal status regex bled across newline: {res_goal['errors']}",
        )

        # Empty Destination permission check in handoff_cli must not bleed into next line
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkt_path = root / "pkt.md"
            pkt_text = _make_valid_packet().replace(
                "- Runtime permissions: standard workspace permissions\n"
                "- Destination permission check: match source workspace permissions",
                "- Destination permission check:\n"
                "- Runtime permissions: incompatible sandbox\n"
                "- Destination permission check: match source workspace permissions",
            )
            pkt_path.write_text(pkt_text, encoding="utf-8")
            code, out, _ = _run_cli(
                [
                    "dispatch",
                    str(pkt_path),
                    "--cwd",
                    str(root),
                    "--data-dir",
                    str(root / "data"),
                    "--app-data-dir",
                    str(root / "app"),
                ]
            )
            self.assertNotEqual(code, 0)
            disp = json.loads(out)
            # Fails at workspace preflight (projectless without --portable-projectless), NOT false permission bleed
            self.assertEqual(disp["lifecycle_state"], "HANDOFF_NEEDS_COMPATIBLE_WORKSPACE")


def _run_cli(
    argv: list[str],
    *,
    env_overrides: dict[str, str | None] | None = None,
) -> tuple[int, str, str]:
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    patched_env = env_overrides or {}
    with mock.patch.dict(os.environ, {}, clear=False):
        for key, value in patched_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            code = handoff_cli.main(argv)
    return code, stdout_buf.getvalue(), stderr_buf.getvalue()


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for cmd in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test User"],
    ):
        subprocess.run(cmd, cwd=str(repo_dir), check=True, capture_output=True, text=True)
    (repo_dir / "README.md").write_text("initial\n", encoding="utf-8")
    (repo_dir / "sub").mkdir(exist_ok=True)
    (repo_dir / "sub" / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return head


class TestHandoffCli(unittest.TestCase):
    def test_assess_thresholds_cooldown_unsafe_and_from_state(self) -> None:
        def _assess(argv: list[str], env: dict[str, str | None] | None = None) -> dict:
            code, out, err = _run_cli(["assess", *argv], env_overrides=env)
            self.assertEqual(code, 0, f"stderr={err} stdout={out}")
            return json.loads(out)

        # Ratio boundaries
        self.assertEqual(
            _assess(["--used-tokens", "84000", "--context-window", "100000"])["decision"],
            "continue",
        )
        self.assertEqual(
            _assess(["--used-tokens", "85000", "--context-window", "100000"])["decision"],
            "checkpoint",
        )
        self.assertEqual(
            _assess(["--used-tokens", "95000", "--context-window", "100000"])["decision"],
            "checkpoint",
        )
        self.assertEqual(
            _assess(
                [
                    "--used-tokens",
                    "95000",
                    "--context-window",
                    "100000",
                    "--degradation-signals",
                    "1",
                ]
            )["decision"],
            "handoff-needs-authorization",
        )
        self.assertEqual(
            _assess(
                [
                    "--used-tokens",
                    "95000",
                    "--context-window",
                    "100000",
                    "--degradation-signals",
                    "1",
                    "--standing-authorization",
                ]
            )["decision"],
            "handoff-ready",
        )

        # Compaction thresholds
        self.assertEqual(
            _assess(["--compactions", "1"])["decision"],
            "checkpoint",
        )
        self.assertEqual(
            _assess(
                [
                    "--compactions",
                    "3",
                    "--degradation-signals",
                    "1",
                    "--standing-authorization",
                ]
            )["decision"],
            "handoff-ready",
        )

        # 60m cooldown & prior-handoff-unknown deferral
        deferred_cd = _assess(
            [
                "--used-tokens",
                "96000",
                "--context-window",
                "100000",
                "--degradation-signals",
                "1",
                "--minutes-since-handoff",
                "59.9",
                "--standing-authorization",
            ]
        )
        self.assertTrue(deferred_cd["cooldown_active"])
        self.assertEqual(deferred_cd["decision"], "handoff-deferred")

        deferred_unk = _assess(
            [
                "--compactions",
                "3",
                "--degradation-signals",
                "1",
                "--prior-handoff-unknown",
                "--standing-authorization",
            ]
        )
        self.assertTrue(deferred_unk["cooldown_active"])
        self.assertEqual(deferred_unk["decision"], "handoff-deferred")

        # 2 degradation signals bypass cooldown
        bypass_2deg = _assess(
            [
                "--degradation-signals",
                "2",
                "--minutes-since-handoff",
                "5",
                "--prior-handoff-unknown",
                "--standing-authorization",
            ]
        )
        self.assertFalse(bypass_2deg["cooldown_active"])
        self.assertEqual(bypass_2deg["decision"], "handoff-ready")

        # --unsafe overrides --requested and 2 degradation signals
        unsafe_override = _assess(
            [
                "--requested",
                "--degradation-signals",
                "2",
                "--unsafe",
                "active unit test run",
            ]
        )
        self.assertEqual(unsafe_override["decision"], "handoff-deferred")
        self.assertEqual(unsafe_override["unsafe_reasons"], ["active unit test run"])

        # --from-state reads Hook session JSON and chain cooldown JSON, with CLI override
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            conv_id = "conv-assess-state-1"
            chain_id = "chain-assess-1"
            handoff_core.atomic_write_json(
                handoff_core.session_state_path(data_dir, conv_id),
                {
                    "schema_version": 1,
                    "last_context_tokens": 96_000,
                    "context_window": 100_000,
                    "compactions": 1,
                    "model": "gemini-4-hydrogen",
                },
            )
            recent_iso = (
                (datetime.now(timezone.utc) - timedelta(minutes=12))
                .isoformat()
                .replace("+00:00", "Z")
            )
            handoff_core.atomic_write_json(
                handoff_core.chain_state_path(data_dir, chain_id),
                {
                    "chain_id": chain_id,
                    "last_handoff_at": recent_iso,
                    "handoff_count": 1,
                },
            )

            from_state_res = _assess(
                [
                    "--from-state",
                    "--conversation-id",
                    conv_id,
                    "--chain-id",
                    chain_id,
                    "--degradation-signals",
                    "1",
                    "--standing-authorization",
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertTrue(from_state_res["cooldown_active"])
            self.assertEqual(from_state_res["decision"], "handoff-deferred")
            self.assertAlmostEqual(from_state_res["context_ratio"], 0.96, places=4)

            # Explicit CLI flag overrides chain cooldown
            override_res = _assess(
                [
                    "--from-state",
                    "--conversation-id",
                    conv_id,
                    "--chain-id",
                    chain_id,
                    "--degradation-signals",
                    "1",
                    "--minutes-since-handoff",
                    "61",
                    "--standing-authorization",
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertFalse(override_res["cooldown_active"])
            self.assertEqual(override_res["decision"], "handoff-ready")

    def test_prepare_auto_hydrates_git_checkout_linked_worktree_and_projectless(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "real_repo"
            head = _init_git_repo(repo)
            # Dirty modification for deterministic diff hash
            (repo / "README.md").write_text("modified content\n", encoding="utf-8")

            # Symlink to main checkout (Review Focus #5)
            symlink_repo = root / "link_repo"
            symlink_repo.symlink_to(repo)

            # Linked worktree
            wt = root / "linked_wt"
            subprocess.run(
                ["git", "worktree", "add", str(wt), "-b", "wt-feat"],
                cwd=str(repo),
                check=True,
                capture_output=True,
                text=True,
            )

            # Projectless directory
            nongit = root / "projectless_dir"
            nongit.mkdir()

            data_dir = root / "plugin_data"
            app_dir = root / "app_data"
            conv_id = "conv-prep-1"
            transcript = (
                app_dir / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
            )
            transcript.parent.mkdir(parents=True, exist_ok=True)
            transcript.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "step_index": 0,
                                "type": "PLANNER_RESPONSE",
                                "model": "gemini-4-hydrogen",
                                "input_tokens": 1200,
                                "cache_read_tokens": 800,
                                "output_tokens": 150,
                            }
                        )
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            # 1) Saved checkout via symlink
            code, out, err = _run_cli(
                [
                    "prepare",
                    "--cwd",
                    str(symlink_repo),
                    "--workspace-root",
                    str(symlink_repo),
                    "--handoff-id",
                    "hoff-prep-git",
                    "--chain-id",
                    "chain-prep-1",
                    "--source-id",
                    conv_id,
                    "--project-id",
                    "proj-prep-1",
                    "--goal",
                    "完成上下文交接状态机测试",
                    "--goal-status",
                    "active",
                    "--data-dir",
                    str(data_dir),
                    "--app-data-dir",
                    str(app_dir),
                ]
            )
            self.assertEqual(code, 0, f"stderr={err} stdout={out}")
            prep_git = json.loads(out)
            self.assertEqual(prep_git["command"], "prepare")
            self.assertEqual(prep_git["lifecycle_state"], "PREPARED")
            self.assertEqual(prep_git["workspace"]["workspace_kind"], "saved checkout")
            self.assertTrue(prep_git["workspace"]["compatible"])
            self.assertEqual(prep_git["workspace"]["cwd"], str(repo.resolve()))
            self.assertEqual(prep_git["workspace"]["branch"], "main")
            self.assertEqual(prep_git["workspace"]["head"], head)
            self.assertTrue(prep_git["workspace"]["dirty"])
            self.assertEqual(len(prep_git["workspace"]["diff_sha256"]), 64)

            backup_path = Path(prep_git["backup_packet_path"])
            self.assertTrue(backup_path.is_file())
            self.assertEqual(backup_path.parent.resolve(), (data_dir / "backups").resolve())
            self.assertFalse(backup_path.resolve().is_relative_to(repo.resolve()))
            backup_text = backup_path.read_text(encoding="utf-8")
            self.assertIn("完成上下文交接状态机测试", backup_text)
            self.assertIn(str(repo.resolve()), backup_text)
            self.assertIn("saved checkout", backup_text)

            tx_state = handoff_core.read_json_safe(
                handoff_core.handoff_state_path(data_dir, "hoff-prep-git")
            )
            self.assertEqual(tx_state["lifecycle_state"], "PREPARED")
            self.assertEqual(tx_state["source_id"], conv_id)

            # Exclusive backup write refuses second prepare with identical handoff_id
            dup_code, _, _ = _run_cli(
                [
                    "prepare",
                    "--cwd",
                    str(repo),
                    "--handoff-id",
                    "hoff-prep-git",
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertNotEqual(dup_code, 0)

            # 2) Linked worktree
            code_wt, out_wt, err_wt = _run_cli(
                [
                    "prepare",
                    "--cwd",
                    str(wt),
                    "--workspace-root",
                    str(repo),
                    "--handoff-id",
                    "hoff-prep-wt",
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(code_wt, 0, f"stderr={err_wt} stdout={out_wt}")
            prep_wt = json.loads(out_wt)
            self.assertEqual(prep_wt["workspace"]["workspace_kind"], "linked worktree")
            self.assertFalse(prep_wt["workspace"]["compatible"])
            self.assertEqual(prep_wt["workspace"]["branch"], "wt-feat")

            # 3) Projectless directory
            code_ng, out_ng, err_ng = _run_cli(
                [
                    "prepare",
                    "--cwd",
                    str(nongit),
                    "--handoff-id",
                    "hoff-prep-ng",
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(code_ng, 0, f"stderr={err_ng} stdout={out_ng}")
            prep_ng = json.loads(out_ng)
            self.assertEqual(prep_ng["workspace"]["workspace_kind"], "projectless directory")
            self.assertFalse(prep_ng["workspace"]["compatible"])

    def test_template_stdout_and_exclusive_file_write(self) -> None:
        code, out, err = _run_cli(["template"])
        self.assertEqual(code, 0, err)
        self.assertEqual(out, handoff_core.TEMPLATE)

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "skeleton.md"
            code1, out1, err1 = _run_cli(["template", "--output", str(target)])
            self.assertEqual(code1, 0, err1)
            res1 = json.loads(out1)
            self.assertEqual(res1["command"], "template")
            self.assertEqual(Path(res1["created"]), target.resolve())
            self.assertEqual(target.read_text(encoding="utf-8"), handoff_core.TEMPLATE)

            code2, _, err2 = _run_cli(["template", "--output", str(target)])
            self.assertNotEqual(code2, 0)
            self.assertTrue(err2.strip())

    def test_verify_destination_matches_main_subdir_portable_and_detects_regression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            other_repo = root / "other_repo"
            _init_git_repo(other_repo)
            data_dir = root / "plugin_data"

            code_prep, _, err_prep = _run_cli(
                [
                    "prepare",
                    "--cwd",
                    str(repo),
                    "--workspace-root",
                    str(repo),
                    "--handoff-id",
                    "hoff-ver-1",
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(code_prep, 0, err_prep)

            # 1) Exact checkout passes without emitting DESTINATION_VERIFIED
            c_ok, o_ok, e_ok = _run_cli(
                [
                    "verify-destination",
                    "--handoff-id",
                    "hoff-ver-1",
                    "--cwd",
                    str(repo),
                    "--workspace-root",
                    str(repo),
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(c_ok, 0, e_ok)
            res_ok = json.loads(o_ok)
            self.assertEqual(res_ok["command"], "verify-destination")
            self.assertTrue(res_ok["matched"])
            self.assertEqual(res_ok["decision"], "DESTINATION_CHECK_PASSED")
            self.assertNotEqual(res_ok.get("lifecycle_state"), "DESTINATION_VERIFIED")

            # 2) Main-checkout subdirectory inside workspace_root passes
            c_sub, o_sub, e_sub = _run_cli(
                [
                    "verify-destination",
                    "--handoff-id",
                    "hoff-ver-1",
                    "--cwd",
                    str(repo / "sub"),
                    "--workspace-root",
                    str(repo),
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(c_sub, 0, e_sub)
            res_sub = json.loads(o_sub)
            self.assertTrue(res_sub["matched"])
            self.assertEqual(res_sub["decision"], "DESTINATION_CHECK_PASSED")
            self.assertTrue(res_sub["observed_workspace"]["subdirectory_of_root"])

            # 3) Mismatched path fails with HANDOFF_REGRESSION
            c_bad_path, o_bad_path, _ = _run_cli(
                [
                    "verify-destination",
                    "--handoff-id",
                    "hoff-ver-1",
                    "--cwd",
                    str(other_repo),
                    "--workspace-root",
                    str(repo),
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertNotEqual(c_bad_path, 0)
            res_bad_path = json.loads(o_bad_path)
            self.assertFalse(res_bad_path["matched"])
            self.assertEqual(res_bad_path["decision"], "HANDOFF_REGRESSION")

            # 4) Mismatched branch / HEAD fails with HANDOFF_REGRESSION
            subprocess.run(
                ["git", "checkout", "-b", "diverged-branch"],
                cwd=str(repo),
                check=True,
                capture_output=True,
                text=True,
            )
            (repo / "README.md").write_text("second commit\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True, text=True)
            subprocess.run(
                ["git", "commit", "-m", "second"],
                cwd=str(repo),
                check=True,
                capture_output=True,
                text=True,
            )
            c_bad_git, o_bad_git, _ = _run_cli(
                [
                    "verify-destination",
                    "--handoff-id",
                    "hoff-ver-1",
                    "--cwd",
                    str(repo),
                    "--workspace-root",
                    str(repo),
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertNotEqual(c_bad_git, 0)
            res_bad_git = json.loads(o_bad_git)
            self.assertFalse(res_bad_git["matched"])
            self.assertEqual(res_bad_git["decision"], "HANDOFF_REGRESSION")

            # 5) Portable projectless with inline artifact checksum
            src_portable = root / "src_portable"
            dst_portable = root / "dst_portable"
            src_portable.mkdir()
            dst_portable.mkdir()
            artifact_content = "portable-payload-utf8-中文\n"
            artifact_sha = handoff_core.sha256_text(artifact_content)
            (dst_portable / "payload.txt").write_text(artifact_content, encoding="utf-8")

            c_p_prep, _, e_p_prep = _run_cli(
                [
                    "prepare",
                    "--cwd",
                    str(src_portable),
                    "--portable-projectless",
                    "--handoff-id",
                    "hoff-ver-portable",
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(c_p_prep, 0, e_p_prep)

            c_p_ok, o_p_ok, e_p_ok = _run_cli(
                [
                    "verify-destination",
                    "--handoff-id",
                    "hoff-ver-portable",
                    "--cwd",
                    str(dst_portable),
                    "--portable-projectless",
                    "--artifact",
                    str(dst_portable / "payload.txt"),
                    "--expected-artifact-sha256",
                    artifact_sha,
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(c_p_ok, 0, e_p_ok)
            res_p_ok = json.loads(o_p_ok)
            self.assertTrue(res_p_ok["matched"])
            self.assertEqual(res_p_ok["decision"], "DESTINATION_CHECK_PASSED")

            c_p_bad, o_p_bad, _ = _run_cli(
                [
                    "verify-destination",
                    "--handoff-id",
                    "hoff-ver-portable",
                    "--cwd",
                    str(dst_portable),
                    "--portable-projectless",
                    "--artifact",
                    str(dst_portable / "payload.txt"),
                    "--expected-artifact-sha256",
                    "0" * 64,
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertNotEqual(c_p_bad, 0)
            self.assertEqual(json.loads(o_p_bad)["decision"], "HANDOFF_REGRESSION")

    def test_archive_plan_and_archive_result_full_parity(self) -> None:
        base_flags = [
            "--destination-verified",
            "--destination-discoverable",
            "--destination-opened",
            "--destination-id",
            "  dest-id-1  ",
            "--destination-location",
            "local",
            "--destination-host-id",
            " host-dst ",
            "--goal-continuity-verified",
            "--permissions-verified",
            "--packet-available",
            "--source-id",
            " src-id-1 ",
            "--source-host-id",
            " host-src ",
            "--goal-status",
            "active",
            "--api-available",
            "--confirmation-available",
        ]

        # 1) Authorized -> archive-ready + stripped IDs
        c1, o1, e1 = _run_cli(["archive-plan", *base_flags, "--authorized"])
        self.assertEqual(c1, 0, e1)
        r1 = json.loads(o1)
        self.assertTrue(r1["archive"])
        self.assertEqual(r1["decision"], "archive-ready")
        self.assertEqual(r1["lifecycle_state"], "SOURCE_ARCHIVE_READY")
        self.assertEqual(r1["destination_id"], "dest-id-1")
        self.assertEqual(r1["source_id"], "src-id-1")
        self.assertEqual(r1["source_host_id"], "host-src")
        self.assertEqual(r1["destination_host_id"], "host-dst")

        # 2) Standing preference
        c2, o2, _ = _run_cli(["archive-plan", *base_flags, "--standing-preference"])
        self.assertEqual(c2, 0)
        self.assertEqual(json.loads(o2)["lifecycle_state"], "SOURCE_ARCHIVE_READY")

        # 3) Idempotent already_archived (even without --authorized / --api-available / --confirmation-available)
        no_api_flags = [
            f
            for f in base_flags
            if f not in {"--api-available", "--confirmation-available"}
        ]
        c3, o3, _ = _run_cli(["archive-plan", *no_api_flags, "--already-archived"])
        self.assertEqual(c3, 0)
        r3 = json.loads(o3)
        self.assertFalse(r3["archive"])
        self.assertTrue(r3["archived_confirmed"])
        self.assertEqual(r3["decision"], "archive-confirmed")
        self.assertEqual(r3["lifecycle_state"], "SOURCE_ARCHIVED_CONFIRMED")

        # 4) Visibility unverified uses underscore status HANDOFF_VISIBILITY_UNVERIFIED
        no_vis_flags = [f for f in base_flags if f != "--destination-discoverable"]
        c4, o4, _ = _run_cli(["archive-plan", *no_vis_flags, "--authorized"])
        self.assertEqual(c4, 0)
        r4 = json.loads(o4)
        self.assertFalse(r4["archive"])
        self.assertEqual(r4["lifecycle_state"], "HANDOFF_VISIBILITY_UNVERIFIED")
        self.assertFalse(r4["visibility_verified"])

        # 5) Whitespace-only source ID rejected
        ws_src_flags = [
            "   " if x == " src-id-1 " else x
            for x in base_flags
        ]
        c5, o5, _ = _run_cli(["archive-plan", *ws_src_flags, "--authorized"])
        self.assertEqual(c5, 0)
        r5 = json.loads(o5)
        self.assertFalse(r5["archive"])
        self.assertTrue(r5["blockers"])

        # 6) Regression prohibits archival
        reg_flags = [
            "--destination-regression" if x == "--destination-verified" else x
            for x in base_flags
        ]
        c6, o6, _ = _run_cli(["archive-plan", *reg_flags, "--authorized"])
        self.assertEqual(c6, 0)
        r6 = json.loads(o6)
        self.assertFalse(r6["archive"])
        self.assertEqual(r6["lifecycle_state"], "CHECKPOINTED")
        self.assertFalse(r6["manual_fallback_required"])

        # 7) Active / unknown Goal blocked -> HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE + manual_fallback_required
        for g_status in ("active", "unknown"):
            g_flags = [g_status if x == "active" else x for x in base_flags]
            c7, o7, _ = _run_cli(["archive-plan", *g_flags])  # missing --authorized
            self.assertEqual(c7, 0)
            r7 = json.loads(o7)
            self.assertFalse(r7["archive"])
            self.assertEqual(r7["lifecycle_state"], "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE")
            self.assertTrue(r7["manual_fallback_required"])
            self.assertTrue(r7["goal_auto_resume_risk"])

        # Inactive Goal without authorization -> DESTINATION_VERIFIED
        for g_status in ("paused", "complete", "blocked", "none"):
            g_flags = [g_status if x == "active" else x for x in base_flags]
            c8, o8, _ = _run_cli(["archive-plan", *g_flags])
            self.assertEqual(c8, 0)
            r8 = json.loads(o8)
            self.assertEqual(r8["lifecycle_state"], "DESTINATION_VERIFIED")
            self.assertFalse(r8["manual_fallback_required"])

        # 8) archive-result parity
        _, ar_reg, _ = _run_cli(
            ["archive-result", "--destination-regression", "--goal-status", "active"]
        )
        self.assertEqual(json.loads(ar_reg)["decision"], "archive-prohibited")
        self.assertEqual(json.loads(ar_reg)["lifecycle_state"], "CHECKPOINTED")

        _, ar_unver, _ = _run_cli(
            ["archive-result", "--goal-status", "unknown", "--archive-confirmed"]
        )
        self.assertEqual(json.loads(ar_unver)["decision"], "archive-prohibited")

        _, ar_ok, _ = _run_cli(
            [
                "archive-result",
                "--destination-verified",
                "--goal-status",
                "active",
                "--archive-confirmed",
            ]
        )
        self.assertEqual(json.loads(ar_ok)["lifecycle_state"], "SOURCE_ARCHIVED_CONFIRMED")
        self.assertTrue(json.loads(ar_ok)["archived_confirmed"])

        _, ar_fail, _ = _run_cli(
            [
                "archive-result",
                "--destination-verified",
                "--goal-status",
                "active",
                "--failure",
                "API unavailable",
            ]
        )
        ar_fail_obj = json.loads(ar_fail)
        self.assertEqual(
            ar_fail_obj["lifecycle_state"],
            "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE",
        )
        self.assertTrue(ar_fail_obj["manual_fallback_required"])
        self.assertTrue(ar_fail_obj["source_auto_resume_risk"])

    def test_validate_usage_status_and_executable_cli(self) -> None:
        cli_path = SCRIPTS_DIR / "handoff_cli.py"
        self.assertTrue(cli_path.is_file())
        self.assertTrue(os.access(cli_path, os.X_OK), "handoff_cli.py must be executable")
        self.assertEqual(
            cli_path.read_text(encoding="utf-8").splitlines()[0],
            "#!/usr/bin/env python3",
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkt = root / "pkt.md"
            pkt.write_text(_make_valid_packet(goal="中文交付目标"), encoding="utf-8")

            proc_val = subprocess.run(
                [sys.executable, str(cli_path), "validate", str(pkt)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc_val.returncode, 0, proc_val.stderr)
            val_obj = json.loads(proc_val.stdout)
            self.assertTrue(val_obj["valid"])
            self.assertEqual(val_obj["goal_status"], "active")

            # usage aggregates valid transcripts and exits non-zero on error (B2)
            t1 = root / "brain" / "conv-u1" / ".system_generated" / "logs" / "transcript.jsonl"
            t1.parent.mkdir(parents=True, exist_ok=True)
            t1.write_text(
                json.dumps(
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 100,
                        "cache_read_tokens": 50,
                        "output_tokens": 20,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            c_u_ok, o_u_ok, _ = _run_cli(["usage", str(t1)])
            self.assertEqual(c_u_ok, 0)
            u_ok = json.loads(o_u_ok)
            self.assertEqual(u_ok["usage"]["total_tokens"], 170)
            self.assertIsNone(u_ok["savings_percent"])

            c_u_bad, o_u_bad, _ = _run_cli(["usage", str(t1), str(root / "missing.jsonl")])
            self.assertNotEqual(c_u_bad, 0)
            self.assertFalse(json.loads(o_u_bad)["valid"])

            # status on missing handoff returns 1
            c_st, _, _ = _run_cli(
                ["status", "--handoff-id", "hoff-nonexistent", "--data-dir", str(root)]
            )
            self.assertNotEqual(c_st, 0)

            # usage --output write failure returns structured JSON error and exit 1
            bad_out_dir = root / "existing_dir"
            bad_out_dir.mkdir()
            c_u_err, o_u_err, e_u_err = _run_cli(["usage", str(t1), "--output", str(bad_out_dir)])
            self.assertEqual(c_u_err, 1)
            self.assertEqual(o_u_err, "")
            err_obj = json.loads(e_u_err)
            self.assertEqual(err_obj["command"], "usage")
            self.assertIn("error", err_obj)

    def test_discover_chain_id_sorts_by_timestamp_descending_with_mtime_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            conv_id = "conv-chain-disc-1"

            # Lexicographically larger UUID filename has OLDER timestamp; smaller filename has NEWER timestamp.
            handoff_core.atomic_write_json(
                handoff_core.handoff_state_path(data_dir, "hoff-zzzz-old"),
                {
                    "handoff_id": "hoff-zzzz-old",
                    "chain_id": "chain-old",
                    "source_id": conv_id,
                    "created_at": "2026-12-01T08:00:00Z",
                    "updated_at": "2026-12-01T09:00:00Z",
                },
            )
            handoff_core.atomic_write_json(
                handoff_core.handoff_state_path(data_dir, "hoff-aaaa-new"),
                {
                    "handoff_id": "hoff-aaaa-new",
                    "chain_id": "chain-new",
                    "destination_id": conv_id,
                    "created_at": "2026-12-02T08:00:00Z",
                    "updated_at": "2026-12-02T09:00:00Z",
                },
            )
            self.assertEqual(
                handoff_cli._discover_chain_id(data_dir, conv_id),
                "chain-new",
            )

            # Verify assess --from-state uses chain-new (recent cooldown) rather than chain-old (expired).
            old_ts = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat().replace("+00:00", "Z")
            new_ts = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
            handoff_core.atomic_write_json(
                handoff_core.chain_state_path(data_dir, "chain-old"),
                {"chain_id": "chain-old", "last_handoff_at": old_ts, "handoff_count": 1},
            )
            handoff_core.atomic_write_json(
                handoff_core.chain_state_path(data_dir, "chain-new"),
                {"chain_id": "chain-new", "last_handoff_at": new_ts, "handoff_count": 1},
            )
            c_a, o_a, e_a = _run_cli(
                [
                    "assess",
                    "--from-state",
                    "--conversation-id",
                    conv_id,
                    "--used-tokens",
                    "96000",
                    "--context-window",
                    "100000",
                    "--degradation-signals",
                    "1",
                    "--standing-authorization",
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(c_a, 0, e_a)
            assess_obj = json.loads(o_a)
            self.assertEqual(assess_obj["chain_id"], "chain-new")
            self.assertTrue(assess_obj["cooldown_active"])
            self.assertEqual(assess_obj["decision"], "handoff-deferred")

            # Fallback to file mtime_ns when updated_at and created_at are absent/invalid.
            conv_mtime = "conv-chain-mtime"
            p_old = handoff_core.handoff_state_path(data_dir, "hoff-zzzz-mtime-old")
            p_new = handoff_core.handoff_state_path(data_dir, "hoff-aaaa-mtime-new")
            handoff_core.atomic_write_json(
                p_old,
                {
                    "handoff_id": "hoff-zzzz-mtime-old",
                    "chain_id": "chain-mtime-old",
                    "source_id": conv_mtime,
                    "updated_at": "invalid-iso",
                },
            )
            handoff_core.atomic_write_json(
                p_new,
                {
                    "handoff_id": "hoff-aaaa-mtime-new",
                    "chain_id": "chain-mtime-new",
                    "source_id": conv_mtime,
                },
            )
            os.utime(p_old, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
            os.utime(p_new, ns=(1_700_000_010_000_000_000, 1_700_000_010_000_000_000))
            self.assertEqual(
                handoff_cli._discover_chain_id(data_dir, conv_mtime),
                "chain-mtime-new",
            )


if __name__ == "__main__":
    unittest.main()
