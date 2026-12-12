from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = (
    Path(__file__).resolve().parent.parent / "skills" / "context-handoff" / "scripts"
)
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import handoff_cli  # noqa: E402
import handoff_core  # noqa: E402
import handoff_packet  # noqa: E402
import handoff_state  # noqa: E402
import handoff_workspace  # noqa: E402


def _make_valid_packet(
    *,
    goal: str = "Implement the v0.3 handoff engine safely and cleanly.\n- All unit tests pass without warnings.",
    reply_language: str = "English",
    locale_tz: str = "UTC",
    path: str = "/workspace/project",
    verified: str = "- VERIFIED — Core primitives tested via unittest.",
    unverified: str = "- UNVERIFIED — End-to-end integration pending.",
    extra_body: str = "",
) -> str:
    sections = [
        "# Context Handoff Packet",
        "",
        "- Created: 2026-12-07T13:00:00Z",
        "- Handoff ID: hoff-test-001",
        "- Chain ID: chain-test-001",
        "- Source conversation: conv-src-001",
        "- Source project: proj-test-001",
        "",
        "## Goal & Acceptance Criteria",
        goal,
        "",
        "## Communication Preferences",
        f"- Reply language: {reply_language}",
        f"- Locale or time zone: {locale_tz}",
        "",
        "## Constraints",
        "- Pure Python 3.10+ stdlib only; explicit UTF-8 I/O; workspace read/write granted.",
        "",
        "## Workspace",
        f"- Path: {path}",
        "- Kind: primary git checkout",
        "- Compatibility: compatible",
        "- Repo: antigravity-context-handoff",
        "- Branch & HEAD: main @ 1e94575",
        "- Working state: clean; diff_sha256=e3b0c442",
        "",
        "## Verified",
        verified,
        "",
        "## Unverified & Open",
        unverified,
        "",
        "## Discarded Approaches",
        "- None so far." + (f"\n{extra_body}" if extra_body else ""),
        "",
        "## Next Action & Sentinel",
        "- Run confirm, check cwd matches Path, and proceed with next step.",
        "",
        "## Handoff State",
        "- Source archival: authorized",
        "- Trigger & usage: context utilization >= 80%; 120000 input / 4000 output tokens",
    ]
    return "\n".join(sections) + "\n"


