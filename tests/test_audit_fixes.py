"""Deterministic regression tests for audit findings #1-#14."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = REPO_ROOT / "hooks" / "context_health.py"
SCRIPTS_DIR = REPO_ROOT / "skills" / "context-handoff" / "scripts"
for _p in (str(REPO_ROOT / "hooks"), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import context_health  # noqa: E402
import conversation_bridge  # noqa: E402
import handoff_cli  # noqa: E402
import handoff_core  # noqa: E402
import handoff_state  # noqa: E402
import handoff_workspace  # noqa: E402
import time  # noqa: E402
import subprocess  # noqa: E402
import io  # noqa: E402
from contextlib import redirect_stderr, redirect_stdout  # noqa: E402


def _run_cli(argv: list[str], *, env_overrides: dict[str, str | None] | None = None) -> tuple[int, str, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    saved: dict[str, str | None] = {}
    if env_overrides:
        for k, v in env_overrides.items():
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


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


def _make_full_valid_packet(
    *,
    handoff_id: str,
    chain_id: str = "chain-audit",
    source_id: str = "src-a",
    project_id: str = "proj-audit",
    archival: str = "not-authorized",
    cwd: str = "/tmp/repo",
    branch_head: str | None = None,
) -> str:
    if branch_head is None:
        cwd_p = Path(cwd)
        if (cwd_p / ".git").exists():
            res = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(cwd_p),
                capture_output=True,
                text=True,
            )
            head_sha = res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else "abc1234"
            branch_head = f"main @ {head_sha}"
        else:
            branch_head = "main @ abc1234"
    return f"""# Context Handoff Packet

- Created: 2026-12-12T00:00:00Z
- Handoff ID: {handoff_id}
- Chain ID: {chain_id}
- Source conversation: {source_id}
- Source project: {project_id}

## Goal & Acceptance Criteria
Verify audit fix for {handoff_id} with deterministic regression assertions.

## Communication Preferences
- Reply language: English
- Locale or time zone: UTC

## Constraints
- Pure stdlib, strict fail-closed validation, never touch .devcontainer/.

## Workspace
- Path: {cwd}
- Kind: primary git checkout
- Compatibility: compatible
- Repo: repo
- Branch & HEAD: {branch_head}
- Working state: clean

## Verified
- VERIFIED — baseline unit checks executed on current checkout.

## Unverified & Open
- UNVERIFIED — destination handshake pending.

## Discarded Approaches
- Skipping identity checks across steps (rejected for safety).

## Next Action & Sentinel
- Run confirm with [--permissions-verified] after checking git status.