def _run_cli(
    argv: list[str],
    *,
    env_overrides: dict[str, str | None] | None = None,
) -> tuple[int, str, str]:
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    patched_env = env_overrides or {}
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("AGY_CLI_AUTO_COMPACT_OVERRIDE", None)
        os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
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
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class TestHandoffCore(unittest.TestCase):
    def test_resolve_app_data_dir_and_plugin_data_dir_priority(self) -> None:
        # 1. Explicit override wins
        self.assertEqual(
            handoff_core.resolve_app_data_dir("/tmp/explicit-app"),
            Path("/tmp/explicit-app"),
        )
        # 2. ANTIGRAVITY_APP_DATA_DIR beats PLUGIN_DATA derivation
        with mock.patch.dict(
            os.environ,
            {
                "ANTIGRAVITY_APP_DATA_DIR": "/tmp/env-app",
                "PLUGIN_DATA": "/tmp/derived-app/plugin_data/context-handoff",
            },
            clear=False,
        ):
            self.assertEqual(handoff_core.resolve_app_data_dir(), Path("/tmp/env-app"))
            self.assertEqual(
                handoff_core.resolve_plugin_data_dir(),
                Path("/tmp/derived-app/plugin_data/context-handoff"),
            )

        # 3. Derives <app> from PLUGIN_DATA matching <app>/plugin_data/<name>
        with mock.patch.dict(
            os.environ,
            {"PLUGIN_DATA": "/tmp/persist-app/plugin_data/context-handoff"},
            clear=False,
        ):
            os.environ.pop("ANTIGRAVITY_APP_DATA_DIR", None)
            self.assertEqual(handoff_core.resolve_app_data_dir(), Path("/tmp/persist-app"))

        # 4. Non-matching PLUGIN_DATA falls back to ~/.gemini/antigravity
        with mock.patch.dict(os.environ, {"PLUGIN_DATA": "/tmp/arbitrary-dir"}, clear=False):
            os.environ.pop("ANTIGRAVITY_APP_DATA_DIR", None)
            self.assertEqual(
                handoff_core.resolve_app_data_dir(),
                Path.home() / ".gemini" / "antigravity",
            )

        # 5. Default fallback when both unset
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PLUGIN_DATA", None)
            os.environ.pop("ANTIGRAVITY_APP_DATA_DIR", None)
            self.assertEqual(
                handoff_core.resolve_plugin_data_dir(),
                Path.home() / ".gemini" / "antigravity" / "plugin_data" / "context-handoff",
            )

    def test_load_plugin_config_thresholds_quality_check_window_and_burst_helper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self.assertEqual(handoff_core.load_plugin_config(None), {})
            self.assertEqual(handoff_core.load_plugin_config(data_dir), {})

            cfg_data = {
                "context_windows": {
                    "custom-exact": 300_000,
                    "custom-prefix-": 150_000,
                    "custom-prefix-long-": 180_000,
                    "bad-bool": True,
                },
                "l1_ratio": 0.60,
                "l2_ratio": 0.75,
                "burst_l2_ratio": 0.80,
                "quality_check_tokens": 150_000,
            }
            (data_dir / "config.json").write_text(json.dumps(cfg_data), encoding="utf-8")
            loaded = handoff_core.load_plugin_config(data_dir)
            self.assertEqual(loaded, cfg_data)

            self.assertEqual(
                handoff_core.resolve_monitoring_thresholds(cfg=loaded),
                {"l1_ratio": 0.60, "l2_ratio": 0.75, "burst_l2_ratio": 0.80},
            )
            # Invalid ordering falls back to defaults
            self.assertEqual(
                handoff_core.resolve_monitoring_thresholds(
                    cfg={"l1_ratio": 0.90, "l2_ratio": 0.80, "burst_l2_ratio": 0.85}
                ),
                {"l1_ratio": 0.70, "l2_ratio": 0.80, "burst_l2_ratio": 0.85},
            )

            self.assertEqual(handoff_core.resolve_quality_check_tokens(cfg=loaded), 150_000)
            self.assertIsNone(handoff_core.resolve_quality_check_tokens(cfg={"quality_check_tokens": None}))
            self.assertIsNone(handoff_core.resolve_quality_check_tokens(cfg={"quality_check_tokens": 0}))
            self.assertEqual(
                handoff_core.resolve_quality_check_tokens(cfg={"quality_check_tokens": True}),
                200_000,
            )

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_CLI_AUTO_COMPACT_OVERRIDE", None)
                self.assertEqual(
                    handoff_core.resolve_context_window("custom-exact", cfg=loaded),
                    (300_000, "config_file"),
                )
                self.assertEqual(
                    handoff_core.resolve_context_window("custom-prefix-long-v2", cfg=loaded),
                    (180_000, "config_file"),
                )
                self.assertEqual(
                    handoff_core.resolve_context_window("bad-bool", cfg=loaded),
                    (None, "unknown"),
                )
                self.assertEqual(
                    handoff_core.resolve_context_window("gemini-4-neon-high", cfg=loaded),
                    (512_000, "builtin_default"),
                )
                self.assertEqual(
                    handoff_core.resolve_context_window("claude-opus-5-5", cfg=loaded),
                    (840_000, "builtin_default"),
                )

            with mock.patch.dict(os.environ, {"AGY_CLI_AUTO_COMPACT_OVERRIDE": "80%"}, clear=False):
                self.assertEqual(
                    handoff_core.resolve_context_window("gemini-4-neon-high", cfg=loaded),
                    (409_600, "compact_override"),
                )
            with mock.patch.dict(os.environ, {"AGY_CLI_AUTO_COMPACT_OVERRIDE": "700K"}, clear=False):
                self.assertEqual(
                    handoff_core.resolve_context_window("gemini-4-neon-high", cfg=loaded),
                    (700_000, "compact_override"),
                )
            with mock.patch.dict(os.environ, {"AGY_CLI_AUTO_COMPACT_OVERRIDE": "0.3M"}, clear=False):
                self.assertEqual(
                    handoff_core.resolve_context_window("gemini-4-carbon-high", cfg=loaded),
                    (300_000, "compact_override"),
                )
            self.assertEqual(handoff_core.resolve_quality_check_steps(cfg={}), 60)
            self.assertEqual(handoff_core.resolve_quality_check_steps(cfg={"quality_check_steps": 45}), 45)
            self.assertIsNone(handoff_core.resolve_quality_check_steps(cfg={"quality_check_steps": 0}))
            self.assertIsNone(handoff_core.resolve_quality_check_steps(cfg={"quality_check_steps": None}))

            self.assertEqual(handoff_core.resolve_handoff_retention_days(cfg={}), 30)
            self.assertEqual(handoff_core.resolve_handoff_retention_days(cfg={"handoff_retention_days": 7}), 7)
            self.assertIsNone(handoff_core.resolve_handoff_retention_days(cfg={"handoff_retention_days": 0}))
            self.assertIsNone(handoff_core.resolve_handoff_retention_days(cfg={"handoff_retention_days": None}))
            self.assertIsNone(handoff_core.resolve_handoff_retention_days(cfg={"handoff_retention_days": False}))
            self.assertEqual(handoff_core.resolve_handoff_retention_days(cfg={"handoff_retention_days": -5}), 30)
            self.assertEqual(handoff_core.resolve_handoff_retention_days(cfg={"handoff_retention_days": True}), 30)
            self.assertEqual(handoff_core.resolve_handoff_retention_days(cfg={"handoff_retention_days": "30"}), 30)

        # Shared burst headroom helper
        self.assertTrue(handoff_core.is_burst_headroom_hit(75_000, 100_000, 10_000, 0.85))
        self.assertFalse(handoff_core.is_burst_headroom_hit(74_000, 100_000, 10_000, 0.85))
        self.assertFalse(handoff_core.is_burst_headroom_hit(85_000, 100_000, 0, 0.85))
        self.assertFalse(handoff_core.is_burst_headroom_hit(None, 100_000, 20_000, 0.85))
        self.assertFalse(handoff_core.is_burst_headroom_hit(True, 100_000, 20_000, 0.85))  # type: ignore[arg-type]

    def test_locked_update_json_identifiers_iso_and_json_extractors(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "state.json"
            barrier = threading.Barrier(2)
            errors: list[BaseException] = []

            def worker(key: str, value: str) -> None:
                try:
                    barrier.wait(timeout=5)
                    for idx in range(10):
                        handoff_core.locked_update_json(
                            target,
                            lambda d, k=key, v=value, i=idx: {**d, f"{k}_{i}": v},
                        )
                except BaseException as exc:  # pragma: no cover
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

            out_verified = Path(tmpdir) / "verified.json"
            handoff_core.write_verified_json(out_verified, {"ok": True, "zh": "中文"})
            self.assertEqual(json.loads(out_verified.read_text(encoding="utf-8")), {"ok": True, "zh": "中文"})

            # Non-blocking bounded lock timeout raises TimeoutError (OSError subclass)
            if handoff_core.fcntl is not None:
                lock_target = Path(tmpdir) / "contended.json"
                lock_file = lock_target.parent / f"{lock_target.name}.lock"
                with open(lock_file, "a+", encoding="utf-8") as held:
                    handoff_core.fcntl.flock(held.fileno(), handoff_core.fcntl.LOCK_EX)
                    try:
                        with self.assertRaises(TimeoutError):
                            handoff_core.locked_update_json(
                                lock_target,
                                lambda d: {**d, "x": 1},
                                timeout_sec=0.05,
                            )
                    finally:
                        handoff_core.fcntl.flock(held.fileno(), handoff_core.fcntl.LOCK_UN)

        for bad_id in ("", "   ", "../evil", "a/b", "a\\b", ".", ".."):
            with self.assertRaises(ValueError):
                handoff_core.validate_identifier(bad_id, "handoff_id")

        dt_z = handoff_core.parse_iso_utc("2026-10-15T10:00:00Z")
        dt_off = handoff_core.parse_iso_utc("2026-10-15T18:00:00+08:00")
        self.assertEqual(dt_z, dt_off)

        wrapped = "Command output:\n" + json.dumps({"command": "confirm", "status": "verified"}, indent=2)
        self.assertEqual(
            handoff_core.extract_tool_json_objects(wrapped),
            [{"command": "confirm", "status": "verified"}],
        )
        # Single-line JSON literals/arrays/logs must NOT mask multi-line embedded confirm JSON
        mixed_literal = (
            'Command output:\n"ok"\n[1, 2]\n'
            + json.dumps({"command": "confirm", "handoff_id": "ho-1", "status": "verified"}, indent=2)
        )
        self.assertEqual(
            handoff_core.extract_tool_json_objects(mixed_literal),
            [{"command": "confirm", "handoff_id": "ho-1", "status": "verified"}],
        )
        mixed_log_and_multiline = (
            '{"event": "start"}\nCommand output:\n'
            + json.dumps({"command": "confirm", "handoff_id": "ho-2", "status": "verified"}, indent=2)
        )
        extracted_mixed = handoff_core.extract_tool_json_objects(mixed_log_and_multiline)
        self.assertIn({"command": "confirm", "handoff_id": "ho-2", "status": "verified"}, extracted_mixed)

    def test_read_json_safe_and_load_transcript_full_contents_handle_invalid_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            bad_json = root / "bad_utf8.json"
            bad_json.write_bytes(b"\xff\xfe\x80\x81")
            self.assertEqual(handoff_core.read_json_safe(bad_json, default={"fallback": True}), {"fallback": True})

            tx_path = root / "transcript.jsonl"
            full_path = root / "transcript_full.jsonl"
            valid_line = (json.dumps({"step_index": 2, "content": "ok-content"}) + "\n").encode("utf-8")
            bad_tail = b'{"step_index": 3, "content": "\xff\xfe'
            full_path.write_bytes(valid_line + bad_tail)

            non_strict = handoff_core.load_transcript_full_contents(tx_path, strict=False)
            self.assertEqual(non_strict, {2: "ok-content"})

            with self.assertRaises(ValueError):
                handoff_core.load_transcript_full_contents(tx_path, strict=True)

    def test_core_provider_prefixes_gpt50_boundary_disable_flags_l2_90_and_compaction_status(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_CLI_AUTO_COMPACT_OVERRIDE", None)
            self.assertEqual(
                handoff_core.resolve_context_window("google/gemini-4-neon"),
                (512_000, "builtin_default"),
            )
            self.assertEqual(
                handoff_core.resolve_context_window("gemini-4-hydrogen-medium"),
                (512_000, "builtin_default"),
            )
            self.assertEqual(
                handoff_core.resolve_context_window("Gemini 4 Neon High"),
                (512_000, "builtin_default"),
            )
            self.assertEqual(
                handoff_core.resolve_context_window("anthropic/claude-sonnet-5-5"),
                (840_000, "builtin_default"),
            )
            self.assertEqual(
                handoff_core.resolve_context_window("Claude Opus 5.5 Medium"),
                (840_000, "builtin_default"),
            )
            self.assertEqual(
                handoff_core.resolve_context_window("openai/gpt-5"),
                (None, "unknown"),
            )
            self.assertEqual(
                handoff_core.resolve_context_window("openai/gpt-5-turbo"),
                (None, "unknown"),
            )
            self.assertEqual(
                handoff_core.resolve_context_window("models/gemini-4-carbon"),
                (512_000, "builtin_default"),
            )
            # gpt-50 must NOT accidentally match gpt-5
            self.assertEqual(
                handoff_core.resolve_context_window("gpt-50"),
                (None, "unknown"),
            )
            self.assertEqual(
                handoff_core.resolve_context_window("openai/gpt-50"),
                (None, "unknown"),
            )
            # config.json shares the exact same provider-prefix stripping & boundary guards
            cfg_win = {
                "context_windows": {
                    "claude-opus-4-6": 1_000_000,
                    "gpt-5": 400_000,
                }
            }
            self.assertEqual(
                handoff_core.resolve_context_window("anthropic/claude-opus-4-6", cfg=cfg_win),
                (1_000_000, "config_file"),
            )
            self.assertEqual(
                handoff_core.resolve_context_window("openai/gpt-5-turbo", cfg=cfg_win),
                (400_000, "config_file"),
            )
            self.assertEqual(
                handoff_core.resolve_context_window("gpt-50", cfg=cfg_win),
                (None, "unknown"),
            )
            self.assertEqual(
                handoff_core.resolve_context_window("openai/gpt-50", cfg=cfg_win),
                (None, "unknown"),
            )
            # Exact provider-prefixed config key still wins over unprefixed key
            cfg_exact_pref = {
                "context_windows": {
                    "anthropic/claude-opus-4-6": 900_000,
                    "claude-opus-4-6": 1_000_000,
                }
            }
            self.assertEqual(
                handoff_core.resolve_context_window("anthropic/claude-opus-4-6", cfg=cfg_exact_pref),
                (900_000, "config_file"),
            )
            # Shared is_compaction_drop honors model-switch guard
            self.assertFalse(
                handoff_core.is_compaction_drop(100_000, 60_000, prev_model="model-a", cur_model="model-b")
            )
            self.assertTrue(
                handoff_core.is_compaction_drop(100_000, 60_000, prev_model="model-a", cur_model="model-a")
            )

        # quality_check_tokens / quality_check_steps disabled via False
        self.assertIsNone(
            handoff_core.resolve_quality_check_tokens(cfg={"quality_check_tokens": False})
        )
        self.assertIsNone(
            handoff_core.resolve_quality_check_steps(cfg={"quality_check_steps": False})
        )

        # l2_ratio: 0.90 without explicit burst_l2_ratio must NOT be silently dropped
        self.assertEqual(
            handoff_core.resolve_monitoring_thresholds(cfg={"l2_ratio": 0.90}),
            {"l1_ratio": 0.70, "l2_ratio": 0.90, "burst_l2_ratio": 0.90},
        )

        # is_explicit_compaction_step ignores RUNNING, PENDING, IN_PROGRESS, SKIPPED
        for incomplete in ("RUNNING", "PENDING", "IN_PROGRESS", "SKIPPED", "CANCELLED", "FAILED"):
            with self.subTest(status=incomplete):
                self.assertFalse(
                    handoff_core.is_explicit_compaction_step(
                        {"type": "CHECKPOINT", "status": incomplete}
                    )
                )
        self.assertTrue(
            handoff_core.is_explicit_compaction_step({"type": "CHECKPOINT", "status": "DONE"})
        )
        self.assertTrue(
            handoff_core.is_explicit_compaction_step({"type": "CONTEXT_COMPACTION"})
        )


class TestHandoffPacket(unittest.TestCase):
    def test_schema_has_9_sections_and_no_codex_goal_status_or_backup_packet(self) -> None:
        self.assertEqual(len(handoff_packet.REQUIRED_SECTIONS), 9)
        self.assertEqual(
            handoff_packet.REQUIRED_SECTION_FIELDS["Handoff State"],
            ("Source archival", "Trigger & usage"),
        )
        self.assertNotIn("Goal status", handoff_packet.TEMPLATE)
        self.assertNotIn("Backup packet", handoff_packet.TEMPLATE)

        sections, parse_errors = handoff_packet.parse_sections(handoff_packet.TEMPLATE)
        self.assertEqual(parse_errors, [])
        self.assertEqual(tuple(sections.keys()), handoff_packet.REQUIRED_SECTIONS)

    def test_validation_rules_verified_boundary_fences_and_10_secrets(self) -> None:
        res_ok = handoff_packet.validate_packet_text(_make_valid_packet())
        self.assertTrue(res_ok["valid"], res_ok["errors"])
        self.assertNotIn("goal_status", res_ok)

        # Rejects UNVERIFIED entry line in ## Verified
        res_mixed = handoff_packet.validate_packet_text(
            _make_valid_packet(verified="- VERIFIED — Core tests pass.\n- UNVERIFIED — Pending run.")
        )
        self.assertFalse(res_mixed["valid"])
        self.assertTrue(any("UNVERIFIED" in e for e in res_mixed["errors"]))

        # Allows mid-sentence mention of VERIFIED/UNVERIFIED in ## Verified
        res_prose = handoff_packet.validate_packet_text(
            _make_valid_packet(verified="- VERIFIED — Guard prevents conflating VERIFIED/UNVERIFIED facts.")
        )
        self.assertTrue(res_prose["valid"], res_prose["errors"])

        # Rejects empty field newline bleed (LF & CRLF)
        res_lf = handoff_packet.validate_packet_text(_make_valid_packet(reply_language=""))
        self.assertFalse(res_lf["valid"])
        res_crlf = handoff_packet.validate_packet_text(
            _make_valid_packet().replace(
                "- Reply language: English\n- Locale or time zone: UTC\n",
                "- Reply language:\r\n- Locale or time zone: UTC\r\n",
            )
        )
        self.assertFalse(res_crlf["valid"])

        # CommonMark fenced headings ignored; duplicate outside fence rejected
        fenced = (
            "```markdown\n## Goal & Acceptance Criteria\nIgnored.\n```\n"
            "~~~\n## Next Action & Sentinel\nAlso ignored.\n~~~"
        )
        self.assertTrue(handoff_packet.validate_packet_text(_make_valid_packet(extra_body=fenced))["valid"])
        res_dup = handoff_packet.validate_packet_text(
            _make_valid_packet() + "\n## Goal & Acceptance Criteria\nDup.\n"
        )
        self.assertFalse(res_dup["valid"])
        self.assertTrue(any("Duplicate" in e for e in res_dup["errors"]))

        # Placeholders rejected
        for ph in ("[TODO: fix]", "[TBD]", "[FILL: item]"):
            self.assertFalse(handoff_packet.validate_packet_text(_make_valid_packet(extra_body=ph))["valid"])

        # Size limits (> 12000 error, < 400 warning)
        self.assertFalse(
            handoff_packet.validate_packet_text(_make_valid_packet(extra_body="x" * 12_500))["valid"]
        )
        self.assertTrue(handoff_packet.validate_packet_text("## Goal & Acceptance Criteria\nHi\n")["warnings"])

        # All 15 secret patterns detected
        self.assertEqual(len(handoff_packet.SECRET_PATTERNS), 15)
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
            ("password-assign", "client_secret = 'superSecretClientVal12345'"),
            ("cred-url", "https://admin:SuperSecretPass99@db.example.com/app"),
            ("gitlab-pat", "glpat-abcdefghij1234567890"),
            ("npm-token", "npm_1234567890abcdefghijklmnopqrstuvwxyz"),
            ("pypi-token", "pypi-AgEIcHlwaS5vcmcCJDEyMzQ1Njc4OTBhYmNkZWZnaGlq"),
        ]
        for label, sample in secret_samples:
            with self.subTest(secret=label):
                self.assertFalse(
                    handoff_packet.validate_packet_text(_make_valid_packet(extra_body=sample))["valid"]
                )

        # Chinese UTF-8 & single-char root path
        zh_res = handoff_packet.validate_packet_text(
            _make_valid_packet(goal="完成中文交接测试", reply_language="中文", locale_tz="Asia/Shanghai", path="/")
        )
        self.assertTrue(zh_res["valid"], zh_res["errors"])

    def test_clean_goal_title_line_preserves_dunder_and_build_prompt_excludes_backup_path(self) -> None:
        cases = [
            ("- 目标：修复标题解析问题", "Handoff: 修复标题解析问题"),
            ("- **Goal**: Fix `__init__` and __main__ handling", "Handoff: Fix `__init__` and __main__ handling"),
            ("* [ ] Add regression tests", "Handoff: Add regression tests"),
            ("1. Refactor parser", "Handoff: Refactor parser"),
            ("> ### Verify **auth** flow", "Handoff: Verify auth flow"),
            ("- Handoff: Already prefixed", "Handoff: Already prefixed"),
            ("---\n- \n- Real goal on third line", "Handoff: Real goal on third line"),
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(
                    handoff_packet.normalize_handoff_title(None, {"Goal & Acceptance Criteria": body}),
                    expected,
                )

        prompt = handoff_packet.build_destination_prompt(
            cli_path=SCRIPTS_DIR / "handoff_cli.py",
            handoff_id="hoff-prompt-1",
            chain_id="chain-prompt-1",
            source_id="src-prompt-1",
            packet_text=_make_valid_packet(),
            portable_projectless=False,
            archival_authorized=True,
        )
        self.assertIn("confirm --handoff-id hoff-prompt-1", prompt)
        self.assertNotIn("backup_packet_path", prompt)
        self.assertNotIn("/backups/", prompt)
        self.assertNotIn("verify-destination", prompt)
        self.assertNotIn("report-handshake", prompt)

        spaced_cli = Path("/tmp/my scripts/context handoff/handoff_cli.py")
        prompt_spaced = handoff_packet.build_destination_prompt(
            cli_path=spaced_cli,
            handoff_id="hoff space;id",
            chain_id="chain-prompt-2",
            source_id="src-prompt-2",
            packet_text=_make_valid_packet(),
            portable_projectless=False,
            archival_authorized=False,
        )
        self.assertIn(
            "python3 '/tmp/my scripts/context handoff/handoff_cli.py' confirm --handoff-id 'hoff space;id'",
            prompt_spaced,
        )

        # confirm_cwd propagates --cwd when source handoff targeted a subdirectory
        prompt_cwd = handoff_packet.build_destination_prompt(
            cli_path=SCRIPTS_DIR / "handoff_cli.py",
            handoff_id="hoff-sub-1",
            chain_id="chain-sub-1",
            source_id="src-sub-1",
            packet_text=_make_valid_packet(),
            portable_projectless=False,
            archival_authorized=False,
            confirm_cwd="/workspace/my subrepo",
        )
        self.assertIn("--cwd '/workspace/my subrepo'", prompt_cwd)

    def test_v04_packet_header_enums_fenced_todo_backup_leak_and_warnings(self) -> None:
        # Missing header keys rejected
        no_hdr = _make_valid_packet().split("## Goal & Acceptance Criteria", 1)[1]
        res_no_hdr = handoff_packet.validate_packet_text("## Goal & Acceptance Criteria" + no_hdr)
        self.assertFalse(res_no_hdr["valid"])
        self.assertTrue(any("header" in e.lower() for e in res_no_hdr["errors"]))

        # Invalid enum values rejected
        bad_arch = _make_valid_packet().replace("- Source archival: authorized", "- Source archival: maybe")
        self.assertFalse(handoff_packet.validate_packet_text(bad_arch)["valid"])
        bad_kind = _make_valid_packet().replace("- Kind: primary git checkout", "- Kind: mysterious")
        self.assertFalse(handoff_packet.validate_packet_text(bad_kind)["valid"])
        bad_compat = _make_valid_packet().replace("- Compatibility: compatible", "- Compatibility: whatever")
        self.assertFalse(handoff_packet.validate_packet_text(bad_compat)["valid"])

        # Source backup path leakage rejected
        leaked = _make_valid_packet(extra_body="- See /tmp/plugin_data/backups/hoff-abcdef123456.md")
        res_leak = handoff_packet.validate_packet_text(leaked)
        self.assertFalse(res_leak["valid"])
        self.assertTrue(any("backup" in e.lower() for e in res_leak["errors"]))

        # Reverse evidence boundary: VERIFIED line in Unverified & Open, or inline (UNVERIFIED) in Verified
        res_rev = handoff_packet.validate_packet_text(
            _make_valid_packet(unverified="- UNVERIFIED — Open.\n- VERIFIED — Wrong section.")
        )
        self.assertFalse(res_rev["valid"])
        res_inline_unv = handoff_packet.validate_packet_text(
            _make_valid_packet(verified="- VERIFIED — Partial check (UNVERIFIED).")
        )
        self.assertFalse(res_inline_unv["valid"])

        # [TODO] inside fenced code block is allowed; outside is rejected
        fenced_todo = "```python\n# [TODO: example inside code fence]\npass\n```"
        res_fenced = handoff_packet.validate_packet_text(_make_valid_packet(extra_body=fenced_todo))
        self.assertTrue(res_fenced["valid"], res_fenced["errors"])
        self.assertIsInstance(res_fenced["estimated_tokens"], int)
        self.assertGreater(res_fenced["estimated_tokens"], 0)

        # Warnings for hardcoded --permissions-verified in sentinel and non-null savings_percent
        hardcoded_perm = _make_valid_packet().replace(
            "- Run confirm, check cwd matches Path, and proceed with next step.",
            "- Run `python3 handoff_cli.py confirm --handoff-id hoff-1 --permissions-verified`.",
        )
        res_warn_perm = handoff_packet.validate_packet_text(hardcoded_perm)
        self.assertTrue(res_warn_perm["valid"], res_warn_perm["errors"])
        self.assertTrue(any("permissions-verified" in w for w in res_warn_perm["warnings"]))

        bad_savings = _make_valid_packet(extra_body="- Claimed savings_percent=42% after handoff.")
        res_warn_sav = handoff_packet.validate_packet_text(bad_savings)
        self.assertTrue(res_warn_sav["valid"], res_warn_sav["errors"])
        self.assertTrue(any("savings_percent" in w for w in res_warn_sav["warnings"]))

        # Hydrate supports parent_handoff_id, chain_hop, tracked_repos, dirty_summary
        hydrated = handoff_packet.hydrate_packet_template(
            now_iso="2026-12-07T00:00:00Z",
            handoff_id="hoff-2",
            chain_id="chain-1",
            source_id="src-1",
            project_id="proj-1",
            ws_info={
                "workspace_kind": "projectless directory",
                "cwd": "/ws",
                "tracked_repos": [{"path": "/ws/sub", "branch": "main", "head": "abc1234", "status_summary": "clean"}],
            },
            compatibility_desc="portable-projectless",
            usage_summary="test",
            archival_authorized=False,
            parent_handoff_id="hoff-1",
            chain_hop=2,
        )
        self.assertIn("- Parent handoff: hoff-1", hydrated)
        self.assertIn("- Chain hop: 2", hydrated)
        self.assertIn("- Tracked subrepos:", hydrated)

    def test_packet_secret_filtering_fenced_boundaries_custom_backup_and_prompt_data_dir(self) -> None:
        # 1. Benign code attribute references and redacted/placeholder values must NOT trigger secret errors
        benign_samples = [
            "csrf_token=args.csrf_token",
            "password = config.db_password",
            "access_token = self.access_token",
            "password = os.environ.get('DB_PASS')",
            "api_key = 'REDACTED_API_KEY_123456'",
            "password = 'PLACEHOLDER_PASSWORD_123'",
            "password = 'EXAMPLE_SECRET_VALUE'",
            "password = 'CHANGEME_PASSWORD_123'",
            "api_key = 'YOUR_API_KEY_HERE_1234'",
            "password = '****************'",
            "https://user:<password>@host.internal/db",
            "https://user:password@host.internal/db",
            "https://user:REDACTED@host.internal/db",
        ]
        for sample in benign_samples:
            with self.subTest(benign=sample):
                res = handoff_packet.validate_packet_text(_make_valid_packet(extra_body=sample))
                self.assertTrue(res["valid"], f"Unexpected error for {sample!r}: {res['errors']}")

        # Real secrets after a benign match in the same packet MUST still be blocked
        mixed_secret = "csrf_token=args.csrf_token\nclient_secret = 'superSecretClientVal12345'"
        self.assertFalse(
            handoff_packet.validate_packet_text(_make_valid_packet(extra_body=mixed_secret))["valid"]
        )
        # Dotted password in URL must still be blocked
        self.assertFalse(
            handoff_packet.validate_packet_text(
                _make_valid_packet(extra_body="https://admin:first.second.third@db.example.com/app")
            )["valid"]
        )

        # 2. Fenced code block stripping for required fields and Verified / Unverified boundaries
        fenced_unv_in_ver = (
            "- VERIFIED — Core tests pass.\n"
            "```markdown\n- UNVERIFIED — example inside code fence\n```"
        )
        res_fenced_ver = handoff_packet.validate_packet_text(_make_valid_packet(verified=fenced_unv_in_ver))
        self.assertTrue(res_fenced_ver["valid"], res_fenced_ver["errors"])

        # Required field ONLY inside fenced block must fail
        fenced_field_only = _make_valid_packet().replace(
            "- Reply language: English\n- Locale or time zone: UTC",
            "```yaml\n- Reply language: English\n- Locale or time zone: UTC\n```",
        )
        res_fenced_field = handoff_packet.validate_packet_text(fenced_field_only)
        self.assertFalse(res_fenced_field["valid"])

        # Backtick/bracket markers and inline (VERIFIED) in Unverified & Open
        for bad_ver in ("- `UNVERIFIED` — pending", "- [UNVERIFIED] — pending"):
            with self.subTest(bad_ver=bad_ver):
                res = handoff_packet.validate_packet_text(
                    _make_valid_packet(verified=f"- VERIFIED — ok.\n{bad_ver}")
                )
                self.assertFalse(res["valid"])
        for bad_unv in (
            "- `VERIFIED` — wrong section",
            "- [VERIFIED] — wrong section",
            "- UNVERIFIED — mixed (VERIFIED) claim",
        ):
            with self.subTest(bad_unv=bad_unv):
                res = handoff_packet.validate_packet_text(
                    _make_valid_packet(unverified=f"- UNVERIFIED — open.\n{bad_unv}")
                )
                self.assertFalse(res["valid"])

        # 3. Custom ID and relative backup path leaks rejected
        for leak in ("See backups/custom-id.md", "Path: /var/tmp/backups/my.custom_1.md"):
            with self.subTest(leak=leak):
                res = handoff_packet.validate_packet_text(_make_valid_packet(extra_body=leak))
                self.assertFalse(res["valid"])
                self.assertTrue(any("backup" in e.lower() for e in res["errors"]))

        # 4. Header Handoff ID validation & 'unavailable' rejection
        bad_hid = _make_valid_packet().replace("- Handoff ID: hoff-test-001", "- Handoff ID: ../evil")
        self.assertFalse(handoff_packet.validate_packet_text(bad_hid)["valid"])
        for hdr_orig, hdr_bad in (
            ("- Created: 2026-12-07T13:00:00Z", "- Created: unavailable"),
            ("- Handoff ID: hoff-test-001", "- Handoff ID: unavailable"),
            ("- Chain ID: chain-test-001", "- Chain ID: unavailable"),
        ):
            with self.subTest(hdr_bad=hdr_bad):
                res = handoff_packet.validate_packet_text(_make_valid_packet().replace(hdr_orig, hdr_bad))
                self.assertFalse(res["valid"])

        # 5. savings_percent=`null` / "null" / 'null' and wrapped/CJK-punctuated forms produce NO warning
        for ok_sav in (
            "Reported savings_percent=`null`.",
            'Reported savings_percent="null".',
            "Reported savings_percent='null'.",
            "Reported savings_percent=null.",
            "账本严守 Fail-Closed 且 `savings_percent=null`、会话状态零泄漏。",
            "Requires `savings_percent=null`.",
            "Requires `savings_percent=none` in output.",
            'Requires "savings_percent=null"、and zero leaks.',
            "Requires 'savings_percent=null'，and zero leaks.",
            "Requires **savings_percent=null**。",
            "账本 savings_percent=`null`、状态正常。",
            "指标 savings_percent=null、无误报。",
            "指标 savings_percent=null，已确认。",
            "指标 savings_percent=null。",
            "指标 savings_percent=null；继续。",
            "（savings_percent=null）",
            "“savings_percent=null”",
            "{savings_percent: null}",
            "|savings_percent=null|",
        ):
            with self.subTest(ok_sav=ok_sav):
                res = handoff_packet.validate_packet_text(_make_valid_packet(extra_body=ok_sav))
                self.assertTrue(res["valid"], res["errors"])
                self.assertFalse(any("savings_percent" in w for w in res["warnings"]), res["warnings"])

        for bad_sav in (
            "Claimed `savings_percent=42%`、done.",
            "Claimed savings_percent=0、done.",
            "Claimed savings_percent=null%、done.",
            "Claimed savings_percent=nullified、done.",
            'Claimed savings_percent=null"42% done.',
            'Claimed savings_percent="null done.',
        ):
            with self.subTest(bad_sav=bad_sav):
                res = handoff_packet.validate_packet_text(_make_valid_packet(extra_body=bad_sav))
                self.assertTrue(res["valid"], res["errors"])
                self.assertTrue(any("savings_percent" in w for w in res["warnings"]), f"Expected warning for {bad_sav!r}")

        # 6. _HARDCODED_PERMS_CONFIRM_RE ignores prose, catches CLI command including line continuation
        prose_sentinel = _make_valid_packet().replace(
            "- Run confirm, check cwd matches Path, and proceed with next step.",
            "- After confirming permissions, pass --permissions-verified to confirm only if verified.",
        )
        res_prose = handoff_packet.validate_packet_text(prose_sentinel)
        self.assertTrue(res_prose["valid"], res_prose["errors"])
        self.assertFalse(any("permissions-verified" in w for w in res_prose["warnings"]), res_prose["warnings"])

        cont_sentinel = _make_valid_packet().replace(
            "- Run confirm, check cwd matches Path, and proceed with next step.",
            "```bash\npython3 handoff_cli.py confirm \\\n  --handoff-id hoff-1 \\\n  --permissions-verified\n```",
        )
        res_cont = handoff_packet.validate_packet_text(cont_sentinel)
        self.assertTrue(res_cont["valid"], res_cont["errors"])
        self.assertTrue(any("permissions-verified" in w for w in res_cont["warnings"]), res_cont["warnings"])

        # 7. hydrate_packet_template includes porcelain_sha256 and uses single-pass replacement
        hydrated_git = handoff_packet.hydrate_packet_template(
            now_iso="2026-12-07T00:00:00Z",
            handoff_id="hoff-single-pass",
            chain_id="chain-sp",
            source_id="src-sp",
            project_id="proj-sp",
            ws_info={
                "workspace_kind": "primary git checkout",
                "cwd": "/ws/repo",
                "repo_name": "repo",
                "branch": "main",
                "head": "abc1234",
                "status_summary": "clean",
                "diff_sha256": "deadbeef",
                "porcelain_sha256": "cafebabe",
            },
            compatibility_desc="compatible",
            usage_summary="usage-ok",
            archival_authorized=True,
            goal="Keep literal [FILL: handoff ID] untouched in goal text",
        )
        self.assertIn("diff_sha256=deadbeef; porcelain_sha256=cafebabe", hydrated_git)
        self.assertIn("Keep literal [FILL: handoff ID] untouched in goal text", hydrated_git)

        # 8. build_destination_prompt includes --data-dir for non-default data_dir and omits for default
        custom_dd = Path("/tmp/my custom data dir/handoff")
        prompt_custom = handoff_packet.build_destination_prompt(
            cli_path=SCRIPTS_DIR / "handoff_cli.py",
            handoff_id="hoff-dd-1",
            chain_id="chain-dd-1",
            source_id="src-dd-1",
            packet_text=_make_valid_packet(),
            portable_projectless=False,
            archival_authorized=False,
            data_dir=custom_dd,
        )
        self.assertIn(f"--data-dir '{custom_dd.resolve()}'", prompt_custom)

        default_dd = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "context-handoff"
        prompt_default = handoff_packet.build_destination_prompt(
            cli_path=SCRIPTS_DIR / "handoff_cli.py",
            handoff_id="hoff-dd-2",
            chain_id="chain-dd-2",
            source_id="src-dd-2",
            packet_text=_make_valid_packet(),
            portable_projectless=False,
            archival_authorized=False,
            data_dir=default_dd,
        )
        self.assertNotIn("--data-dir", prompt_default)

    def test_template_guidance_and_dirty_workspace_code_map_placeholder(self) -> None:
        sections, parse_errors = handoff_packet.parse_sections(handoff_packet.TEMPLATE)
        self.assertEqual(parse_errors, [])
        self.assertEqual(tuple(sections.keys()), handoff_packet.REQUIRED_SECTIONS)

        constraints_placeholder = sections["Constraints"].lower()
        self.assertIn("decisions", constraints_placeholder)
        self.assertIn("rationale", constraints_placeholder)
        self.assertIn("commands", constraints_placeholder)
        self.assertIn("environment", constraints_placeholder)

        verified_placeholder = sections["Verified"].lower()
        self.assertIn("commands", verified_placeholder)
        self.assertIn("code map", verified_placeholder)

        unverified_placeholder = sections["Unverified & Open"].lower()
        self.assertIn("decisions", unverified_placeholder)
        self.assertIn("checks", unverified_placeholder)

        discarded_placeholder = sections["Discarded Approaches"].lower()
        self.assertIn("rationale", discarded_placeholder)

        sentinel_placeholder = sections["Next Action & Sentinel"].lower()
        self.assertIn("smallest sentinel", sentinel_placeholder)
        self.assertIn("next step", sentinel_placeholder)

        # Clean primary git repo: no uncommitted-intent placeholder added
        hydrated_clean = handoff_packet.hydrate_packet_template(
            now_iso="2026-12-11T00:00:00Z",
            handoff_id="hoff-clean-01",
            chain_id="chain-clean",
            source_id="src-clean",
            project_id="proj-clean",
            ws_info={
                "workspace_kind": "primary git checkout",
                "cwd": "/ws/clean-repo",
                "repo_name": "clean-repo",
                "branch": "main",
                "head": "abc1234",
                "dirty": False,
                "status_summary": "clean",
                "diff_sha256": "e3b0c442",
                "porcelain_sha256": "e3b0c442",
            },
            compatibility_desc="compatible",
            usage_summary="usage-clean",
            archival_authorized=False,
        )
        self.assertNotIn("Uncommitted intent & code map", hydrated_clean)

        # Dirty primary git repo: auto-inserts [FILL: ...] placeholder inside Workspace
        hydrated_dirty = handoff_packet.hydrate_packet_template(
            now_iso="2026-12-11T00:00:00Z",
            handoff_id="hoff-dirty-01",
            chain_id="chain-dirty",
            source_id="src-dirty",
            project_id="proj-dirty",
            ws_info={
                "workspace_kind": "primary git checkout",
                "cwd": "/ws/dirty-repo",
                "repo_name": "dirty-repo",
                "branch": "feat/x",
                "head": "def5678",
                "dirty": True,
                "dirty_summary": "M src/app.py",
                "status_summary": "dirty (1 modified)",
                "diff_sha256": "1111aaaa",
                "porcelain_sha256": "2222bbbb",
            },
            compatibility_desc="compatible",
            usage_summary="usage-dirty",
            archival_authorized=False,
        )
        dirty_sections, dirty_parse_errors = handoff_packet.parse_sections(hydrated_dirty)
        self.assertEqual(dirty_parse_errors, [])
        ws_dirty = dirty_sections["Workspace"]
        self.assertIn(
            "- Uncommitted intent & code map: [FILL:",
            ws_dirty,
        )
        # Leaving only the dirty-workspace [FILL] unfilled still fails validation
        filled_except_dirty = (
            _make_valid_packet()
            .replace(
                "- Working state: clean",
                "- Working state: dirty (1 modified)\n"
                "- Dirty summary: M src/app.py\n"
                "- Uncommitted intent & code map: [FILL: intent of uncommitted edits and active files/symbols]",
            )
        )
        val_dirty = handoff_packet.validate_packet_text(filled_except_dirty)
        self.assertFalse(val_dirty["valid"])
        self.assertTrue(any("placeholder" in e.lower() for e in val_dirty["errors"]), val_dirty["errors"])

        # Projectless directory: clean tracked subrepo omits field, dirty tracked subrepo adds it
        hydrated_sub_clean = handoff_packet.hydrate_packet_template(
            now_iso="2026-12-11T00:00:00Z",
            handoff_id="hoff-sub-clean",
            chain_id="chain-sub",
            source_id="src-sub",
            project_id="proj-sub",
            ws_info={
                "workspace_kind": "projectless directory",
                "cwd": "/ws",
                "tracked_repos": [
                    {
                        "path": "/ws/sub",
                        "branch": "main",
                        "head": "abc1234",
                        "dirty": False,
                        "status_summary": "clean",
                    }
                ],
            },
            compatibility_desc="portable-projectless",
            usage_summary="usage-sub",
            archival_authorized=False,
        )
        self.assertNotIn("Uncommitted intent & code map", hydrated_sub_clean)

        hydrated_sub_dirty = handoff_packet.hydrate_packet_template(
            now_iso="2026-12-11T00:00:00Z",
            handoff_id="hoff-sub-dirty",
            chain_id="chain-sub",
            source_id="src-sub",
            project_id="proj-sub",
            ws_info={
                "workspace_kind": "projectless directory",
                "cwd": "/ws",
                "tracked_repos": [
                    {
                        "path": "/ws/sub",
                        "branch": "main",
                        "head": "abc1234",
                        "dirty": True,
                        "status_summary": "dirty (1 modified)",
                    }
                ],
            },
            compatibility_desc="portable-projectless",
            usage_summary="usage-sub",
            archival_authorized=False,
        )
        sub_dirty_sections, _ = handoff_packet.parse_sections(hydrated_sub_dirty)
        self.assertIn("- Uncommitted intent & code map: [FILL:", sub_dirty_sections["Workspace"])


class TestHandoffWorkspace(unittest.TestCase):
    def test_linked_worktree_inside_vs_outside_declared_root_and_fail_closed_compare(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "primary_repo"
            _init_git_repo(repo)
            wt = root / "linked_wt"
            subprocess.run(
                ["git", "worktree", "add", str(wt), "-b", "wt-feat"],
                cwd=str(repo),
                check=True,
                capture_output=True,
                text=True,
            )

            # Linked worktree INSIDE declared root -> compatible!
            ws_wt_ok = handoff_workspace.detect_workspace_info(wt, [wt])
            self.assertEqual(ws_wt_ok["workspace_kind"], "linked worktree")
            self.assertTrue(ws_wt_ok["compatible"])
            self.assertEqual(handoff_workspace.format_workspace_compatibility_desc(ws_wt_ok), "compatible")

            # Linked worktree OUTSIDE declared root -> incompatible!
            ws_wt_bad = handoff_workspace.detect_workspace_info(wt, [repo])
            self.assertEqual(ws_wt_bad["workspace_kind"], "linked worktree")
            self.assertFalse(ws_wt_bad["compatible"])
            self.assertIn("outside declared workspace roots", handoff_workspace.format_workspace_compatibility_desc(ws_wt_bad))

            # Primary checkout inside declared root -> compatible!
            ws_primary = handoff_workspace.detect_workspace_info(repo, [repo])
            self.assertEqual(ws_primary["workspace_kind"], "primary git checkout")
            self.assertTrue(ws_primary["compatible"])

            # compare_workspace fails closed on empty / non-dict expectations
            self.assertTrue(handoff_workspace.compare_workspace({}, ws_primary, portable=False))
            self.assertTrue(handoff_workspace.compare_workspace(None, ws_primary, portable=False))  # type: ignore[arg-type]
            self.assertEqual(handoff_workspace.compare_workspace(ws_wt_ok, ws_wt_ok, portable=False), [])

            # portable=True MUST fail closed against git checkouts, linked worktrees, and empty expected_ws
            nongit_dir = root / "nongit_portable"
            nongit_dir.mkdir()
            ws_nongit = handoff_workspace.detect_workspace_info(nongit_dir, portable_projectless=True)
            for bad_expected in (ws_primary, ws_wt_ok, {}, None):
                mismatches = handoff_workspace.compare_workspace(
                    bad_expected,  # type: ignore[arg-type]
                    ws_nongit,
                    portable=True,
                )
                self.assertTrue(mismatches, f"Expected portable mismatch for {bad_expected!r}")
                self.assertTrue(any("portable_workspace_mismatch" in m for m in mismatches), mismatches)

    def test_compare_workspace_detects_unborn_head_to_committed_head_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "unborn_repo"
            repo.mkdir()
            for cmd in (
                ["git", "init", "-b", "main"],
                ["git", "config", "user.email", "test@example.com"],
                ["git", "config", "user.name", "Test User"],
            ):
                subprocess.run(cmd, cwd=str(repo), check=True, capture_output=True, text=True)

            ws_unborn = handoff_workspace.detect_workspace_info(repo, [repo])
            self.assertEqual(ws_unborn["workspace_kind"], "primary git checkout")
            self.assertIsNone(ws_unborn["head"])
            # Unborn -> unborn matches
            self.assertEqual(handoff_workspace.compare_workspace(ws_unborn, ws_unborn, portable=False), [])

            # Create initial commit -> HEAD changes from None to SHA
            (repo / "a.txt").write_text("hello\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True, text=True)
            subprocess.run(["git", "commit", "-m", "first"], cwd=str(repo), check=True, capture_output=True, text=True)
            ws_committed = handoff_workspace.detect_workspace_info(repo, [repo])
            self.assertIsNotNone(ws_committed["head"])

            mismatches = handoff_workspace.compare_workspace(ws_unborn, ws_committed, portable=False)
            self.assertTrue(any("head_mismatch" in m for m in mismatches), mismatches)

            # Omitted 'head' key does not false-trigger unborn HEAD mismatch
            ws_omitted = dict(ws_committed)
            ws_omitted.pop("head")
            self.assertEqual(handoff_workspace.compare_workspace(ws_omitted, ws_committed, portable=False), [])

    def test_untracked_file_porcelain_drift_and_tracked_subrepo_portable_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_root = root / "projectless_root"
            proj_root.mkdir()
            subrepo = proj_root / "subrepo"
            _init_git_repo(subrepo)

            # 1. Primary git repo detects untracked file addition and edit via porcelain_sha256
            ws_clean = handoff_workspace.detect_workspace_info(subrepo, [subrepo])
            self.assertIsNotNone(ws_clean.get("porcelain_sha256"))
            self.assertEqual(handoff_workspace.compare_workspace(ws_clean, ws_clean, portable=False), [])

            untracked = subrepo / "scratch_new.py"
            untracked.write_text("x = 1\n", encoding="utf-8")
            ws_untracked1 = handoff_workspace.detect_workspace_info(subrepo, [subrepo])
            self.assertNotEqual(ws_clean["porcelain_sha256"], ws_untracked1["porcelain_sha256"])
            self.assertTrue(ws_untracked1.get("dirty_summary"))
            mismatches = handoff_workspace.compare_workspace(ws_clean, ws_untracked1, portable=False)
            self.assertTrue(any("porcelain_sha256_mismatch" in m for m in mismatches), mismatches)

            # Editing untracked file content also changes porcelain_sha256
            untracked.write_text("x = 2\n", encoding="utf-8")
            ws_untracked2 = handoff_workspace.detect_workspace_info(subrepo, [subrepo])
            self.assertNotEqual(ws_untracked1["porcelain_sha256"], ws_untracked2["porcelain_sha256"])
            untracked.unlink()

            # 2. Projectless root with tracked nested subrepo detects subrepo drift in portable mode
            ws_port_1 = handoff_workspace.detect_workspace_info(
                proj_root, [proj_root], portable_projectless=True, track_repos=[subrepo]
            )
            self.assertEqual(len(ws_port_1.get("tracked_repos", [])), 1)
            self.assertEqual(handoff_workspace.compare_workspace(ws_port_1, ws_port_1, portable=True), [])

            # Mutate nested subrepo (dirty tracked file) -> portable compare MUST detect drift
            (subrepo / "README.md").write_text("mutated\n", encoding="utf-8")
            ws_port_2 = handoff_workspace.detect_workspace_info(
                proj_root, [proj_root], portable_projectless=True, track_repos=[subrepo]
            )
            port_mismatches = handoff_workspace.compare_workspace(ws_port_1, ws_port_2, portable=True)
            self.assertTrue(any("tracked_repo_mismatch" in m for m in port_mismatches), port_mismatches)

    def test_hash_git_diff_avoids_stderr_deadlock_and_times_out_during_stream(self) -> None:
        real_popen = subprocess.Popen
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp)

            def _noisy_stderr_popen(cmd: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
                self.assertEqual(kwargs.get("stderr"), subprocess.DEVNULL)
                script = (
                    "import sys; "
                    "sys.stderr.write('W' * 200000); sys.stderr.flush(); "
                    "sys.stdout.buffer.write(b'diff-content'); sys.stdout.buffer.flush()"
                )
                return real_popen([sys.executable, "-c", script], **kwargs)  # type: ignore[arg-type]

            with mock.patch.object(handoff_workspace.subprocess, "Popen", side_effect=_noisy_stderr_popen):
                digest = handoff_workspace.hash_git_diff(repo_dir, unborn_head=False)
            part = hashlib.sha256(b"diff-content").digest()
            expected_combined = hashlib.sha256(b"CACHED:" + part + b"\x00WORKTREE:" + part).hexdigest()
            self.assertEqual(digest, expected_combined)

            def _hanging_popen(cmd: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
                return real_popen([sys.executable, "-c", "import time; time.sleep(5)"], **kwargs)  # type: ignore[arg-type]

            t0 = time.monotonic()
            with (
                mock.patch.object(handoff_workspace, "GIT_TIMEOUT_SEC", 0.15),
                mock.patch.object(handoff_workspace.subprocess, "Popen", side_effect=_hanging_popen),
            ):
                hung = handoff_workspace.hash_git_diff(repo_dir, unborn_head=False)
            self.assertIsNone(hung)
            self.assertLess(time.monotonic() - t0, 2.0)

    def test_porcelain_uall_untracked_dir_symlink_unborn_am_diff_and_tracked_unborn_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)

            # 1. hash_git_porcelain -uall detects file additions/edits/deletions inside a new untracked dir
            new_dir = repo / "untracked_pkg"
            new_dir.mkdir()
            f1 = new_dir / "a.py"
            f1.write_text("A = 1\n", encoding="utf-8")
            h1 = handoff_workspace.hash_git_porcelain(repo)
            self.assertIsNotNone(h1)

            f2 = new_dir / "b.py"
            f2.write_text("B = 1\n", encoding="utf-8")
            h2 = handoff_workspace.hash_git_porcelain(repo)
            self.assertNotEqual(h1, h2)

            f2.write_text("B = 2\n", encoding="utf-8")
            h3 = handoff_workspace.hash_git_porcelain(repo)
            self.assertNotEqual(h2, h3)

            # 2. Untracked symlink target change is detected by hash_git_porcelain
            link = new_dir / "sym_target"
            os.symlink("target_one", link)
            hs1 = handoff_workspace.hash_git_porcelain(repo)
            self.assertNotEqual(h3, hs1)

            link.unlink()
            os.symlink("target_two", link)
            hs2 = handoff_workspace.hash_git_porcelain(repo)
            self.assertNotEqual(hs1, hs2)

            # 3. hash_git_diff with unborn_head=True detects AM worktree edits and passes --no-ext-diff/--no-textconv
            unborn = root / "unborn_am"
            unborn.mkdir()
            for cmd in (
                ["git", "init", "-b", "main"],
                ["git", "config", "user.email", "test@example.com"],
                ["git", "config", "user.name", "Test User"],
            ):
                subprocess.run(cmd, cwd=str(unborn), check=True, capture_output=True, text=True)
            am_file = unborn / "app.py"
            am_file.write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(unborn), check=True, capture_output=True, text=True)
            d_staged = handoff_workspace.hash_git_diff(unborn, unborn_head=True)
            self.assertIsNotNone(d_staged)

            # Modify in worktree without re-staging (AM state)
            am_file.write_text("v2_worktree_edit\n", encoding="utf-8")
            d_am = handoff_workspace.hash_git_diff(unborn, unborn_head=True)
            self.assertNotEqual(d_staged, d_am)

            # Verify --no-ext-diff and --no-textconv flags are passed
            seen_cmds: list[list[str]] = []
            real_popen = subprocess.Popen

            def _capture_popen(cmd: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
                seen_cmds.append(list(cmd))
                return real_popen(cmd, **kwargs)  # type: ignore[arg-type]

            with mock.patch.object(handoff_workspace.subprocess, "Popen", side_effect=_capture_popen):
                handoff_workspace.hash_git_diff(repo, unborn_head=False)
                handoff_workspace.hash_git_diff(unborn, unborn_head=True)
            self.assertTrue(seen_cmds)
            for cmd in seen_cmds:
                self.assertIn("--no-ext-diff", cmd)
                self.assertIn("--no-textconv", cmd)

            # 4. _compare_tracked_repos detects unborn HEAD (None) -> committed HEAD jump
            proj_root = root / "proj_unborn_tracked"
            proj_root.mkdir()
            ws_before = handoff_workspace.detect_workspace_info(
                proj_root, [proj_root], portable_projectless=True, track_repos=[unborn]
            )
            self.assertIsNone(ws_before["tracked_repos"][0]["head"])
            subprocess.run(["git", "add", "."], cwd=str(unborn), check=True, capture_output=True, text=True)
            subprocess.run(["git", "commit", "-m", "initial"], cwd=str(unborn), check=True, capture_output=True, text=True)
            ws_after = handoff_workspace.detect_workspace_info(
                proj_root, [proj_root], portable_projectless=True, track_repos=[unborn]
            )
            self.assertIsNotNone(ws_after["tracked_repos"][0]["head"])
            tracked_mismatches = handoff_workspace.compare_workspace(ws_before, ws_after, portable=True)
            self.assertTrue(
                any("expected unborn HEAD (None)" in m for m in tracked_mismatches),
                tracked_mismatches,
            )

            # 5. Fail-closed when diff_sha256 or porcelain_sha256 is None on git repos (primary & tracked)
            ws_git = handoff_workspace.detect_workspace_info(repo, [repo])
            ws_git_nodiff = dict(ws_git, diff_sha256=None)
            mm_nodiff = handoff_workspace.compare_workspace(ws_git_nodiff, ws_git, portable=False)
            self.assertTrue(any("diff_sha256" in m for m in mm_nodiff), mm_nodiff)

            ws_git_noporc = dict(ws_git, porcelain_sha256=None)
            mm_noporc = handoff_workspace.compare_workspace(ws_git_noporc, ws_git, portable=False)
            self.assertTrue(any("porcelain_sha256" in m for m in mm_noporc), mm_noporc)

            ws_tracked_nodiff = {
                **ws_after,
                "tracked_repos": [{**ws_after["tracked_repos"][0], "diff_sha256": None}],
            }
            mm_tr_nodiff = handoff_workspace.compare_workspace(ws_tracked_nodiff, ws_after, portable=True)
            self.assertTrue(any("diff_sha256" in m for m in mm_tr_nodiff), mm_tr_nodiff)


class TestHandoffState(unittest.TestCase):
    def test_schema_v2_six_states_non_clobber_and_4_gate_closure(self) -> None:
        self.assertEqual(handoff_state.STATE_SCHEMA_VERSION, 2)
        self.assertEqual(
            handoff_core.LIFECYCLE_STATES,
            ("PREPARED", "DISPATCHED", "VISIBLE", "VERIFIED", "BLOCKED", "ARCHIVED"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "handoffs" / "h-state-1.json"
            backup = root / "backups" / "h-state-1.md"
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.write_text("backup", encoding="utf-8")

            s0 = handoff_state.init_prepared_state(
                state_path,
                handoff_id="h-state-1",
                chain_id="c-1",
                source_id="src-1",
                project_id="proj-1",
                backup_packet_path=str(backup),
                archival_authorized=False,
                workspace={"cwd": "/tmp"},
            )
            self.assertEqual(s0["schema_version"], 2)
            self.assertEqual(s0["lifecycle_state"], "PREPARED")

            # Refuses overwrite on existing transaction
            with self.assertRaises(ValueError):
                handoff_state.init_prepared_state(
                    state_path,
                    handoff_id="h-state-1",
                    chain_id="c-1",
                    source_id="src-1",
                    project_id="proj-1",
                    backup_packet_path=str(backup),
                    archival_authorized=False,
                    workspace={"cwd": "/tmp"},
                )

            s1 = handoff_state.record_dispatched(
                state_path,
                destination_id="dest-1",
                title="Handoff: Test",
                model="gemini-4-neon",
                archival_authorized=False,
                workspace={"cwd": "/tmp"},
                backup_packet_path=str(backup),
                source_id="src-1",
                project_id="proj-1",
                chain_id="c-1",
                handoff_id="h-state-1",
            )
            self.assertEqual(s1["lifecycle_state"], "DISPATCHED")

            s2 = handoff_state.record_visibility(
                state_path,
                visibility_verified=True,
                transcript_path="/tmp/tx.jsonl",
                blockers=[],
            )
            self.assertEqual(s2["lifecycle_state"], "VISIBLE")

            s3 = handoff_state.record_handshake(
                state_path,
                status="verified",
                permissions_verified=True,
                source="confirm",
            )
            self.assertEqual(s3["lifecycle_state"], "VERIFIED")
            self.assertTrue(s3["handshake"]["permissions_verified"])

            # Recording with source='persisted_state' must NOT clobber existing confirm handshake
            s3_again = handoff_state.record_handshake(
                state_path,
                status="verified",
                permissions_verified=False,
                source="persisted_state",
            )
            self.assertTrue(s3_again["handshake"]["permissions_verified"])
            self.assertEqual(s3_again["handshake"]["source"], "confirm")

            # 4-gate evaluation: verified but unauthorized -> handshake_ok=True, pre_blockers=[], auth_blockers non-empty
            hs_ok, pre_b, auth_b = handoff_state.evaluate_closure_gates(s3, authorized_flag=False)
            self.assertTrue(hs_ok)
            self.assertEqual(pre_b, [])
            self.assertTrue(auth_b)

            # Authorized -> all 4 gates pass
            hs_ok2, pre_b2, auth_b2 = handoff_state.evaluate_closure_gates(s3, authorized_flag=True)
            self.assertTrue(hs_ok2)
            self.assertEqual(pre_b2, [])
            self.assertEqual(auth_b2, [])

            # record_archive_blocked keeps VERIFIED when handshake_ok=True
            s_blk = handoff_state.record_archive_blocked(
                state_path, handshake_ok=True, blockers=["unauthorized"]
            )
            self.assertEqual(s_blk["lifecycle_state"], "VERIFIED")

            s_arch = handoff_state.record_archived(state_path)
            self.assertEqual(s_arch["lifecycle_state"], "ARCHIVED")
            self.assertTrue(s_arch["closure"]["archived_confirmed"])

    def test_state_concurrency_preservation_redispatch_reset_and_corrupt_backup_gate3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backup = root / "backups" / "h-conc.md"
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.write_text("ok", encoding="utf-8")

            # 1. record_visibility(visibility_verified=True) preserves VERIFIED, BLOCKED, ARCHIVED
            for label, setup_fn, expected_lifecycle in (
                (
                    "verified",
                    lambda sp: handoff_state.record_handshake(
                        sp, status="verified", permissions_verified=True, source="confirm"
                    ),
                    "VERIFIED",
                ),
                (
                    "blocked",
                    lambda sp: handoff_state.record_handshake(
                        sp, status="regression", permissions_verified=False, source="confirm", mismatches=["m"]
                    ),
                    "BLOCKED",
                ),
                (
                    "archived",
                    lambda sp: (
                        handoff_state.record_handshake(
                            sp, status="verified", permissions_verified=True, source="confirm"
                        ),
                        handoff_state.record_archived(sp),
                    ),
                    "ARCHIVED",
                ),
            ):
                with self.subTest(preserve=label):
                    sp = root / "handoffs" / f"h-vis-{label}.json"
                    handoff_state.init_prepared_state(
                        sp,
                        handoff_id=f"h-vis-{label}",
                        chain_id="c-1",
                        source_id="src-1",
                        project_id="proj-1",
                        backup_packet_path=str(backup),
                        archival_authorized=True,
                        workspace={"cwd": str(root)},
                    )
                    handoff_state.record_dispatched(
                        sp,
                        destination_id="dest-1",
                        title="Handoff: Fast",
                        model=None,
                        archival_authorized=True,
                        workspace={"cwd": str(root)},
                        backup_packet_path=str(backup),
                        source_id="src-1",
                        project_id="proj-1",
                        chain_id="c-1",
                        handoff_id=f"h-vis-{label}",
                    )
                    setup_fn(sp)
                    after = handoff_state.record_visibility(
                        sp,
                        visibility_verified=True,
                        transcript_path="/tmp/dest-fast.jsonl",
                        blockers=[],
                    )
                    self.assertEqual(after["lifecycle_state"], expected_lifecycle)
                    self.assertTrue(after["destination"]["visibility_verified"])
                    self.assertEqual(after["destination"]["transcript_path"], "/tmp/dest-fast.jsonl")
                    self.assertEqual(after["destination"]["visibility_blockers"], [])

            # 2. record_archive_blocked never corrupts ARCHIVED state, and ARCHIVED rejects invalid transitions
            sp_arch = root / "handoffs" / "h-arch-protect.json"
            handoff_state.init_prepared_state(
                sp_arch,
                handoff_id="h-arch-protect",
                chain_id="c-1",
                source_id="src-1",
                project_id="proj-1",
                backup_packet_path=str(backup),
                archival_authorized=True,
                workspace={"cwd": str(root)},
            )
            archived_before = handoff_state.record_archived(sp_arch)
            archived_after = handoff_state.record_archive_blocked(
                sp_arch,
                handshake_ok=True,
                blockers=["RPC offline"],
                error="connection refused",
            )
            self.assertEqual(archived_after["lifecycle_state"], "ARCHIVED")
            self.assertTrue(archived_after["closure"]["archived_confirmed"])
            self.assertEqual(
                archived_after["closure"]["archived_at"],
                archived_before["closure"]["archived_at"],
            )

            with self.assertRaises(ValueError):
                handoff_state.record_dispatched(
                    sp_arch,
                    destination_id="dest-new",
                    title="Handoff: Retry",
                    model="gemini-4-neon",
                    archival_authorized=False,
                    workspace={"cwd": str(root)},
                    backup_packet_path=str(backup),
                    source_id="src-1",
                    project_id="proj-1",
                    chain_id="c-1",
                    handoff_id="h-arch-protect",
                )
            with self.assertRaises(ValueError):
                handoff_state.record_blocked(
                    sp_arch,
                    block_reason="workspace",
                    blockers=["mismatch"],
                )
            with self.assertRaises(ValueError):
                handoff_state.record_handshake(
                    sp_arch,
                    status="regression",
                    permissions_verified=False,
                    source="confirm",
                )
            with self.assertRaises(ValueError):
                handoff_state.record_visibility(
                    sp_arch,
                    visibility_verified=False,
                    transcript_path=None,
                    blockers=["missing"],
                )

            # 3. record_dispatched from BLOCKED resets stale handshake and blockers
            sp_retry = root / "handoffs" / "h-blocked-retry.json"
            handoff_state.init_prepared_state(
                sp_retry,
                handoff_id="h-blocked-retry",
                chain_id="c-1",
                source_id="src-1",
                project_id="proj-1",
                backup_packet_path=str(backup),
                archival_authorized=True,
                workspace={"cwd": str(root)},
            )
            handoff_state.record_handshake(
                sp_retry,
                status="regression",
                permissions_verified=False,
                source="confirm",
                mismatches=["branch_mismatch"],
            )
            redispatched = handoff_state.record_dispatched(
                sp_retry,
                destination_id="dest-new",
                title="Handoff: Retry",
                model="gemini-4-neon",
                archival_authorized=False,
                workspace={"cwd": str(root)},
                backup_packet_path=str(backup),
                source_id="src-1",
                project_id="proj-1",
                chain_id="c-1",
                handoff_id="h-blocked-retry",
            )
            self.assertEqual(redispatched["lifecycle_state"], "DISPATCHED")
            self.assertIsNone(redispatched["block_reason"])
            self.assertIsNone(redispatched["handshake"]["status"])
            self.assertFalse(redispatched["handshake"]["permissions_verified"])
            self.assertFalse(redispatched["closure"]["archived_confirmed"])
            self.assertIsNone(redispatched["closure"]["archived_at"])

            # 4. Gate 3 handles non-UTF-8 corrupt backup cleanly without crashing
            bad_backup = root / "backups" / "corrupt.md"
            bad_backup.write_bytes(b"\xff\xfe\x80\x81")
            state_corrupt = {
                "lifecycle_state": "VERIFIED",
                "source_id": "src-1",
                "backup_packet_path": str(bad_backup),
                "archival_authorized": True,
                "destination": {"id": "dest-1", "visibility_verified": True},
                "handshake": {"status": "verified", "permissions_verified": True},
            }
            hs_ok, pre_b, auth_b = handoff_state.evaluate_closure_gates(
                state_corrupt, authorized_flag=True
            )
            self.assertTrue(hs_ok)
            self.assertTrue(any("backup packet" in b for b in pre_b), pre_b)
            self.assertEqual(auth_b, [])

    def test_state_transition_matrix_and_no_duplicate_destination_or_visibility_deadlock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backup = root / "backups" / "m.md"
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.write_text("ok", encoding="utf-8")

            def _make_state(label: str) -> Path:
                sp = root / "handoffs" / f"m-{label}.json"
                handoff_state.init_prepared_state(
                    sp,
                    handoff_id=f"m-{label}",
                    chain_id="c-mat",
                    source_id="src-1",
                    project_id="proj-1",
                    backup_packet_path=str(backup),
                    archival_authorized=True,
                    workspace={"cwd": str(root)},
                )
                return sp

            def _dispatch(sp: Path, dest_id: str = "dest-1") -> dict[str, object]:
                return handoff_state.record_dispatched(
                    sp,
                    destination_id=dest_id,
                    title="Handoff: Matrix",
                    model=None,
                    archival_authorized=True,
                    workspace={"cwd": str(root)},
                    backup_packet_path=str(backup),
                    source_id="src-1",
                    project_id="proj-1",
                    chain_id="c-mat",
                    handoff_id=sp.stem,
                )

            # 1. record_dispatched allowed ONLY on PREPARED or BLOCKED with destination.id=None
            sp_prep = _make_state("prep")
            self.assertEqual(_dispatch(sp_prep)["lifecycle_state"], "DISPATCHED")

            sp_blk_nodest = _make_state("blk-nodest")
            handoff_state.record_blocked(sp_blk_nodest, block_reason="permissions", blockers=["403"])
            self.assertEqual(_dispatch(sp_blk_nodest)["lifecycle_state"], "DISPATCHED")

            # Once destination.id is allocated, record_dispatched MUST raise in EVERY state (including BLOCKED)
            for label, setup_fn in (
                ("dispatched", lambda sp: _dispatch(sp)),
                (
                    "visible",
                    lambda sp: (
                        _dispatch(sp),
                        handoff_state.record_visibility(
                            sp, visibility_verified=True, transcript_path="/tmp/t.jsonl", blockers=[]
                        ),
                    ),
                ),
                (
                    "verified",
                    lambda sp: (
                        _dispatch(sp),
                        handoff_state.record_handshake(
                            sp, status="verified", permissions_verified=True, source="confirm"
                        ),
                    ),
                ),
                (
                    "blocked-vis-with-dest",
                    lambda sp: (
                        _dispatch(sp),
                        handoff_state.record_visibility(
                            sp, visibility_verified=False, transcript_path=None, blockers=["missing"]
                        ),
                    ),
                ),
                (
                    "blocked-reg-with-dest",
                    lambda sp: (
                        _dispatch(sp),
                        handoff_state.record_handshake(
                            sp, status="regression", permissions_verified=False, source="confirm", mismatches=["m"]
                        ),
                    ),
                ),
                (
                    "archived",
                    lambda sp: (
                        _dispatch(sp),
                        handoff_state.record_archived(sp),
                    ),
                ),
            ):
                with self.subTest(dispatch_rejected_in=label):
                    sp = _make_state(label)
                    setup_fn(sp)
                    with self.assertRaises(ValueError):
                        _dispatch(sp, dest_id="dest-duplicate")

            # 2. record_visibility(True) recovers BLOCKED(visibility) -> VISIBLE cleanly
            sp_vis_rec = _make_state("vis-rec")
            _dispatch(sp_vis_rec)
            blk_vis = handoff_state.record_visibility(
                sp_vis_rec, visibility_verified=False, transcript_path=None, blockers=["timeout"]
            )
            self.assertEqual(blk_vis["lifecycle_state"], "BLOCKED")
            self.assertEqual(blk_vis["block_reason"], "visibility")

            recovered = handoff_state.record_visibility(
                sp_vis_rec, visibility_verified=True, transcript_path="/tmp/dest.jsonl", blockers=[]
            )
            self.assertEqual(recovered["lifecycle_state"], "VISIBLE")
            self.assertTrue(recovered["destination"]["visibility_verified"])
            self.assertIsNone(recovered["block_reason"])
            self.assertEqual(recovered["destination"]["visibility_blockers"], [])


class TestHandoffCli(unittest.TestCase):
    def test_exact_10_subcommands_removed_commands_rejected_and_infra_flags_before_and_after(self) -> None:
        parser = handoff_cli._build_parser()
        subparsers_actions = [
            action
            for action in parser._actions
            if isinstance(action, type(parser._subparsers._group_actions[0]))
        ]
        self.assertEqual(len(subparsers_actions), 1)
        subcommands = set(subparsers_actions[0].choices.keys())
        self.assertEqual(
            subcommands,
            {
                "assess",
                "prepare",
                "validate",
                "dispatch",
                "confirm",
                "await-handshake",
                "close-source",
                "snapshot",
                "usage",
                "status",
            },
        )
        self.assertFalse(hasattr(handoff_cli, "_discover_chain_id"))

        for bad_argv in (
            ["verify-destination", "--handoff-id", "h1"],
            ["report-handshake", "--handoff-id", "h1", "--status", "verified"],
            ["template"],
            ["archive-plan"],
            ["archive-result"],
            ["prepare", "--goal-status", "active"],
            ["assess", "--minutes-since-handoff", "10"],
            ["dispatch", "--standing-preference"],
        ):
            with self.assertRaises(SystemExit, msg=f"Expected exit 2 for {bad_argv}") as ctx:
                _run_cli(bad_argv)
            self.assertEqual(ctx.exception.code, 2)

        # Infra flags accepted BOTH before and after subcommand
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "pd"
            c_before, o_before, _ = _run_cli(["--data-dir", str(data_dir), "status", "--handoff-id", "missing-1"])
            c_after, o_after, _ = _run_cli(["status", "--handoff-id", "missing-1", "--data-dir", str(data_dir)])
            self.assertEqual((c_before, c_after), (1, 1))
            self.assertEqual(json.loads(o_before)["state_path"], json.loads(o_after)["state_path"])

    def test_assess_hook_aligned_thresholds_burst_and_unsafe(self) -> None:
        def _assess(argv: list[str]) -> dict:
            code, out, err = _run_cli(["assess", *argv])
            self.assertEqual(code, 0, f"stderr={err} stdout={out}")
            return json.loads(out)

        self.assertEqual(_assess(["--used-tokens", "69000", "--context-window", "100000"])["decision"], "continue")
        self.assertEqual(_assess(["--used-tokens", "70000", "--context-window", "100000"])["decision"], "checkpoint")
        self.assertEqual(_assess(["--degradation-signals", "1"])["decision"], "checkpoint")
        self.assertEqual(
            _assess(["--used-tokens", "80000", "--context-window", "100000"])["decision"],
            "handoff-needs-authorization",
        )
        self.assertEqual(
            _assess(["--used-tokens", "80000", "--context-window", "100000", "--standing-authorization"])["decision"],
            "handoff-ready",
        )
        self.assertEqual(_assess(["--compactions", "1"])["decision"], "handoff-needs-authorization")
        self.assertEqual(_assess(["--degradation-signals", "2"])["decision"], "handoff-needs-authorization")
        self.assertEqual(_assess(["--requested"])["decision"], "handoff-ready")
        self.assertEqual(
            _assess(["--requested", "--unsafe", "active build"])["decision"],
            "handoff-deferred",
        )

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            handoff_core.atomic_write_json(
                handoff_core.session_state_path(data_dir, "conv-burst"),
                {
                    "schema_version": 1,
                    "last_context_tokens": 75_000,
                    "context_window": 100_000,
                    "recent_max_delta": 10_000,
                    "compactions": 0,
                    "window_source": "config_file",
                },
            )
            res = _assess(["--from-state", "--conversation-id", "conv-burst", "--data-dir", str(data_dir)])
            self.assertTrue(res["state_loaded"])
            self.assertEqual(res["decision"], "handoff-needs-authorization")

    def test_prepare_from_file_backup_guard_and_projectless_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo_head = _init_git_repo(repo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            # 1. Backup inside git repo rejected
            c_in, _, e_in = _run_cli(
                [
                    "prepare",
                    "--cwd",
                    str(repo),
                    "--workspace-root",
                    str(repo),
                    "--output",
                    str(repo / "inside.md"),
                    "--data-dir",
                    str(data_dir),
                    "--app-data-dir",
                    str(app_dir),
                ]
            )
            self.assertEqual(c_in, 1)
            self.assertIn("outside git repository", e_in)

            # 2. --from-file with valid packet matching live workspace
            draft = root / "draft.md"
            draft.write_text(
                _make_valid_packet(path=str(repo)).replace(
                    "- Branch & HEAD: main @ 1e94575",
                    f"- Branch & HEAD: main @ {repo_head}",
                ),
                encoding="utf-8",
            )
            c_ff, o_ff, e_ff = _run_cli(
                [
                    "prepare",
                    "--cwd",
                    str(repo),
                    "--workspace-root",
                    str(repo),
                    "--from-file",
                    str(draft),
                    "--data-dir",
                    str(data_dir),
                    "--app-data-dir",
                    str(app_dir),
                ]
            )
            self.assertEqual(c_ff, 0, e_ff)
            ff_res = json.loads(o_ff)
            self.assertTrue(ff_res["from_file"])
            self.assertEqual(ff_res["handoff_id"], "hoff-test-001")
            self.assertEqual(ff_res["lifecycle_state"], "PREPARED")
            self.assertTrue(Path(ff_res["backup_packet_path"]).is_file())

            # 3. --from-file with invalid packet fails closed
            bad_draft = root / "bad_draft.md"
            bad_draft.write_text("# Incomplete\n[FILL: missing]\n", encoding="utf-8")
            c_bad, o_bad, _ = _run_cli(
                ["prepare", "--cwd", str(repo), "--from-file", str(bad_draft), "--data-dir", str(data_dir)]
            )
            self.assertEqual(c_bad, 1)
            self.assertFalse(json.loads(o_bad)["valid"])

            # 4. Projectless without --portable-projectless emits hint
            nongit = root / "nongit"
            nongit.mkdir()
            c_ng, o_ng, e_ng = _run_cli(
                [
                    "prepare",
                    "--cwd",
                    str(nongit),
                    "--handoff-id",
                    "hoff-ng-1",
                    "--data-dir",
                    str(data_dir),
                    "--app-data-dir",
                    str(app_dir),
                ]
            )
            self.assertEqual(c_ng, 0, e_ng)
            ng_res = json.loads(o_ng)
            self.assertEqual(ng_res["workspace"]["workspace_kind"], "projectless directory")
            self.assertFalse(ng_res["workspace"]["compatible"])
            self.assertIn("--portable-projectless", ng_res.get("hint", ""))

    def test_confirm_fail_closed_match_mismatch_status_override_and_portable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            other_repo = root / "other_repo"
            _init_git_repo(repo)
            _init_git_repo(other_repo)
            data_dir = root / "plugin_data"

            # 1. Missing state fails closed
            c_miss, _, e_miss = _run_cli(
                ["confirm", "--handoff-id", "hoff-missing", "--cwd", str(repo), "--data-dir", str(data_dir)]
            )
            self.assertEqual(c_miss, 1)
            self.assertIn("No persisted transaction state", e_miss)

            # 2. Empty workspace expectations fails closed with HANDOFF REGRESSION
            empty_ws_path = handoff_core.handoff_state_path(data_dir, "hoff-empty-ws")
            handoff_state.init_prepared_state(
                empty_ws_path,
                handoff_id="hoff-empty-ws",
                chain_id="c-1",
                source_id="s-1",
                project_id="p-1",
                backup_packet_path="/tmp/b.md",
                archival_authorized=False,
                workspace={},
            )
            handoff_state.record_dispatched(
                empty_ws_path,
                destination_id="dest-empty-ws",
                title="Handoff: empty ws",
                model=None,
                archival_authorized=False,
                workspace={},
                backup_packet_path="/tmp/b.md",
                source_id="s-1",
                project_id="p-1",
                chain_id="c-1",
                handoff_id="hoff-empty-ws",
            )
            c_emp, o_emp, _ = _run_cli(
                ["confirm", "--handoff-id", "hoff-empty-ws", "--cwd", str(repo), "--permissions-verified", "--data-dir", str(data_dir)],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-empty-ws"},
            )
            self.assertEqual(c_emp, 1)
            emp_res = json.loads(o_emp)
            self.assertEqual(emp_res["status"], "regression")
            self.assertEqual(emp_res["marker"], "HANDOFF REGRESSION")
            self.assertEqual(emp_res["lifecycle_state"], "BLOCKED")

            # 3. Prepare valid checkout, mark dispatched, test exact match, subdir match, mismatch, and status override
            c_prep, o_prep, e_prep = _run_cli(
                [
                    "prepare",
                    "--cwd",
                    str(repo),
                    "--workspace-root",
                    str(repo),
                    "--handoff-id",
                    "hoff-cf-1",
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(c_prep, 0, e_prep)
            prep_cf1 = json.loads(o_prep)
            handoff_state.record_dispatched(
                handoff_core.handoff_state_path(data_dir, "hoff-cf-1"),
                destination_id="dest-cf-1",
                title="Handoff: cf1",
                model=None,
                archival_authorized=False,
                workspace=prep_cf1["workspace"],
                backup_packet_path=prep_cf1["backup_packet_path"],
                source_id=None,
                project_id=None,
                chain_id=prep_cf1["chain_id"],
                handoff_id="hoff-cf-1",
            )

            # Exact match with --permissions-verified
            c_ok, o_ok, e_ok = _run_cli(
                [
                    "confirm",
                    "--handoff-id",
                    "hoff-cf-1",
                    "--cwd",
                    str(repo),
                    "--permissions-verified",
                    "--data-dir",
                    str(data_dir),
                ],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-cf-1"},
            )
            self.assertEqual(c_ok, 0, e_ok)
            ok_res = json.loads(o_ok)
            self.assertEqual(ok_res["status"], "verified")
            self.assertEqual(ok_res["marker"], "HANDOFF VERIFIED")
            self.assertEqual(ok_res["lifecycle_state"], "VERIFIED")
            self.assertTrue(ok_res["permissions_verified"])
            self.assertTrue(ok_res["matched"])

            # Subdirectory inside declared workspace root also matches
            c_sub, o_sub, e_sub = _run_cli(
                [
                    "confirm",
                    "--handoff-id",
                    "hoff-cf-1",
                    "--cwd",
                    str(repo / "sub"),
                    "--permissions-verified",
                    "--data-dir",
                    str(data_dir),
                ],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-cf-1"},
            )
            self.assertEqual(c_sub, 0, e_sub)
            self.assertTrue(json.loads(o_sub)["matched"])

            # --status needs-compatible-permissions override records BLOCKED & exits 1
            c_perm, o_perm, _ = _run_cli(
                [
                    "confirm",
                    "--handoff-id",
                    "hoff-cf-1",
                    "--cwd",
                    str(repo),
                    "--status",
                    "needs-compatible-permissions",
                    "--reason",
                    "missing write access",
                    "--data-dir",
                    str(data_dir),
                ],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-cf-1"},
            )
            self.assertEqual(c_perm, 1)
            perm_res = json.loads(o_perm)
            self.assertEqual(perm_res["status"], "needs-compatible-permissions")
            self.assertEqual(perm_res["marker"], "HANDOFF NEEDS COMPATIBLE PERMISSIONS")
            self.assertEqual(perm_res["lifecycle_state"], "BLOCKED")
            self.assertFalse(perm_res["permissions_verified"])

            # Mismatched repo triggers regression even without --status
            c_bad, o_bad, _ = _run_cli(
                [
                    "confirm",
                    "--handoff-id",
                    "hoff-cf-1",
                    "--cwd",
                    str(other_repo),
                    "--permissions-verified",
                    "--data-dir",
                    str(data_dir),
                ],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-cf-1"},
            )
            self.assertEqual(c_bad, 1)
            bad_res = json.loads(o_bad)
            self.assertEqual(bad_res["status"], "regression")
            self.assertEqual(bad_res["marker"], "HANDOFF REGRESSION")
            self.assertFalse(bad_res["matched"])
            self.assertTrue(bad_res["mismatches"])

            # 4. Portable projectless succeeds on non-git dir and rejects git dir
            src_p = root / "src_p"
            dst_p = root / "dst_p"
            src_p.mkdir()
            dst_p.mkdir()
            c_pp, o_pp, e_pp = _run_cli(
                [
                    "prepare",
                    "--cwd",
                    str(src_p),
                    "--portable-projectless",
                    "--handoff-id",
                    "hoff-cf-port",
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(c_pp, 0, e_pp)
            prep_port = json.loads(o_pp)
            handoff_state.record_dispatched(
                handoff_core.handoff_state_path(data_dir, "hoff-cf-port"),
                destination_id="dest-cf-port",
                title="Handoff: port",
                model=None,
                archival_authorized=False,
                workspace=prep_port["workspace"],
                backup_packet_path=prep_port["backup_packet_path"],
                source_id=None,
                project_id=None,
                chain_id=prep_port["chain_id"],
                handoff_id="hoff-cf-port",
            )
            c_pok, o_pok, _ = _run_cli(
                ["confirm", "--handoff-id", "hoff-cf-port", "--cwd", str(dst_p), "--permissions-verified", "--data-dir", str(data_dir)],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-cf-port"},
            )
            self.assertEqual(c_pok, 0)
            self.assertTrue(json.loads(o_pok)["matched"])

            c_pbad, o_pbad, _ = _run_cli(
                ["confirm", "--handoff-id", "hoff-cf-port", "--cwd", str(repo), "--permissions-verified", "--data-dir", str(data_dir)],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-cf-port"},
            )
            self.assertEqual(c_pbad, 1)
            self.assertEqual(json.loads(o_pbad)["marker"], "HANDOFF REGRESSION")

            # 5. --portable-projectless CANNOT downgrade a git-backed handoff or bypass empty expected_ws
            c_bypass_git, o_bypass_git, _ = _run_cli(
                [
                    "confirm",
                    "--handoff-id",
                    "hoff-cf-1",
                    "--cwd",
                    str(dst_p),
                    "--portable-projectless",
                    "--permissions-verified",
                    "--data-dir",
                    str(data_dir),
                ],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-cf-1"},
            )
            self.assertEqual(c_bypass_git, 1)
            bypass_git_res = json.loads(o_bypass_git)
            self.assertEqual(bypass_git_res["status"], "regression")
            self.assertEqual(bypass_git_res["marker"], "HANDOFF REGRESSION")
            self.assertEqual(bypass_git_res["lifecycle_state"], "BLOCKED")
            self.assertTrue(
                any("portable_workspace_mismatch" in m for m in bypass_git_res["mismatches"]),
                bypass_git_res["mismatches"],
            )

            c_bypass_empty, o_bypass_empty, _ = _run_cli(
                [
                    "confirm",
                    "--handoff-id",
                    "hoff-empty-ws",
                    "--cwd",
                    str(dst_p),
                    "--portable-projectless",
                    "--permissions-verified",
                    "--data-dir",
                    str(data_dir),
                ],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-empty-ws"},
            )
            self.assertEqual(c_bypass_empty, 1)
            bypass_empty_res = json.loads(o_bypass_empty)
            self.assertEqual(bypass_empty_res["status"], "regression")
            self.assertEqual(bypass_empty_res["marker"], "HANDOFF REGRESSION")
            self.assertTrue(
                any("portable_workspace_mismatch" in m for m in bypass_empty_res["mismatches"]),
                bypass_empty_res["mismatches"],
            )

    def test_close_source_4_gates_distinct_pre_handshake_vs_verified_blocked_and_archived(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            backup = data_dir / "backups" / "hoff-cs.md"
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.write_text(_make_valid_packet(), encoding="utf-8")

            def _seed(
                hid: str,
                *,
                lifecycle: str = "VERIFIED",
                hs_status: str | None = "verified",
                perms_ok: bool = True,
                dest_id: str | None = "dest-cs-1",
                vis_ok: bool = True,
                source_id: str | None = "src-cs-1",
                backup_path: str | None = str(backup),
                archival_authorized: bool = False,
            ) -> None:
                handoff_core.atomic_write_json(
                    handoff_core.handoff_state_path(data_dir, hid),
                    {
                        "schema_version": 2,
                        "handoff_id": hid,
                        "chain_id": "chain-cs",
                        "created_at": "2026-12-07T10:00:00Z",
                        "updated_at": "2026-12-07T10:00:00Z",
                        "lifecycle_state": lifecycle,
                        "block_reason": None,
                        "source_id": source_id,
                        "project_id": "proj-cs",
                        "backup_packet_path": backup_path,
                        "archival_authorized": archival_authorized,
                        "usage_snapshot": None,
                        "workspace": {"cwd": "/tmp"},
                        "destination": {
                            "id": dest_id,
                            "title": "Handoff: CS",
                            "model": None,
                            "transcript_path": None,
                            "visibility_verified": vis_ok,
                            "visibility_blockers": [],
                            "dispatched_at": "2026-12-07T10:00:00Z",
                        },
                        "handshake": {
                            "status": hs_status,
                            "permissions_verified": perms_ok,
                            "source": "confirm" if hs_status else None,
                            "checked_at": "2026-12-07T10:00:01Z" if hs_status else None,
                            "reported_at": "2026-12-07T10:00:01Z" if hs_status else None,
                            "mismatches": [],
                            "reason": None,
                        },
                        "closure": {
                            "archived_confirmed": False,
                            "archived_at": None,
                            "blockers": [],
                            "error": None,
                        },
                    },
                )

            calls: list[str] = []

            class _FakeClient:
                archived_on_server = False
                confirm_archived = True

                def __init__(self, *args: object, **kwargs: object) -> None:
                    pass

                def get_conversation(self, cid: str) -> dict[str, object]:
                    calls.append(f"GetConversation:{cid}")
                    return {"id": cid, "annotations": {"archived": self.archived_on_server}}

                def archive_conversation(self, cid: str) -> dict[str, object]:
                    calls.append(f"UpdateConversation:{cid}")
                    if self.confirm_archived:
                        type(self).archived_on_server = True
                    return {"id": cid, "annotations": {"archived": self.archived_on_server}}

            # Gate 1 failures: pre-handshake, regression, unverified perms -> source-archival-blocked, status_marker=None
            for hid, kw in (
                ("g1-pre", {"lifecycle": "VISIBLE", "hs_status": None, "perms_ok": False}),
                ("g1-reg", {"lifecycle": "BLOCKED", "hs_status": "regression", "perms_ok": False}),
                ("g1-noperms", {"lifecycle": "VERIFIED", "hs_status": "verified", "perms_ok": False}),
            ):
                _seed(hid, **kw)
                with mock.patch.object(handoff_cli, "ConversationClient", _FakeClient):
                    c, o, _ = _run_cli(
                        ["close-source", "--handoff-id", hid, "--authorized", "--ls-address", "127.0.0.1:1", "--data-dir", str(data_dir)]
                    )
                self.assertEqual(c, 1)
                res = json.loads(o)
                self.assertEqual(res["decision"], "source-archival-blocked")
                self.assertIsNone(res["status_marker"])
                self.assertIn("do not archive", res["manual_fallback_instructions"].lower())
            self.assertEqual(calls, [])

            # Gate 2 & 3 failures: missing dest/vis/source/backup -> blocked and NEVER instructs manual archive
            for hid, kw in (
                ("g2-nodest", {"dest_id": None}),
                ("g2-novis", {"vis_ok": False}),
                ("g2-nosrc", {"source_id": None}),
                ("g3-nobackup", {"backup_path": str(root / "missing.md")}),
            ):
                _seed(hid, **kw)
                with mock.patch.object(handoff_cli, "ConversationClient", _FakeClient):
                    c, o, _ = _run_cli(
                        ["close-source", "--handoff-id", hid, "--authorized", "--ls-address", "127.0.0.1:1", "--data-dir", str(data_dir)]
                    )
                self.assertEqual(c, 1)
                res_g = json.loads(o)
                self.assertFalse(res_g["archived_confirmed"])
                self.assertIn("do not archive", res_g["manual_fallback_instructions"].lower())
                self.assertNotIn("manually", res_g["manual_fallback_instructions"].lower())

            # Gate 4a: verified + unauthorized -> HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE, stays VERIFIED
            _seed("g4-unauth")
            with mock.patch.object(handoff_cli, "ConversationClient", _FakeClient):
                c, o, _ = _run_cli(
                    ["close-source", "--handoff-id", "g4-unauth", "--ls-address", "127.0.0.1:1", "--data-dir", str(data_dir)]
                )
            self.assertEqual(c, 1)
            res_unauth = json.loads(o)
            self.assertEqual(res_unauth["decision"], "handoff-verified-source-still-active")
            self.assertEqual(res_unauth["status_marker"], "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE")
            self.assertEqual(res_unauth["lifecycle_state"], "VERIFIED")

            # Gate 4a + failing RPC probe: auth_blockers must NOT be masked by api_probe_error
            class _FailingProbeClient:
                def __init__(self, *args: object, **kwargs: object) -> None:
                    pass

                def get_conversation(self, cid: str) -> dict[str, object]:
                    raise handoff_cli.ConversationServiceError("GetConversation HTTP 500 boom")

            _seed("g4-unauth-probe-err")
            with mock.patch.object(handoff_cli, "ConversationClient", _FailingProbeClient):
                c_up, o_up, _ = _run_cli(
                    ["close-source", "--handoff-id", "g4-unauth-probe-err", "--ls-address", "127.0.0.1:1", "--data-dir", str(data_dir)]
                )
            self.assertEqual(c_up, 1)
            res_up = json.loads(o_up)
            self.assertTrue(any("not authorized" in b for b in res_up["blockers"]), res_up["blockers"])
            self.assertIn("not authorized", res_up["manual_fallback_instructions"])
            self.assertNotIn("error", res_up)

            # Gate 4b: unsafe reason blocks archival and NEVER tells user to archive manually
            _seed("g4-unsafe")
            with mock.patch.object(handoff_cli, "ConversationClient", _FakeClient):
                c, o, _ = _run_cli(
                    ["close-source", "--handoff-id", "g4-unsafe", "--authorized", "--unsafe", "deploying", "--ls-address", "127.0.0.1:1", "--data-dir", str(data_dir)]
                )
            self.assertEqual(c, 1)
            res_unsafe = json.loads(o)
            self.assertEqual(res_unsafe["status_marker"], "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE")
            self.assertIn("do not archive", res_unsafe["manual_fallback_instructions"].lower())
            self.assertNotIn("manually", res_unsafe["manual_fallback_instructions"].lower())

            # Read-back failure preserves VERIFIED so retry succeeds cleanly
            _seed("g4-readback-fail")
            _FakeClient.archived_on_server = False
            _FakeClient.confirm_archived = False
            with mock.patch.object(handoff_cli, "ConversationClient", _FakeClient):
                c, o, _ = _run_cli(
                    ["close-source", "--handoff-id", "g4-readback-fail", "--authorized", "--ls-address", "127.0.0.1:1", "--data-dir", str(data_dir)]
                )
            self.assertEqual(c, 1)
            self.assertEqual(json.loads(o)["lifecycle_state"], "VERIFIED")
            self.assertEqual(json.loads(o)["status_marker"], "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE")

            # Confirmed archival -> SOURCE_ARCHIVED_CONFIRMED, ARCHIVED, session state cleaned
            sess_path = handoff_core.session_state_path(data_dir, "src-cs-1")
            handoff_core.atomic_write_json(sess_path, {"schema_version": 1})
            _FakeClient.archived_on_server = False
            _FakeClient.confirm_archived = True
            calls.clear()
            with mock.patch.object(handoff_cli, "ConversationClient", _FakeClient):
                c_ok, o_ok, e_ok = _run_cli(
                    ["close-source", "--handoff-id", "g4-readback-fail", "--authorized", "--ls-address", "127.0.0.1:1", "--data-dir", str(data_dir)]
                )
            self.assertEqual(c_ok, 0, e_ok)
            res_ok = json.loads(o_ok)
            self.assertTrue(res_ok["archived_confirmed"])
            self.assertEqual(res_ok["status_marker"], "SOURCE_ARCHIVED_CONFIRMED")
            self.assertEqual(res_ok["lifecycle_state"], "ARCHIVED")
            self.assertFalse(sess_path.exists())
            self.assertFalse(any("DeleteConversation" in call for call in calls))

            # Offline / unauthorized re-run on already-ARCHIVED state short-circuits idempotently without RPC
            handoff_core.atomic_write_json(sess_path, {"schema_version": 1})
            calls.clear()
            c_off, o_off, e_off = _run_cli(
                ["close-source", "--handoff-id", "g4-readback-fail", "--data-dir", str(data_dir)],
                env_overrides={"ANTIGRAVITY_LS_ADDRESS": None},
            )
            self.assertEqual(c_off, 0, e_off)
            res_off = json.loads(o_off)
            self.assertTrue(res_off["archived_confirmed"])
            self.assertTrue(res_off["already_archived"])
            self.assertEqual(res_off["decision"], "archive-confirmed")
            self.assertEqual(res_off["status_marker"], "SOURCE_ARCHIVED_CONFIRMED")
            self.assertEqual(res_off["lifecycle_state"], "ARCHIVED")
            self.assertTrue(res_off["session_state_cleaned"])
            self.assertFalse(sess_path.exists())
            self.assertEqual(calls, [])
            persisted_arch = handoff_core.read_json_safe(
                handoff_core.handoff_state_path(data_dir, "g4-readback-fail"), default={}
            )
            self.assertEqual(persisted_arch["lifecycle_state"], "ARCHIVED")
            self.assertTrue(persisted_arch["closure"]["archived_confirmed"])

    def test_cli_handles_invalid_source_id_and_binary_packet_files_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"
            bad_pkt = root / "binary.md"
            bad_pkt.write_bytes(b"\xff\xfe\x00\x81invalid-utf8")

            # 1. Invalid --source-id in prepare returns clean JSON error
            c_sid, _, e_sid = _run_cli(
                [
                    "prepare",
                    "--cwd",
                    str(root),
                    "--source-id",
                    "../evil",
                    "--data-dir",
                    str(data_dir),
                    "--app-data-dir",
                    str(app_dir),
                ]
            )
            self.assertEqual(c_sid, 1)
            self.assertEqual(json.loads(e_sid)["command"], "prepare")
            self.assertIn("Invalid", json.loads(e_sid)["error"])

            # 2. Binary / non-UTF-8 packet in prepare --from-file, validate, dispatch
            for cmd, argv in (
                (
                    "prepare",
                    [
                        "prepare",
                        "--cwd",
                        str(root),
                        "--from-file",
                        str(bad_pkt),
                        "--data-dir",
                        str(data_dir),
                        "--app-data-dir",
                        str(app_dir),
                    ],
                ),
                ("validate", ["validate", str(bad_pkt)]),
                (
                    "dispatch",
                    [
                        "dispatch",
                        str(bad_pkt),
                        "--data-dir",
                        str(data_dir),
                        "--app-data-dir",
                        str(app_dir),
                    ],
                ),
            ):
                with self.subTest(command=cmd):
                    code, _, err = _run_cli(argv)
                    self.assertEqual(code, 1)
                    err_obj = json.loads(err)
                    self.assertEqual(err_obj["command"], cmd)
                    self.assertIn("Failed to read", err_obj["error"])

    def test_snapshot_usage_validate_status_and_await_handshake_cli(self) -> None:
        cli_path = SCRIPTS_DIR / "handoff_cli.py"
        self.assertTrue(os.access(cli_path, os.X_OK))
        self.assertEqual(cli_path.read_text(encoding="utf-8").splitlines()[0], "#!/usr/bin/env python3")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            # validate
            pkt = root / "pkt.md"
            pkt.write_text(_make_valid_packet(goal="中文目标\n- 验证通过"), encoding="utf-8")
            c_val, o_val, e_val = _run_cli(["validate", str(pkt)])
            self.assertEqual(c_val, 0, e_val)
            self.assertTrue(json.loads(o_val)["valid"])

            # snapshot + --output readback
            t1 = app_dir / "brain" / "conv-snap-1" / ".system_generated" / "logs" / "transcript.jsonl"
            t1.parent.mkdir(parents=True, exist_ok=True)
            t1.write_text(
                json.dumps(
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "timestamp": "2026-12-07T10:00:00Z",
                        "input_tokens": 100,
                        "cache_read_tokens": 50,
                        "output_tokens": 20,
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "timestamp": "2026-12-07T10:05:00Z",
                        "input_tokens": 200,
                        "cache_read_tokens": 100,
                        "output_tokens": 30,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            snap_out = root / "snap.json"
            c_sn, o_sn, e_sn = _run_cli(
                ["snapshot", str(t1), "--until", "2026-12-07T10:01:00Z", "--output", str(snap_out)]
            )
            self.assertEqual(c_sn, 0, e_sn)
            sn_obj = json.loads(o_sn)
            self.assertEqual(sn_obj["command"], "snapshot")
            self.assertEqual(sn_obj["usage"]["total_tokens"], 170)
            self.assertIsNone(sn_obj["savings_percent"])
            self.assertEqual(json.loads(snap_out.read_text(encoding="utf-8")), sn_obj)

            # usage + --output readback & error handling
            usage_out = root / "usage.json"
            c_u, o_u, e_u = _run_cli(["usage", str(t1), "--output", str(usage_out)])
            self.assertEqual(c_u, 0, e_u)
            u_obj = json.loads(o_u)
            self.assertEqual(u_obj["usage"]["total_tokens"], 500)
            self.assertIsNone(u_obj["savings_percent"])
            self.assertEqual(json.loads(usage_out.read_text(encoding="utf-8")), u_obj)

            c_ubad, o_ubad, _ = _run_cli(["usage", str(t1), str(root / "missing.jsonl")])
            self.assertEqual(c_ubad, 1)
            self.assertFalse(json.loads(o_ubad)["valid"])

            # await-handshake persists verified deterministic confirm transcript output into dispatched state v2
            state_path = handoff_core.handoff_state_path(data_dir, "hoff-aw-1")
            handoff_state.init_prepared_state(
                state_path,
                handoff_id="hoff-aw-1",
                chain_id="c-aw",
                source_id="src-aw",
                project_id="proj-aw",
                backup_packet_path=str(pkt),
                archival_authorized=False,
                workspace={"cwd": str(root)},
            )
            handoff_state.record_dispatched(
                state_path,
                destination_id="dest-aw-1",
                title="Handoff: await test",
                model=None,
                archival_authorized=False,
                workspace={"cwd": str(root)},
                backup_packet_path=str(pkt),
                source_id="src-aw",
                project_id="proj-aw",
                chain_id="c-aw",
                handoff_id="hoff-aw-1",
            )
            dest_tx = app_dir / "brain" / "dest-aw-1" / ".system_generated" / "logs" / "transcript.jsonl"
            dest_tx.parent.mkdir(parents=True, exist_ok=True)
            dest_tx.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "step_index": 0,
                                "type": "PLANNER_RESPONSE",
                                "tool_calls": [
                                    {
                                        "name": "run_command",
                                        "args": {"CommandLine": "python3 handoff_cli.py confirm --handoff-id hoff-aw-1 --permissions-verified"},
                                    }
                                ],
                            }
                        ),
                        json.dumps(
                            {
                                "step_index": 1,
                                "type": "GENERIC",
                                "content": "Command exited with code 0\n\nCommand output:\n"
                                + json.dumps(
                                    {
                                        "command": "confirm",
                                        "handoff_id": "hoff-aw-1",
                                        "status": "verified",
                                        "permissions_verified": True,
                                    }
                                ),
                            }
                        ),
                        json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "content": "HANDOFF VERIFIED\n"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            c_aw, o_aw, e_aw = _run_cli(
                [
                    "await-handshake",
                    "--handoff-id",
                    "hoff-aw-1",
                    "--destination-id",
                    "dest-aw-1",
                    "--no-client",
                    "--timeout",
                    "1.0",
                    "--data-dir",
                    str(data_dir),
                    "--app-data-dir",
                    str(app_dir),
                ]
            )
            self.assertEqual(c_aw, 0, e_aw)
            aw_obj = json.loads(o_aw)
            self.assertEqual(aw_obj["status"], "verified")
            self.assertEqual(aw_obj["lifecycle_state"], "VERIFIED")

            # status returns persisted schema v2 state
            c_st, o_st, e_st = _run_cli(["status", "--handoff-id", "hoff-aw-1", "--data-dir", str(data_dir)])
            self.assertEqual(c_st, 0, e_st)
            st_obj = json.loads(o_st)
            self.assertTrue(st_obj["found"])
            self.assertEqual(st_obj["lifecycle_state"], "VERIFIED")
            self.assertTrue(st_obj["backup_exists"])
            self.assertEqual(st_obj["state"]["schema_version"], 2)

    def test_v04_cli_tracked_subrepo_confirm_live_window_and_dispatch_id_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"
            proj_root = root / "proj_root"
            proj_root.mkdir()
            subrepo = proj_root / "subrepo"
            _init_git_repo(subrepo)

            # 1. prepare --portable-projectless --track-repo -> confirm passes, then fails on subrepo drift
            c_p, o_p, e_p = _run_cli(
                [
                    "prepare",
                    "--handoff-id",
                    "hoff-subrepo-1",
                    "--cwd",
                    str(proj_root),
                    "--workspace-root",
                    str(proj_root),
                    "--portable-projectless",
                    "--track-repo",
                    str(subrepo),
                    "--data-dir",
                    str(data_dir),
                    "--app-data-dir",
                    str(app_dir),
                ]
            )
            self.assertEqual(c_p, 0, e_p)
            prep = json.loads(o_p)
            self.assertEqual(len(prep["workspace"]["tracked_repos"]), 1)
            handoff_state.record_dispatched(
                handoff_core.handoff_state_path(data_dir, "hoff-subrepo-1"),
                destination_id="dest-subrepo-1",
                title="Handoff: subrepo",
                model=None,
                archival_authorized=False,
                workspace=prep["workspace"],
                backup_packet_path=prep["backup_packet_path"],
                source_id=None,
                project_id=None,
                chain_id=prep["chain_id"],
                handoff_id="hoff-subrepo-1",
            )

            c_ok, o_ok, e_ok = _run_cli(
                [
                    "confirm",
                    "--handoff-id",
                    "hoff-subrepo-1",
                    "--cwd",
                    str(proj_root),
                    "--portable-projectless",
                    "--permissions-verified",
                    "--data-dir",
                    str(data_dir),
                ],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-subrepo-1"},
            )
            self.assertEqual(c_ok, 0, e_ok)
            self.assertEqual(json.loads(o_ok)["status"], "verified")

            # Mutate nested subrepo -> confirm automatically inherits tracked_repos and catches regression
            (subrepo / "README.md").write_text("changed\n", encoding="utf-8")
            c_reg, o_reg, _ = _run_cli(
                [
                    "confirm",
                    "--handoff-id",
                    "hoff-subrepo-1",
                    "--cwd",
                    str(proj_root),
                    "--portable-projectless",
                    "--permissions-verified",
                    "--data-dir",
                    str(data_dir),
                ],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-subrepo-1"},
            )
            self.assertEqual(c_reg, 1)
            reg_obj = json.loads(o_reg)
            self.assertEqual(reg_obj["status"], "regression")
            self.assertTrue(any("tracked_repo_mismatch" in m for m in reg_obj["mismatches"]))

            # 2. assess --from-state warns when session_state is missing, and recomputes live config window
            c_miss, o_miss, e_miss = _run_cli(
                [
                    "assess",
                    "--from-state",
                    "--conversation-id",
                    "conv-does-not-exist",
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(c_miss, 0, e_miss)
            miss_obj = json.loads(o_miss)
            self.assertFalse(miss_obj["state_loaded"])
            self.assertTrue(any("session_state_missing" in w for w in miss_obj["warnings"]))

            conv_live = "conv-live-cfg"
            handoff_core.atomic_write_json(
                handoff_core.session_state_path(data_dir, conv_live),
                {
                    "schema_version": 2,
                    "model": "custom-live-model",
                    "last_context_tokens": 75_000,
                    "context_window": 200_000,
                    "window_source": "builtin_default",
                    "compactions": 0,
                },
            )
            handoff_core.atomic_write_json(
                data_dir / "config.json",
                {"context_windows": {"custom-live-model": 100_000}},
            )
            c_live, o_live, e_live = _run_cli(
                [
                    "assess",
                    "--from-state",
                    "--conversation-id",
                    conv_live,
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(c_live, 0, e_live)
            live_obj = json.loads(o_live)
            self.assertEqual(live_obj["context_window"], 100_000)
            self.assertEqual(live_obj["window_source"], "config_file")
            self.assertEqual(live_obj["decision"], "checkpoint")

            # 3. dispatch rejects explicit --handoff-id conflicting with packet header Handoff ID
            pkt = root / "conflict.md"
            pkt.write_text(_make_valid_packet(), encoding="utf-8")
            c_conf, _, e_conf = _run_cli(
                [
                    "dispatch",
                    str(pkt),
                    "--handoff-id",
                    "hoff-different-id",
                    "--data-dir",
                    str(data_dir),
                    "--app-data-dir",
                    str(app_dir),
                ]
            )
            self.assertEqual(c_conf, 1)
            self.assertIn("conflicts with packet header", e_conf)

    def test_pack_b_assess_auto_signals_max_fusion_and_l1_degradation_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            handoff_core.atomic_write_json(
                data_dir / "config.json",
                {"context_windows": {"m-100k": 100_000}},
            )

            # 1. Low occupancy (30%) + 1 auto_signal + reported=1 -> max(1,1)=1 -> checkpoint (no double-count)
            conv_1 = "conv-auto-1"
            handoff_core.atomic_write_json(
                handoff_core.session_state_path(data_dir, conv_1),
                {
                    "schema_version": 2,
                    "model": "m-100k",
                    "last_context_tokens": 30_000,
                    "compactions": 0,
                    "planner_steps": 42,
                    "auto_signals": ["tool_thrashing"],
                },
            )
            c1, o1, e1 = _run_cli(
                [
                    "assess",
                    "--from-state",
                    "--conversation-id",
                    conv_1,
                    "--degradation-signals",
                    "1",
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(c1, 0, e1)
            r1 = json.loads(o1)
            self.assertEqual(r1["auto_degradation_signals"], 1)
            self.assertEqual(r1["auto_signal_reasons"], ["tool_thrashing"])
            self.assertEqual(r1["reported_degradation_signals"], 1)
            self.assertEqual(r1["effective_degradation_signals"], 1)
            self.assertEqual(r1["planner_steps"], 42)
            self.assertEqual(r1["decision"], "checkpoint")

            # 2. Low occupancy (30%) + 2 auto_signals -> handoff-needs-authorization even when reported=0
            conv_2 = "conv-auto-2"
            handoff_core.atomic_write_json(
                handoff_core.session_state_path(data_dir, conv_2),
                {
                    "schema_version": 2,
                    "model": "m-100k",
                    "last_context_tokens": 30_000,
                    "compactions": 0,
                    "planner_steps": 110,
                    "auto_signals": ["long_trajectory", "redundant_reads"],
                },
            )
            c2, o2, e2 = _run_cli(
                [
                    "assess",
                    "--from-state",
                    "--conversation-id",
                    conv_2,
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(c2, 0, e2)
            r2 = json.loads(o2)
            self.assertEqual(r2["effective_degradation_signals"], 2)
            self.assertEqual(r2["decision"], "handoff-needs-authorization")

            # 3. L1 (72%) + 1 degradation signal -> upgrades from checkpoint to handoff!
            conv_l1 = "conv-l1-deg"
            handoff_core.atomic_write_json(
                handoff_core.session_state_path(data_dir, conv_l1),
                {
                    "schema_version": 2,
                    "model": "m-100k",
                    "last_context_tokens": 72_000,
                    "compactions": 0,
                    "planner_steps": 50,
                    "auto_signals": ["tool_thrashing"],
                },
            )
            c3, o3, e3 = _run_cli(
                [
                    "assess",
                    "--from-state",
                    "--conversation-id",
                    conv_l1,
                    "--standing-authorization",
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(c3, 0, e3)
            r3 = json.loads(o3)
            self.assertEqual(r3["decision"], "handoff-ready")
            self.assertTrue(any("L1" in reason for reason in r3["handoff_reasons"]), r3["handoff_reasons"])

    def test_cli_terminal_state_guards_cross_field_consistency_and_negative_compactions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"
            proj_root = root / "proj_root"
            proj_root.mkdir()
            subrepo = proj_root / "subrepo"
            _init_git_repo(subrepo)

            # 1. prepare --from-file rejects conflicting explicit CLI args
            draft = root / "draft.md"
            draft.write_text(_make_valid_packet(), encoding="utf-8")
            for flag, bad_val in (
                ("--handoff-id", "hoff-other"),
                ("--chain-id", "chain-other"),
                ("--source-id", "conv-other"),
                ("--project-id", "proj-other"),
            ):
                with self.subTest(conflict_flag=flag):
                    c_cf, _, e_cf = _run_cli(
                        [
                            "prepare",
                            "--cwd",
                            str(subrepo),
                            "--workspace-root",
                            str(subrepo),
                            "--from-file",
                            str(draft),
                            flag,
                            bad_val,
                            "--data-dir",
                            str(data_dir),
                            "--app-data-dir",
                            str(app_dir),
                        ]
                    )
                    self.assertEqual(c_cf, 1)
                    self.assertIn("conflicts with packet header", e_cf)

            # 2. prepare rejects backup path inside a tracked subrepo
            c_tr, _, e_tr = _run_cli(
                [
                    "prepare",
                    "--cwd",
                    str(proj_root),
                    "--workspace-root",
                    str(proj_root),
                    "--portable-projectless",
                    "--track-repo",
                    str(subrepo),
                    "--output",
                    str(subrepo / "leaked.md"),
                    "--handoff-id",
                    "hoff-tr-guard",
                    "--data-dir",
                    str(data_dir),
                    "--app-data-dir",
                    str(app_dir),
                ]
            )
            self.assertEqual(c_tr, 1)
            self.assertIn("outside git repository", e_tr)

            # 3. prepare cleans up backup_path if init_prepared_state raises OSError
            out_fail = root / "orphan_backup.md"
            with mock.patch.object(
                handoff_cli, "init_prepared_state", side_effect=OSError("disk full")
            ):
                c_os, _, e_os = _run_cli(
                    [
                        "prepare",
                        "--cwd",
                        str(subrepo),
                        "--workspace-root",
                        str(subrepo),
                        "--handoff-id",
                        "hoff-os-err",
                        "--output",
                        str(out_fail),
                        "--data-dir",
                        str(data_dir),
                        "--app-data-dir",
                        str(app_dir),
                    ]
                )
            self.assertEqual(c_os, 1)
            self.assertIn("disk full", e_os)
            self.assertFalse(out_fail.exists())

            # 4. dispatch rejects conflicting --chain-id, invalid source_id, backup_path leak, and terminal states
            c_ch, _, e_ch = _run_cli(
                [
                    "dispatch",
                    str(draft),
                    "--chain-id",
                    "chain-conflict",
                    "--data-dir",
                    str(data_dir),
                    "--app-data-dir",
                    str(app_dir),
                ]
            )
            self.assertEqual(c_ch, 1)
            self.assertIn("conflicts with packet header Chain ID", e_ch)

            c_bad_src, _, e_bad_src = _run_cli(
                [
                    "dispatch",
                    str(draft),
                    "--source-id",
                    "../evil-src",
                    "--data-dir",
                    str(data_dir),
                    "--app-data-dir",
                    str(app_dir),
                ]
            )
            self.assertEqual(c_bad_src, 1)
            self.assertIn("Invalid source_id", e_bad_src)

            custom_pkt = root / "custom_backup_packet.md"
            subrepo_head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=str(subrepo), check=True, capture_output=True, text=True
            ).stdout.strip()
            custom_pkt.write_text(
                _make_valid_packet(path=str(subrepo), extra_body=f"See {custom_pkt.resolve()}").replace(
                    "- Branch & HEAD: main @ 1e94575",
                    f"- Branch & HEAD: main @ {subrepo_head}",
                ),
                encoding="utf-8",
            )
            c_b_leak, _, e_b_leak = _run_cli(
                [
                    "dispatch",
                    str(custom_pkt),
                    "--cwd",
                    str(subrepo),
                    "--workspace-root",
                    str(subrepo),
                    "--data-dir",
                    str(data_dir),
                    "--app-data-dir",
                    str(app_dir),
                ]
            )
            self.assertEqual(c_b_leak, 1)
            self.assertIn("backup packet path", e_b_leak)

            # Telemetry gate block emits handoff_reasons / checkpoint_reasons / auto_signal_reasons / warnings
            c_tel, o_tel, _ = _run_cli(
                [
                    "dispatch",
                    str(draft),
                    "--used-tokens",
                    "72000",
                    "--context-window",
                    "100000",
                    "--data-dir",
                    str(data_dir),
                    "--app-data-dir",
                    str(app_dir),
                ]
            )
            self.assertEqual(c_tel, 1)
            tel_obj = json.loads(o_tel)
            self.assertEqual(tel_obj["decision"], "checkpoint")
            self.assertIn("handoff_reasons", tel_obj)
            self.assertIn("checkpoint_reasons", tel_obj)
            self.assertIn("auto_signal_reasons", tel_obj)
            self.assertIn("warnings", tel_obj)
            self.assertTrue(tel_obj["checkpoint_reasons"])

            # Terminal state protection: dispatch rejects DISPATCHED/VISIBLE/VERIFIED/ARCHIVED before RPC
            for term_state in ("DISPATCHED", "VISIBLE", "VERIFIED", "ARCHIVED"):
                hid = f"hoff-term-{term_state.lower()}"
                sp = handoff_core.handoff_state_path(data_dir, hid)
                term_pkt = root / f"{hid}.md"
                term_pkt.write_text(
                    _make_valid_packet().replace("hoff-test-001", hid),
                    encoding="utf-8",
                )
                handoff_core.atomic_write_json(
                    sp,
                    {
                        "schema_version": 2,
                        "handoff_id": hid,
                        "chain_id": "chain-test-001",
                        "lifecycle_state": term_state,
                        "destination": {
                            "id": f"dest-term-{term_state.lower()}",
                            "visibility_verified": True,
                        },
                        "backup_packet_path": str(term_pkt),
                        "workspace": {"cwd": str(subrepo)},
                    },
                )
                with mock.patch.object(
                    handoff_cli, "ConversationClient", side_effect=AssertionError("must not call RPC")
                ):
                    c_t, _, e_t = _run_cli(
                        [
                            "dispatch",
                            "--handoff-id",
                            hid,
                            "--data-dir",
                            str(data_dir),
                            "--app-data-dir",
                            str(app_dir),
                        ]
                    )
                self.assertEqual(c_t, 1)
                self.assertIn(term_state, e_t)

            # 5. confirm on ARCHIVED state returns clean JSON error (catches ValueError)
            c_cf_arch, _, e_cf_arch = _run_cli(
                [
                    "confirm",
                    "--handoff-id",
                    "hoff-term-archived",
                    "--cwd",
                    str(subrepo),
                    "--permissions-verified",
                    "--data-dir",
                    str(data_dir),
                ],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-term-archived"},
            )
            self.assertEqual(c_cf_arch, 1)
            self.assertEqual(json.loads(e_cf_arch)["command"], "confirm")
            self.assertIn("ARCHIVED", json.loads(e_cf_arch)["error"])

            # 6. assess --from-state ignores negative session_state["compactions"] cleanly
            conv_neg = "conv-neg-comp"
            handoff_core.atomic_write_json(
                handoff_core.session_state_path(data_dir, conv_neg),
                {
                    "schema_version": 2,
                    "last_context_tokens": 10_000,
                    "context_window": 100_000,
                    "compactions": -5,
                },
            )
            c_neg, o_neg, e_neg = _run_cli(
                [
                    "assess",
                    "--from-state",
                    "--conversation-id",
                    conv_neg,
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(c_neg, 0, e_neg)
            self.assertEqual(json.loads(o_neg)["compactions"], 0)

            # 7. close-source handles ValueError from invalid persisted source_id cleanly
            bad_src_hid = "hoff-bad-close-src"
            bad_src_pkt = root / "bad_close.md"
            bad_src_pkt.write_text(_make_valid_packet(), encoding="utf-8")
            handoff_core.atomic_write_json(
                handoff_core.handoff_state_path(data_dir, bad_src_hid),
                {
                    "schema_version": 2,
                    "handoff_id": bad_src_hid,
                    "chain_id": "chain-1",
                    "lifecycle_state": "VERIFIED",
                    "source_id": "../bad-src",
                    "backup_packet_path": str(bad_src_pkt),
                    "archival_authorized": True,
                    "destination": {"id": "dest-1", "visibility_verified": True},
                    "handshake": {"status": "verified", "permissions_verified": True},
                    "closure": {"archived_confirmed": False, "archived_at": None, "blockers": [], "error": None},
                },
            )
            c_cs_bad, o_cs_bad, _ = _run_cli(
                [
                    "close-source",
                    "--handoff-id",
                    bad_src_hid,
                    "--authorized",
                    "--ls-address",
                    "127.0.0.1:1",
                    "--data-dir",
                    str(data_dir),
                ]
            )
            self.assertEqual(c_cs_bad, 1)
            cs_bad_obj = json.loads(o_cs_bad)
            self.assertFalse(cs_bad_obj["archived_confirmed"])
            self.assertTrue(any("Invalid conversation_id" in b for b in cs_bad_obj["blockers"]), cs_bad_obj)


if __name__ == "__main__":
    unittest.main()