## Handoff State
- Source archival: {archival}
- Trigger & usage: requested; savings_percent=null
"""


def _make_plugin_packet_stub(handoff_id: str) -> str:
    return (
        "# Context Handoff Packet\n\n"
        "- Created: 2026-01-01T00:00:00Z\n"
        f"- Handoff ID: {handoff_id}\n"
        "- Chain ID: chain-test\n"
    )


class TestBatch1CleanupAudit(unittest.TestCase):
    def test_07_symlink_managed_dirs_and_unrelated_markdown_never_deleted(self) -> None:
        now = datetime.now(timezone.utc)
        old_dt = now - timedelta(days=45)
        old_iso = handoff_core.format_utc_z(old_dt)
        old_ts = old_dt.timestamp()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            notes_dir = root / "external_notes"
            notes_dir.mkdir()
            ext_note = notes_dir / "notes.md"
            ext_note.write_text("# Personal notes\n", encoding="utf-8")
            os.utime(ext_note, (old_ts, old_ts))
            ext_pkt = notes_dir / "hoff-ext.md"
            ext_pkt.write_text(_make_plugin_packet_stub("hoff-ext"), encoding="utf-8")
            os.utime(ext_pkt, (old_ts, old_ts))

            ext_sessions = root / "external_sessions"
            ext_sessions.mkdir()
            ext_sess_json = ext_sessions / ("a" * 64 + ".json")
            ext_sess_json.write_text(
                json.dumps({"schema_version": 2, "updated_at": old_iso}), encoding="utf-8"
            )
            os.utime(ext_sess_json, (old_ts, old_ts))

            ext_handoffs = root / "external_handoffs"
            ext_handoffs.mkdir()
            ext_h_json = ext_handoffs / "hoff-ext.json"
            ext_h_json.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "handoff_id": "hoff-ext",
                        "lifecycle_state": "ARCHIVED",
                        "backup_packet_path": str(ext_pkt),
                        "updated_at": old_iso,
                    }
                ),
                encoding="utf-8",
            )
            os.utime(ext_h_json, (old_ts, old_ts))

            # 1. Symlinked backups/, handoffs/, and sessions/ MUST be skipped entirely
            data_sym = root / "plugin_data_sym"
            data_sym.mkdir()
            (data_sym / "backups").symlink_to(notes_dir)
            (data_sym / "handoffs").symlink_to(ext_handoffs)
            (data_sym / "sessions").symlink_to(ext_sessions)

            context_health._prune_stale_sessions(
                data_sym / "sessions", data_sym / "sessions" / "keep.json", now
            )
            context_health._prune_stale_handoffs(data_sym, now, 30)

            self.assertTrue(ext_note.exists(), "Unrelated note in symlinked backups/ was deleted")
            self.assertTrue(ext_pkt.exists(), "Packet in symlinked backups/ was deleted")
            self.assertTrue(ext_sess_json.exists(), "File in symlinked sessions/ was deleted")
            self.assertTrue(ext_h_json.exists(), "File in symlinked handoffs/ was deleted")

            # 2. Normal backups/ dir: unrelated .md MUST NOT be deleted, while orphan plugin packet IS deleted
            data_real = root / "plugin_data_real"
            (data_real / "handoffs").mkdir(parents=True)
            (data_real / "backups").mkdir(parents=True)
            unrelated_md = data_real / "backups" / "my-notes.md"
            unrelated_md.write_text("# My random notes\nNo handoff headers here.\n", encoding="utf-8")
            os.utime(unrelated_md, (old_ts, old_ts))

            orphan_plugin_md = data_real / "backups" / "hoff-orphan-real.md"
            orphan_plugin_md.write_text(_make_plugin_packet_stub("hoff-orphan-real"), encoding="utf-8")
            os.utime(orphan_plugin_md, (old_ts, old_ts))

            context_health._prune_stale_handoffs(data_real, now, 30)
            self.assertTrue(unrelated_md.exists(), "Unrelated .md inside backups/ must not be deleted")
            self.assertFalse(orphan_plugin_md.exists(), "Orphan plugin handoff packet should be pruned")

    def test_08_expired_handoff_never_deletes_backup_referenced_by_active_handoff(self) -> None:
        now = datetime.now(timezone.utc)
        old_dt = now - timedelta(days=45)
        old_iso = handoff_core.format_utc_z(old_dt)
        old_ts = old_dt.timestamp()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            handoffs_dir = data_dir / "handoffs"
            backups_dir = data_dir / "backups"
            handoffs_dir.mkdir(parents=True)
            backups_dir.mkdir(parents=True)

            external_old_bp = root / "external-old.md"
            external_old_bp.write_text(_make_plugin_packet_stub("old"), encoding="utf-8")
            os.utime(external_old_bp, (old_ts, old_ts))

            # Active transaction 'live' stores its backup at backups/old.md!
            shared_named_bp = backups_dir / "old.md"
            shared_named_bp.write_text(_make_plugin_packet_stub("live"), encoding="utf-8")
            os.utime(shared_named_bp, (old_ts, old_ts))

            # Expired transaction 'old' points to external_old_bp (NOT backups/old.md)
            old_state = handoffs_dir / "old.json"
            old_state.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "handoff_id": "old",
                        "lifecycle_state": "ARCHIVED",
                        "backup_packet_path": str(external_old_bp),
                        "updated_at": old_iso,
                    }
                ),
                encoding="utf-8",
            )
            os.utime(old_state, (old_ts, old_ts))

            live_state = handoffs_dir / "live.json"
            live_state.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "handoff_id": "live",
                        "lifecycle_state": "VERIFIED",
                        "backup_packet_path": str(shared_named_bp),
                        "updated_at": old_iso,
                    }
                ),
                encoding="utf-8",
            )
            os.utime(live_state, (old_ts, old_ts))

            context_health._prune_stale_handoffs(data_dir, now, 30)

            self.assertFalse(old_state.exists(), "Expired ARCHIVED state 'old' should be pruned")
            self.assertTrue(external_old_bp.exists(), "External backup must never be deleted")
            self.assertTrue(live_state.exists(), "Active VERIFIED state 'live' must be kept")
            self.assertTrue(
                shared_named_bp.exists(),
                "Backup backups/old.md owned by active 'live' must NOT be deleted when pruning 'old'",
            )

    def test_09_prune_rereads_under_lock_and_skips_freshly_updated_or_leased_record(self) -> None:
        now = datetime.now(timezone.utc)
        old_dt = now - timedelta(days=45)
        old_iso = handoff_core.format_utc_z(old_dt)
        old_ts = old_dt.timestamp()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            handoffs_dir = data_dir / "handoffs"
            backups_dir = data_dir / "backups"
            sessions_dir = data_dir / "sessions"
            handoffs_dir.mkdir(parents=True)
            backups_dir.mkdir(parents=True)
            sessions_dir.mkdir(parents=True)

            # 1. Deterministic interleave for handoff: between initial read and safe_unlink_lock,
            # acquire_dispatch_lease updates the record.
            bp = backups_dir / "hoff-race.md"
            bp.write_text(_make_plugin_packet_stub("hoff-race"), encoding="utf-8")
            os.utime(bp, (old_ts, old_ts))
            hp = handoffs_dir / "hoff-race.json"
            hp.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "handoff_id": "hoff-race",
                        "lifecycle_state": "PREPARED",
                        "backup_packet_path": str(bp),
                        "created_at": old_iso,
                        "updated_at": old_iso,
                    }
                ),
                encoding="utf-8",
            )
            os.utime(hp, (old_ts, old_ts))

            orig_safe_unlink = context_health.safe_unlink_lock
            interleaved = {"done": False}

            def _interleaving_unlink(lock_path: Path, **kwargs: object) -> bool:
                if not interleaved["done"] and kwargs.get("unlink_target") == hp:
                    interleaved["done"] = True
                    handoff_state.acquire_dispatch_lease(hp, handoff_id="hoff-race")
                return orig_safe_unlink(lock_path, **kwargs)  # type: ignore[arg-type]

            with mock.patch.object(context_health, "safe_unlink_lock", side_effect=_interleaving_unlink):
                context_health._prune_stale_handoffs(data_dir, now, 30)

            self.assertTrue(interleaved["done"])
            self.assertTrue(hp.exists(), "Freshly leased handoff must NOT be deleted by stale pre-lock snapshot")
            self.assertTrue(bp.exists(), "Backup of freshly leased handoff must NOT be deleted")

            # 2. Same deterministic interleave for sessions/
            sp = sessions_dir / ("c" * 64 + ".json")
            sp.write_text(json.dumps({"schema_version": 2, "updated_at": old_iso}), encoding="utf-8")
            os.utime(sp, (old_ts, old_ts))
            keep = sessions_dir / "keep.json"
            keep.write_text(json.dumps({"schema_version": 2, "updated_at": handoff_core.format_utc_z(now)}), encoding="utf-8")

            interleaved_sess = {"done": False}

            def _interleaving_sess_unlink(lock_path: Path, **kwargs: object) -> bool:
                if not interleaved_sess["done"] and kwargs.get("unlink_target") == sp:
                    interleaved_sess["done"] = True
                    handoff_core.locked_update_json(
                        sp,
                        lambda cur: {**cur, "updated_at": handoff_core.format_utc_z(now)},
                    )
                return orig_safe_unlink(lock_path, **kwargs)  # type: ignore[arg-type]

            with mock.patch.object(context_health, "safe_unlink_lock", side_effect=_interleaving_sess_unlink):
                context_health._prune_stale_sessions(sessions_dir, keep, now)

            self.assertTrue(interleaved_sess["done"])
            self.assertTrue(sp.exists(), "Freshly updated session must NOT be deleted by pre-lock snapshot")

    def test_14_prune_cursor_prevents_tail_starvation_over_500_sessions(self) -> None:
        now = datetime.now(timezone.utc)
        fresh_iso = handoff_core.format_utc_z(now - timedelta(days=1))
        old_dt = now - timedelta(days=45)
        old_iso = handoff_core.format_utc_z(old_dt)
        old_ts = old_dt.timestamp()

        with tempfile.TemporaryDirectory() as tmp:
            sessions_dir = Path(tmp) / "sessions"
            sessions_dir.mkdir()
            keep = sessions_dir / "0000_keep.json"
            keep.write_text(json.dumps({"schema_version": 2, "updated_at": fresh_iso}), encoding="utf-8")

            # 519 fresh files + 1 stale file at the very end (sorted tail)
            for idx in range(519):
                p = sessions_dir / f"s_{idx:04d}.json"
                p.write_text(json.dumps({"schema_version": 2, "updated_at": fresh_iso}), encoding="utf-8")
            tail_stale = sessions_dir / "z_9999_stale.json"
            tail_stale.write_text(json.dumps({"schema_version": 2, "updated_at": old_iso}), encoding="utf-8")
            os.utime(tail_stale, (old_ts, old_ts))

            # Run 3 consecutive SessionStart prunes; tail entry MUST be reached and pruned!
            for _ in range(3):
                context_health._prune_stale_sessions(sessions_dir, keep, now)
                if not tail_stale.exists():
                    break
            self.assertFalse(
                tail_stale.exists(),
                "Stale session beyond MAX_PRUNE_SCAN_ENTRIES (500) suffered tail starvation",
            )


class _FakeConvClient:
    def __init__(self) -> None:
        self.created: list[dict[str, object]] = []
        self.archived: list[str] = []
        self.conversations: dict[str, dict[str, object]] = {}
        self.on_create: object = None
        self.on_get: object = None
        self.last_list_truncated: bool = False

    def create_conversation(
        self,
        *,
        title: str,
        prompt_text: str,
        project_id: str | None = None,
        environment_id: str | None = None,
        tags: list[str] | None = None,
        model: str | None = None,
    ) -> dict[str, object]:
        rec = {
            "id": f"dest-{len(self.created) + 1}",
            "title": title,
            "projectId": project_id,
            "metadata": {"projectId": project_id},
            "tags": list(tags or []),
            "annotations": {"title": title, "archived": False, "pinned": False},
            "state": {"runState": "RUN_STATE_RUNNING"},
        }
        self.created.append(rec)
        self.conversations[str(rec["id"])] = rec
        if callable(self.on_create):
            return self.on_create(rec)
        return rec

    def get_conversation(self, conversation_id: str) -> dict[str, object]:
        if callable(self.on_get):
            self.on_get(conversation_id)
        return self.conversations.get(
            conversation_id,
            {"id": conversation_id, "annotations": {"archived": False, "pinned": False}},
        )

    def list_conversations(self, **kwargs: object) -> list[dict[str, object]]:
        del kwargs
        return list(self.conversations.values())

    def archive_conversation(
        self,
        conversation_id: str,
        *,
        preserve_annotations: dict[str, object] | None = None,
    ) -> dict[str, object]:
        del preserve_annotations
        self.archived.append(conversation_id)
        conv = self.conversations.setdefault(
            conversation_id, {"id": conversation_id, "annotations": {}}
        )
        ann = dict(conv.get("annotations") or {})  # type: ignore[arg-type]
        ann["archived"] = True
        conv["annotations"] = ann
        return conv


class TestBatch2HandoffArchivalAudit(unittest.TestCase):
    def test_01_archival_authorization_cannot_be_inherited_across_different_source_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            c_p, _, e_p = _run_cli(
                [
                    "prepare",
                    "--cwd", str(repo),
                    "--workspace-root", str(repo),
                    "--handoff-id", "hoff-a1",
                    "--chain-id", "chain-a1",
                    "--source-id", "srcA",
                    "--project-id", "projA",
                    "--archival-authorized",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_p, 0, e_p)

            alt_pkt = root / "alt_srcB.md"
            alt_pkt.write_text(
                _make_full_valid_packet(
                    handoff_id="hoff-a1",
                    chain_id="chain-a1",
                    source_id="srcB",
                    project_id="projA",
                    archival="not-authorized",
                    cwd=str(repo),
                ),
                encoding="utf-8",
            )

            fake_client = _FakeConvClient()
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=fake_client):
                c_d, o_d, e_d = _run_cli(
                    [
                        "dispatch",
                        "--handoff-id", "hoff-a1",
                        "--packet", str(alt_pkt),
                        "--source-id", "srcB",
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(c_d, 1, f"Expected dispatch rejection on source_id mismatch; stdout={o_d}")
            self.assertEqual(fake_client.created, [], "Must not create destination on identity conflict")
            self.assertEqual(fake_client.archived, [])
            self.assertIn("source_id", (e_d + o_d).lower())

    def test_02_dispatch_snapshots_actual_packet_and_gate3_rejects_tampered_or_template_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            # Prepare generates unfilled template at backups/hoff-a2.md
            c_p, o_p, e_p = _run_cli(
                [
                    "prepare",
                    "--cwd", str(repo),
                    "--workspace-root", str(repo),
                    "--handoff-id", "hoff-a2",
                    "--chain-id", "chain-a2",
                    "--source-id", "src-a2",
                    "--project-id", "proj-a2",
                    "--archival-authorized",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_p, 0, e_p)
            prep = json.loads(o_p)
            orig_backup = Path(prep["backup_packet_path"])
            self.assertIn("[FILL:", orig_backup.read_text(encoding="utf-8"))

            # User saves filled packet to a separate file and passes --packet
            filled_pkt = root / "filled_copy.md"
            filled_text = _make_full_valid_packet(
                handoff_id="hoff-a2",
                chain_id="chain-a2",
                source_id="src-a2",
                project_id="proj-a2",
                archival="authorized",
                cwd=str(repo),
            )
            filled_pkt.write_text(filled_text, encoding="utf-8")

            fake_client = _FakeConvClient()

            def _materialize_on_create(rec: dict[str, object]) -> dict[str, object]:
                tr = app_dir / "brain" / str(rec["id"]) / ".system_generated" / "logs" / "transcript.jsonl"
                tr.parent.mkdir(parents=True, exist_ok=True)
                tr.write_text('{"type":"USER_INPUT"}\n', encoding="utf-8")
                return rec

            fake_client.on_create = _materialize_on_create

            with mock.patch.object(handoff_cli, "ConversationClient", return_value=fake_client):
                c_d, o_d, e_d = _run_cli(
                    [
                        "dispatch",
                        "--handoff-id", "hoff-a2",
                        "--packet", str(filled_pkt),
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(c_d, 0, f"stderr={e_d} stdout={o_d}")

            # Snapshot on disk MUST now contain the exact dispatched text (NOT unfilled template)
            st = handoff_core.read_json_safe(handoff_core.handoff_state_path(data_dir, "hoff-a2"))
            snap_path = Path(st["backup_packet_path"])
            self.assertEqual(snap_path.read_text(encoding="utf-8"), filled_text)
            self.assertEqual(st.get("dispatched_packet_sha256"), handoff_core.sha256_text(filled_text))

            # Confirm cleanly from destination
            c_cf, _, e_cf = _run_cli(
                [
                    "confirm",
                    "--handoff-id", "hoff-a2",
                    "--cwd", str(repo),
                    "--permissions-verified",
                    "--data-dir", str(data_dir),
                ],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-1"},
            )
            self.assertEqual(c_cf, 0, e_cf)

            # Tamper with backup file after dispatch -> Gate 3 MUST reject archival!
            snap_path.write_text("arbitrary non-empty utf-8 text\n", encoding="utf-8")
            with mock.patch.object(handoff_cli, "_optional_client", return_value=fake_client):
                c_cs, o_cs, _ = _run_cli(
                    ["close-source", "--handoff-id", "hoff-a2", "--data-dir", str(data_dir)]
                )
            self.assertEqual(c_cs, 1, f"Tampered backup must block archival: {o_cs}")
            self.assertEqual(fake_client.archived, [], "Must not archive source when backup digest mismatches")

    def test_03_confirm_enforces_stage_permissions_identity_and_await_matches_dest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            c_p, _, e_p = _run_cli(
                [
                    "prepare",
                    "--cwd", str(repo),
                    "--workspace-root", str(repo),
                    "--handoff-id", "hoff-a3",
                    "--chain-id", "chain-a3",
                    "--source-id", "src-a3",
                    "--project-id", "proj-a3",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_p, 0, e_p)

            # 1. Confirm directly on PREPARED (no destination allocated) MUST fail
            c_pre, o_pre, e_pre = _run_cli(
                [
                    "confirm",
                    "--handoff-id", "hoff-a3",
                    "--cwd", str(repo),
                    "--permissions-verified",
                    "--data-dir", str(data_dir),
                ]
            )
            self.assertEqual(c_pre, 1, f"PREPARED confirm must fail; stdout={o_pre}")
            st_pre = handoff_core.read_json_safe(handoff_core.handoff_state_path(data_dir, "hoff-a3"))
            self.assertEqual(st_pre["lifecycle_state"], "PREPARED")

            # Dispatch properly -> dest-1 allocated
            pkt = Path(st_pre["backup_packet_path"])
            pkt.write_text(
                _make_full_valid_packet(
                    handoff_id="hoff-a3", chain_id="chain-a3", source_id="src-a3", project_id="proj-a3", cwd=str(repo)
                ),
                encoding="utf-8",
            )
            fake_client = _FakeConvClient()

            def _mat(rec: dict[str, object]) -> dict[str, object]:
                tr = app_dir / "brain" / str(rec["id"]) / ".system_generated" / "logs" / "transcript.jsonl"
                tr.parent.mkdir(parents=True, exist_ok=True)
                tr.write_text('{"type":"USER_INPUT"}\n', encoding="utf-8")
                return rec

            fake_client.on_create = _mat
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=fake_client):
                c_d, _, e_d = _run_cli(
                    [
                        "dispatch",
                        "--handoff-id", "hoff-a3",
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(c_d, 0, e_d)

            # 2. Confirm from source conversation env MUST be rejected
            c_src, o_src, e_src = _run_cli(
                [
                    "confirm",
                    "--handoff-id", "hoff-a3",
                    "--cwd", str(repo),
                    "--permissions-verified",
                    "--data-dir", str(data_dir),
                ],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "src-a3"},
            )
            self.assertEqual(c_src, 1, f"Source conversation must not confirm destination: {o_src}")
            self.assertIn("source", (e_src + o_src).lower())

            # 3. Confirm without --permissions-verified MUST NOT emit HANDOFF VERIFIED
            c_noperm, o_noperm, _ = _run_cli(
                [
                    "confirm",
                    "--handoff-id", "hoff-a3",
                    "--cwd", str(repo),
                    "--data-dir", str(data_dir),
                ],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-1"},
            )
            self.assertEqual(c_noperm, 1)
            noperm_res = json.loads(o_noperm)
            self.assertNotEqual(noperm_res["marker"], "HANDOFF VERIFIED")
            self.assertEqual(noperm_res["status"], "needs-compatible-permissions")

            # 4. Valid confirm from dest-1 with --permissions-verified succeeds
            c_ok, o_ok, e_ok = _run_cli(
                [
                    "confirm",
                    "--handoff-id", "hoff-a3",
                    "--cwd", str(repo),
                    "--permissions-verified",
                    "--data-dir", str(data_dir),
                ],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-1"},
            )
            self.assertEqual(c_ok, 0, e_ok)
            self.assertEqual(json.loads(o_ok)["marker"], "HANDOFF VERIFIED")

            # 5. await-handshake with wrong --destination-id MUST fail (not return dest-1's verified state)
            c_aw, o_aw, e_aw = _run_cli(
                [
                    "await-handshake",
                    "--handoff-id", "hoff-a3",
                    "--destination-id", "other-dest",
                    "--no-client",
                    "--timeout", "0.1",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_aw, 1, f"await-handshake with mismatched destination_id must fail: {o_aw}")
            self.assertIn("destination", (e_aw + o_aw).lower())

    def test_04_concurrent_regression_during_get_conversation_prevents_remote_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            c_p, o_p, e_p = _run_cli(
                [
                    "prepare",
                    "--cwd", str(repo),
                    "--workspace-root", str(repo),
                    "--handoff-id", "hoff-a4",
                    "--chain-id", "chain-a4",
                    "--source-id", "src-a4",
                    "--project-id", "proj-a4",
                    "--archival-authorized",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_p, 0, e_p)
            pkt = Path(json.loads(o_p)["backup_packet_path"])
            pkt.write_text(
                _make_full_valid_packet(
                    handoff_id="hoff-a4", chain_id="chain-a4", source_id="src-a4",
                    project_id="proj-a4", archival="authorized", cwd=str(repo),
                ),
                encoding="utf-8",
            )
            fake_client = _FakeConvClient()

            def _mat(rec: dict[str, object]) -> dict[str, object]:
                tr = app_dir / "brain" / str(rec["id"]) / ".system_generated" / "logs" / "transcript.jsonl"
                tr.parent.mkdir(parents=True, exist_ok=True)
                tr.write_text('{"type":"USER_INPUT"}\n', encoding="utf-8")
                return rec

            fake_client.on_create = _mat
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=fake_client):
                self.assertEqual(
                    _run_cli(
                        [
                            "dispatch",
                            "--handoff-id", "hoff-a4",
                            "--cwd", str(repo),
                            "--workspace-root", str(repo),
                            "--data-dir", str(data_dir),
                            "--app-data-dir", str(app_dir),
                        ]
                    )[0],
                    0,
                )
            self.assertEqual(
                _run_cli(
                    [
                        "confirm",
                        "--handoff-id", "hoff-a4",
                        "--cwd", str(repo),
                        "--permissions-verified",
                        "--data-dir", str(data_dir),
                    ],
                    env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-1"},
                )[0],
                0,
            )

            # Inject concurrent confirm --status regression during initial GetConversation probe
            injected = {"done": False}

            def _inject_regression(conv_id: str) -> None:
                if not injected["done"] and conv_id == "src-a4":
                    injected["done"] = True
                    _run_cli(
                        [
                            "confirm",
                            "--handoff-id", "hoff-a4",
                            "--cwd", str(repo),
                            "--status", "regression",
                            "--reason", "late sentinel failure",
                            "--data-dir", str(data_dir),
                        ],
                        env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-1"},
                    )

            fake_client.on_get = _inject_regression
            with mock.patch.object(handoff_cli, "_optional_client", return_value=fake_client):
                c_cs, o_cs, _ = _run_cli(
                    ["close-source", "--handoff-id", "hoff-a4", "--data-dir", str(data_dir)]
                )
            self.assertTrue(injected["done"])
            self.assertEqual(c_cs, 1, o_cs)
            self.assertEqual(
                fake_client.archived,
                [],
                "archive_conversation MUST NOT be called after concurrent regression transitioned state to BLOCKED",
            )

    def test_05_dispatch_rejects_workspace_drift_since_prepare(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            c_p, o_p, e_p = _run_cli(
                [
                    "prepare",
                    "--cwd", str(repo),
                    "--workspace-root", str(repo),
                    "--handoff-id", "hoff-a5",
                    "--chain-id", "chain-a5",
                    "--source-id", "src-a5",
                    "--project-id", "proj-a5",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_p, 0, e_p)
            pkt = Path(json.loads(o_p)["backup_packet_path"])
            pkt.write_text(
                _make_full_valid_packet(
                    handoff_id="hoff-a5", chain_id="chain-a5", source_id="src-a5", project_id="proj-a5", cwd=str(repo)
                ),
                encoding="utf-8",
            )

            # Produce commit B after prepare!
            (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "commit B"], cwd=str(repo), check=True, capture_output=True)

            fake_client = _FakeConvClient()
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=fake_client):
                c_d, o_d, e_d = _run_cli(
                    [
                        "dispatch",
                        "--handoff-id", "hoff-a5",
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(c_d, 1, f"Dispatch must reject workspace drift since prepare: {o_d}")
            self.assertEqual(fake_client.created, [], "Must not create destination when workspace drifted")
            self.assertIn("drift", (e_d + o_d).lower())

    def test_06_uncertain_create_outcome_prevents_duplicate_destination_on_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            c_p, o_p, e_p = _run_cli(
                [
                    "prepare",
                    "--cwd", str(repo),
                    "--workspace-root", str(repo),
                    "--handoff-id", "hoff-a6",
                    "--chain-id", "chain-a6",
                    "--source-id", "src-a6",
                    "--project-id", "proj-a6",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_p, 0, e_p)
            pkt = Path(json.loads(o_p)["backup_packet_path"])
            pkt.write_text(
                _make_full_valid_packet(
                    handoff_id="hoff-a6", chain_id="chain-a6", source_id="src-a6", project_id="proj-a6", cwd=str(repo)
                ),
                encoding="utf-8",
            )

            # Simulate server accepting CreateConversation (creating dest-1) then losing response
            fake_client = _FakeConvClient()

            def _drop_response(rec: dict[str, object]) -> dict[str, object]:
                tr = app_dir / "brain" / str(rec["id"]) / ".system_generated" / "logs" / "transcript.jsonl"
                tr.parent.mkdir(parents=True, exist_ok=True)
                tr.write_text('{"type":"USER_INPUT"}\n', encoding="utf-8")
                err = conversation_bridge.ConversationServiceError(
                    "CreateConversation transport error: timed out"
                )
                err.uncertain = True
                raise err

            fake_client.on_create = _drop_response

            with mock.patch.object(handoff_cli, "ConversationClient", return_value=fake_client):
                c_d1, o_d1, _ = _run_cli(
                    [
                        "dispatch",
                        "--handoff-id", "hoff-a6",
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(c_d1, 1)
            self.assertEqual(len(fake_client.created), 1)
            st1 = handoff_core.read_json_safe(handoff_core.handoff_state_path(data_dir, "hoff-a6"))
            self.assertEqual(st1.get("block_reason"), "dispatch_uncertain")

            # Retry dispatch: MUST reconcile existing dest-1 via ListConversations (NOT create dest-2!)
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=fake_client):
                c_d2, o_d2, e_d2 = _run_cli(
                    [
                        "dispatch",
                        "--handoff-id", "hoff-a6",
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(
                len(fake_client.created),
                1,
                f"Retry must NOT create a second destination! created={fake_client.created}",
            )
            self.assertEqual(c_d2, 0, f"Reconciling existing dest-1 should succeed: stderr={e_d2} stdout={o_d2}")
            self.assertEqual(json.loads(o_d2)["destination_id"], "dest-1")


class TestBatch3IntegrityTelemetryBridgeAudit(unittest.TestCase):
    def test_10_workspace_detects_staged_vs_worktree_diff_large_untracked_and_incomplete_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)

            # 1. Identical working tree with DIFFERENT staged index MUST produce mismatch!
            (repo / "app.py").write_text("print('staged-A')\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(repo), check=True, capture_output=True)
            (repo / "app.py").write_text("print('worktree-final')\n", encoding="utf-8")
            ws_idx_a = handoff_workspace.detect_workspace_info(repo, [repo])

            (repo / "app.py").write_text("print('staged-B')\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(repo), check=True, capture_output=True)
            (repo / "app.py").write_text("print('worktree-final')\n", encoding="utf-8")
            ws_idx_b = handoff_workspace.detect_workspace_info(repo, [repo])

            mm_idx = handoff_workspace.compare_workspace(ws_idx_a, ws_idx_b, portable=False)
            self.assertTrue(
                mm_idx,
                f"Expected mismatch when staged index changed with identical working tree: A={ws_idx_a['diff_sha256']} B={ws_idx_b['diff_sha256']}",
            )

            # Reset clean
            subprocess.run(["git", "reset", "--hard", "HEAD"], cwd=str(repo), check=True, capture_output=True)

            # 2. Equal-length overwrite of 1,048,577-byte untracked file MUST produce mismatch!
            big_file = repo / "big_untracked.bin"
            big_file.write_bytes(b"A" * 1_048_577)
            ws_big_a = handoff_workspace.detect_workspace_info(repo, [repo])

            big_file.write_bytes(b"B" * 1_048_577)
            ws_big_b = handoff_workspace.detect_workspace_info(repo, [repo])

            mm_big = handoff_workspace.compare_workspace(ws_big_a, ws_big_b, portable=False)
            self.assertTrue(
                mm_big,
                "Equal-length overwrite of 1,048,577-byte untracked file must be detected",
            )
            big_file.unlink()

            # 3. Incomplete untracked scan (exceeding MAX_UNTRACKED_FILES_HASHED) MUST NOT unconditionally declare parity
            with mock.patch.object(handoff_workspace, "MAX_UNTRACKED_FILES_HASHED", 2):
                for i in range(4):
                    (repo / f"u_{i}.txt").write_text(f"v{i}\n", encoding="utf-8")
                ws_inc_1 = handoff_workspace.detect_workspace_info(repo, [repo])
                ws_inc_2 = handoff_workspace.detect_workspace_info(repo, [repo])
                self.assertTrue(ws_inc_1.get("coverage_incomplete"))
                mm_inc = handoff_workspace.compare_workspace(ws_inc_1, ws_inc_2, portable=False)
                self.assertTrue(
                    any("incomplete" in m.lower() for m in mm_inc),
                    f"Incomplete workspace scan must not silently match: {mm_inc}",
                )

    def test_11_hook_detects_same_name_equal_length_transcript_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tr = root / "transcript.jsonl"
            line_a = json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 110000,
                    "cache_read_tokens": 0,
                    "output_tokens": 0,
                }
            ) + "\n"
            line_b = json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 460000,
                    "cache_read_tokens": 0,
                    "output_tokens": 0,
                }
            ) + "\n"
            self.assertEqual(len(line_a.encode("utf-8")), len(line_b.encode("utf-8")))

            tr.write_text(line_a, encoding="utf-8")
            state = context_health._default_state("2026-12-12T00:00:00Z")
            caught_1, _ = context_health._tail_transcript(tr, state)
            self.assertTrue(caught_1)
            self.assertEqual(state["last_context_tokens"], 110000)

            # Atomic replace with new inode of exact same byte length
            tr_new = root / "transcript.jsonl.new"
            tr_new.write_text(line_b, encoding="utf-8")
            tr_new.replace(tr)

            caught_2, _ = context_health._tail_transcript(tr, state)
            self.assertTrue(caught_2)
            self.assertEqual(
                state["last_context_tokens"],
                460000,
                "Equal-length replacement of transcript must trigger rescan",
            )

            # In-place equal-length overwrite (same inode!)
            line_c = line_b.replace("460000", "320000")
            self.assertEqual(len(line_c.encode("utf-8")), len(line_b.encode("utf-8")))
            with open(tr, "r+b") as fh:
                fh.seek(0)
                fh.write(line_c.encode("utf-8"))
                fh.flush()

            caught_3, _ = context_health._tail_transcript(tr, state)
            self.assertTrue(caught_3)
            self.assertEqual(
                state["last_context_tokens"],
                320000,
                "In-place equal-length overwrite of transcript must trigger rescan",
            )

    def test_12_running_to_failed_generic_tool_steps_record_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tr = Path(tmp) / "transcript.jsonl"
            events: list[dict[str, object]] = []
            step_idx = 1
            for _ in range(4):
                events.append(
                    {
                        "step_index": step_idx,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 50_000,
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}],
                    }
                )
                step_idx += 1
                events.append(
                    {
                        "step_index": step_idx,
                        "type": "GENERIC",
                        "status": "RUNNING",
                        "content": "",
                    }
                )
                events.append(
                    {
                        "step_index": step_idx,
                        "type": "GENERIC",
                        "status": "FAILED",
                        "content": "Command exited with code 1",
                    }
                )
                step_idx += 1

            tr.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
            state = context_health._default_state("2026-12-12T00:00:00Z")
            context_health._tail_transcript(tr, state)
            self.assertEqual(
                state["recent_tool_outcomes"],
                [1, 1, 1, 1],
                f"RUNNING->FAILED transitions must record 4 failures, got {state['recent_tool_outcomes']}",
            )
            self.assertEqual(state["consecutive_tool_failures"], 4)

    def test_13_await_handshake_zero_budget_skips_rpc_and_clamps_http_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            rpc_calls: list[float | None] = []

            class _SlowClient(conversation_bridge.ConversationClient):
                def __init__(self) -> None:
                    super().__init__(address="http://127.0.0.1:9999", csrf_token="t", timeout=15.0)

                def get_conversation(
                    self,
                    conversation_id: str,
                    *,
                    timeout_sec: float | None = None,
                ) -> dict[str, object]:
                    del conversation_id
                    rpc_calls.append(timeout_sec)
                    time.sleep(0.2)
                    return {"id": "dest-slow", "state": {"runState": "RUN_STATE_RUNNING"}}

            client = _SlowClient()
            t0 = time.monotonic()
            res_zero = conversation_bridge.await_handshake(
                client,
                handoff_id="hoff-zero-budget",
                destination_id="dest-slow",
                data_dir=data_dir,
                app_data_dir=app_dir,
                timeout_sec=0.0,
                poll_interval=0.05,
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(res_zero["status"], "timeout")
            self.assertEqual(rpc_calls, [], "Zero timeout budget must NOT invoke synchronous RPC")
            self.assertLess(elapsed, 0.15)

            # With small positive budget (0.3s), timeout_sec passed to get_conversation MUST be clamped <= remaining
            res_small = conversation_bridge.await_handshake(
                client,
                handoff_id="hoff-small-budget",
                destination_id="dest-slow",
                data_dir=data_dir,
                app_data_dir=app_dir,
                timeout_sec=0.25,
                poll_interval=0.05,
            )
            self.assertEqual(res_small["status"], "timeout")
            self.assertTrue(rpc_calls, "Expected at least one RPC call with positive budget")
            self.assertIsNotNone(rpc_calls[0])
            self.assertLessEqual(float(rpc_calls[0] or 999.0), 0.25)


if __name__ == "__main__":
    unittest.main()
