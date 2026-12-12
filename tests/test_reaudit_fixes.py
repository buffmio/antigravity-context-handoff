"""Deterministic regression tests for re-audit findings (#1-#6, #8, #11, #13, #14)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
        "ANTIGRAVITY_LS_ADDRESS": None,
        "ANTIGRAVITY_CSRF_TOKEN": None,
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
    subprocess.run(["git", "commit", "-m", "commit A"], cwd=str(repo), check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _git_head(repo: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _make_valid_packet(
    *,
    handoff_id: str,
    chain_id: str = "chain-reaudit",
    source_id: str = "src-a",
    project_id: str = "proj-reaudit",
    archival: str = "not-authorized",
    cwd: str = "/tmp/repo",
    branch_head: str = "main @ abc1234",
    working_state: str = "clean",
    extra_goal: str = "",
) -> str:
    return f"""# Context Handoff Packet

- Created: 2026-12-12T00:00:00Z
- Handoff ID: {handoff_id}
- Chain ID: {chain_id}
- Source conversation: {source_id}
- Source project: {project_id}

## Goal & Acceptance Criteria
Verify re-audit fix for {handoff_id} {extra_goal}.

## Communication Preferences
- Reply language: English
- Locale or time zone: UTC

## Constraints
- Pure stdlib, strict fail-closed validation.

## Workspace
- Path: {cwd}
- Kind: primary git checkout
- Compatibility: compatible
- Repo: repo
- Branch & HEAD: {branch_head}
- Working state: {working_state}

## Verified
- VERIFIED — baseline checks executed on current checkout.

## Unverified & Open
- UNVERIFIED — destination handshake pending.

## Discarded Approaches
- None so far.

## Next Action & Sentinel
- Run confirm with [--permissions-verified] after checking git status.

## Handoff State
- Source archival: {archival}
- Trigger & usage: requested; savings_percent=null
"""


class _FakeConvClient:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.archived: list[str] = []
        self.convs: dict[str, dict[str, Any]] = {}
        self.last_list_truncated = False
        self.on_create: Any = None
        self.on_archive: Any = None

    def create_conversation(
        self,
        *,
        title: str,
        prompt_text: str,
        project_id: str | None = None,
        environment_id: str | None = None,
        tags: list[str] | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        del prompt_text, environment_id
        cid = f"dest-{len(self.created) + 1}"
        rec = {
            "id": cid,
            "annotations": {"title": title, "pinned": False, "archived": False},
            "metadata": {"projectId": project_id or ""},
            "tags": list(tags or []),
            "model": model,
            "state": {"runState": "RUN_STATE_IDLE"},
        }
        self.created.append(rec)
        self.convs[cid] = rec
        if self.on_create is not None:
            return self.on_create(rec)
        return rec

    def list_conversations(
        self,
        *,
        project_id: str | None = None,
        include_archived: bool = False,
        page_size: int = 50,
        max_pages: int = 10,
    ) -> list[dict[str, Any]]:
        del project_id, include_archived, page_size, max_pages
        return list(self.convs.values())

    def get_conversation(self, conversation_id: str, *, timeout_sec: float | None = None) -> dict[str, Any]:
        del timeout_sec
        if conversation_id not in self.convs:
            self.convs[conversation_id] = {
                "id": conversation_id,
                "annotations": {"title": "Source", "pinned": False, "archived": False},
                "metadata": {"projectId": "proj-reaudit"},
                "state": {"runState": "RUN_STATE_IDLE"},
            }
        return self.convs[conversation_id]

    def archive_conversation(
        self,
        conversation_id: str,
        *,
        preserve_annotations: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del preserve_annotations
        if self.on_archive is not None:
            self.on_archive(conversation_id)
        self.archived.append(conversation_id)
        rec = self.get_conversation(conversation_id)
        rec["annotations"]["archived"] = True
        return rec


class TestP1ReauditFixes(unittest.TestCase):
    def test_02a_dispatch_never_overwrites_symlink_backup_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            head = _init_git_repo(repo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            note = root / "personal_note.txt"
            note.write_text("DO NOT OVERWRITE MY NOTE\n", encoding="utf-8")

            backups_dir = data_dir / "backups"
            backups_dir.mkdir(parents=True, exist_ok=True)
            symlink_backup = backups_dir / "hoff-r2-sym.md"
            symlink_backup.symlink_to(note)

            pkt_file = root / "input_packet.md"
            pkt_file.write_text(
                _make_valid_packet(
                    handoff_id="hoff-r2-sym",
                    cwd=str(repo),
                    branch_head=f"main @ {head}",
                ),
                encoding="utf-8",
            )

            fake_client = _FakeConvClient()

            def _mat(rec: dict[str, Any]) -> dict[str, Any]:
                tr = app_dir / "brain" / str(rec["id"]) / ".system_generated" / "logs" / "transcript.jsonl"
                tr.parent.mkdir(parents=True, exist_ok=True)
                tr.write_text('{"type":"USER_INPUT"}\n', encoding="utf-8")
                return rec

            fake_client.on_create = _mat
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=fake_client):
                c_d, o_d, e_d = _run_cli(
                    [
                        "dispatch",
                        str(pkt_file),
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(
                note.read_text(encoding="utf-8"),
                "DO NOT OVERWRITE MY NOTE\n",
                f"Symlink target note was overwritten! rc={c_d} out={o_d} err={e_d}",
            )
            self.assertTrue(symlink_backup.is_symlink(), "Existing symlink must not be replaced")
            if c_d == 0:
                st = handoff_core.read_json_safe(handoff_core.handoff_state_path(data_dir, "hoff-r2-sym"))
                bp = Path(st["backup_packet_path"])
                self.assertNotEqual(bp.resolve(), note.resolve())
                self.assertFalse(bp.is_symlink())
                self.assertTrue(bp.is_file())

    def test_02b_concurrent_conflicting_dispatch_has_no_disk_side_effect_on_active_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            head = _init_git_repo(repo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            pkt_a = root / "pkt_a.md"
            pkt_b = root / "pkt_b.md"
            text_a = _make_valid_packet(
                handoff_id="hoff-r2-race",
                chain_id="chain-r2",
                source_id="src-r2",
                project_id="proj-r2",
                archival="authorized",
                cwd=str(repo),
                branch_head=f"main @ {head}",
                extra_goal="PAYLOAD_A",
            )
            text_b = _make_valid_packet(
                handoff_id="hoff-r2-race",
                chain_id="chain-r2",
                source_id="src-r2",
                project_id="proj-r2",
                archival="authorized",
                cwd=str(repo),
                branch_head=f"main @ {head}",
                extra_goal="PAYLOAD_B_CONFLICTING",
            )
            pkt_a.write_text(text_a, encoding="utf-8")
            pkt_b.write_text(text_b, encoding="utf-8")

            c_p, _, e_p = _run_cli(
                [
                    "prepare",
                    "--cwd", str(repo),
                    "--workspace-root", str(repo),
                    "--from-file", str(pkt_a),
                    "--archival-authorized",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_p, 0, e_p)
            st_prep = handoff_core.read_json_safe(handoff_core.handoff_state_path(data_dir, "hoff-r2-race"))
            backup_a = Path(st_prep["backup_packet_path"])
            files_before_b = set((data_dir / "backups").iterdir())

            fake_client = _FakeConvClient()
            conflict_result: dict[str, Any] = {}

            def _on_create_inject_b(rec: dict[str, Any]) -> dict[str, Any]:
                # While A holds the dispatch lease inside CreateConversation, B attempts to dispatch
                # the same handoff_id with different packet text.
                c_b, o_b, e_b = _run_cli(
                    [
                        "dispatch",
                        str(pkt_b),
                        "--handoff-id", "hoff-r2-race",
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
                conflict_result["rc"] = c_b
                conflict_result["out"] = o_b
                conflict_result["err"] = e_b
                conflict_result["files_after_b"] = set((data_dir / "backups").iterdir())

                tr = app_dir / "brain" / str(rec["id"]) / ".system_generated" / "logs" / "transcript.jsonl"
                tr.parent.mkdir(parents=True, exist_ok=True)
                tr.write_text('{"type":"USER_INPUT"}\n', encoding="utf-8")
                return rec

            fake_client.on_create = _on_create_inject_b
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=fake_client):
                c_a, o_a, e_a = _run_cli(
                    [
                        "dispatch",
                        "--handoff-id", "hoff-r2-race",
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )

            self.assertEqual(c_a, 0, f"A dispatch failed: out={o_a} err={e_a}")
            self.assertEqual(conflict_result["rc"], 1, f"Conflicting B must fail: {conflict_result}")
            self.assertEqual(
                backup_a.read_text(encoding="utf-8"),
                text_a,
                "Conflicting dispatch B overwrote A's backup on disk!",
            )
            self.assertEqual(
                conflict_result["files_after_b"],
                files_before_b,
                "Conflicting dispatch B must have zero disk side effects in backups/",
            )

            # Confirm and close-source for A must succeed cleanly (no digest mismatch!)
            c_cf, o_cf, e_cf = _run_cli(
                [
                    "confirm",
                    "--handoff-id", "hoff-r2-race",
                    "--cwd", str(repo),
                    "--permissions-verified",
                    "--data-dir", str(data_dir),
                ],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-1"},
            )
            self.assertEqual(c_cf, 0, f"confirm failed: out={o_cf} err={e_cf}")
            with mock.patch.object(handoff_cli, "_optional_client", return_value=fake_client):
                c_cs, o_cs, e_cs = _run_cli(
                    ["close-source", "--handoff-id", "hoff-r2-race", "--data-dir", str(data_dir)]
                )
            self.assertEqual(c_cs, 0, f"close-source failed: out={o_cs} err={e_cs}")
            self.assertEqual(fake_client.archived, ["src-r2"])

    def test_01_prepare_rejects_archival_auth_without_source_id_and_backfill_drops_unbound_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            head = _init_git_repo(repo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            # 1. prepare --archival-authorized without --source-id or env MUST fail
            c_p, o_p, e_p = _run_cli(
                [
                    "prepare",
                    "--cwd", str(repo),
                    "--workspace-root", str(repo),
                    "--handoff-id", "hoff-r1-nosrc",
                    "--archival-authorized",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_p, 1, f"prepare must reject --archival-authorized when source_id is unknown: {o_p}")
            self.assertFalse(handoff_core.handoff_state_path(data_dir, "hoff-r1-nosrc").exists())

            # 2. Even if a pre-existing legacy state file had source_id=None and archival_authorized=True,
            #    backfilling source_id=srcB during dispatch MUST clear the unbound authorization!
            legacy_hid = "hoff-r1-legacy"
            legacy_state_path = handoff_core.handoff_state_path(data_dir, legacy_hid)
            ws_info = handoff_cli.detect_workspace_info(repo, [repo])
            handoff_core.atomic_write_json(
                legacy_state_path,
                {
                    "schema_version": 2,
                    "handoff_id": legacy_hid,
                    "chain_id": "chain-r1",
                    "source_id": None,
                    "project_id": "proj-r1",
                    "backup_packet_path": str(data_dir / "backups" / f"{legacy_hid}.md"),
                    "archival_authorized": True,
                    "lifecycle_state": "PREPARED",
                    "workspace": ws_info,
                    "destination": {},
                    "handshake": {},
                    "closure": {},
                    "created_at": "2026-12-12T00:00:00Z",
                    "updated_at": "2026-12-12T00:00:00Z",
                },
            )
            pkt_src_b = root / "pkt_src_b.md"
            pkt_src_b.write_text(
                _make_valid_packet(
                    handoff_id=legacy_hid,
                    chain_id="chain-r1",
                    source_id="srcB",
                    project_id="proj-r1",
                    archival="not-authorized",
                    cwd=str(repo),
                    branch_head=f"main @ {head}",
                ),
                encoding="utf-8",
            )
            fake_client = _FakeConvClient()

            def _mat(rec: dict[str, Any]) -> dict[str, Any]:
                tr = app_dir / "brain" / str(rec["id"]) / ".system_generated" / "logs" / "transcript.jsonl"
                tr.parent.mkdir(parents=True, exist_ok=True)
                tr.write_text('{"type":"USER_INPUT"}\n', encoding="utf-8")
                return rec

            fake_client.on_create = _mat
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=fake_client):
                c_d, o_d, e_d = _run_cli(
                    [
                        "dispatch",
                        str(pkt_src_b),
                        "--handoff-id", legacy_hid,
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(c_d, 0, f"Backfilling source_id with not-authorized packet should work after clearing unbound auth: {o_d} {e_d}")
            st_after = handoff_core.read_json_safe(legacy_state_path)
            self.assertFalse(
                st_after.get("archival_authorized"),
                "Unbound archival_authorized from source_id=None state MUST be cleared when binding srcB",
            )

            # Confirm as dest-1, then close-source without --authorized MUST make 0 remote archive calls
            self.assertEqual(
                _run_cli(
                    ["confirm", "--handoff-id", legacy_hid, "--cwd", str(repo), "--permissions-verified", "--data-dir", str(data_dir)],
                    env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-1"},
                )[0],
                0,
            )
            with mock.patch.object(handoff_cli, "_optional_client", return_value=fake_client):
                c_cs, o_cs, _ = _run_cli(
                    ["close-source", "--handoff-id", legacy_hid, "--data-dir", str(data_dir)],
                    env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "srcB"},
                )
            self.assertEqual(c_cs, 1, o_cs)
            self.assertEqual(fake_client.archived, [], "srcB must NOT be archived from unbound prior auth")

    def test_03_await_handshake_cannot_verify_prepared_or_prose_only_and_confirm_requires_caller_id(self) -> None:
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
                    "--handoff-id", "hoff-r3",
                    "--chain-id", "chain-r3",
                    "--source-id", "src-r3",
                    "--project-id", "proj-r3",
                    "--archival-authorized",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_p, 0, e_p)

            # Put plain prose HANDOFF VERIFIED in an unrelated conversation's transcript
            other_tx = app_dir / "brain" / "other-conv" / ".system_generated" / "logs" / "transcript.jsonl"
            other_tx.parent.mkdir(parents=True, exist_ok=True)
            other_tx.write_text(
                json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "HANDOFF VERIFIED\n"}) + "\n",
                encoding="utf-8",
            )

            # 1. await-handshake on PREPARED state with explicit --destination-id MUST fail & MUST NOT mutate state
            c_aw, o_aw, _ = _run_cli(
                [
                    "await-handshake",
                    "--handoff-id", "hoff-r3",
                    "--destination-id", "other-conv",
                    "--no-client",
                    "--timeout", "0.2",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_aw, 1, f"await-handshake on PREPARED must not succeed: {o_aw}")
            if o_aw.strip():
                self.assertFalse(json.loads(o_aw).get("verified"))
            st_after_aw = handoff_core.read_json_safe(handoff_core.handoff_state_path(data_dir, "hoff-r3"))
            self.assertEqual(
                st_after_aw["lifecycle_state"],
                "PREPARED",
                "await-handshake must NOT mutate PREPARED transaction into VERIFIED",
            )

            # 2. Normal dispatch MUST still succeed (not blocked by bogus VERIFIED)
            pkt_path = Path(json.loads(o_p)["backup_packet_path"])
            pkt_path.write_text(
                _make_valid_packet(
                    handoff_id="hoff-r3",
                    chain_id="chain-r3",
                    source_id="src-r3",
                    project_id="proj-r3",
                    archival="authorized",
                    cwd=str(repo),
                    branch_head=f"main @ {head}",
                ),
                encoding="utf-8",
            )
            fake_client = _FakeConvClient()

            def _mat(rec: dict[str, Any]) -> dict[str, Any]:
                tr = app_dir / "brain" / str(rec["id"]) / ".system_generated" / "logs" / "transcript.jsonl"
                tr.parent.mkdir(parents=True, exist_ok=True)
                tr.write_text('{"type":"USER_INPUT"}\n', encoding="utf-8")
                return rec

            fake_client.on_create = _mat
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=fake_client):
                c_d, o_d, e_d = _run_cli(
                    [
                        "dispatch",
                        "--handoff-id", "hoff-r3",
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(c_d, 0, f"Dispatch after failed PREPARED await must succeed: {o_d} {e_d}")

            # 3. Prose-only HANDOFF VERIFIED in dest-1 transcript (without confirm tool output) MUST NOT verify!
            dest_tx = app_dir / "brain" / "dest-1" / ".system_generated" / "logs" / "transcript.jsonl"
            dest_tx.write_text(
                json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "HANDOFF VERIFIED\n"}) + "\n",
                encoding="utf-8",
            )
            c_aw2, o_aw2, _ = _run_cli(
                [
                    "await-handshake",
                    "--handoff-id", "hoff-r3",
                    "--no-client",
                    "--timeout", "0.2",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_aw2, 1, f"Prose-only HANDOFF VERIFIED must NOT exit 0: {o_aw2}")
            aw2_obj = json.loads(o_aw2)
            self.assertFalse(aw2_obj.get("verified"))
            self.assertEqual(
                handoff_core.read_json_safe(handoff_core.handoff_state_path(data_dir, "hoff-r3"))["lifecycle_state"],
                "VISIBLE",
                "Prose-only HANDOFF VERIFIED must NOT transition VISIBLE state to VERIFIED",
            )

            # 4. confirm --permissions-verified WITHOUT ANTIGRAVITY_CONVERSATION_ID MUST NOT verify!
            c_noenv, o_noenv, _ = _run_cli(
                [
                    "confirm",
                    "--handoff-id", "hoff-r3",
                    "--cwd", str(repo),
                    "--permissions-verified",
                    "--data-dir", str(data_dir),
                ]
            )
            self.assertEqual(c_noenv, 1, f"confirm without ANTIGRAVITY_CONVERSATION_ID must fail: {o_noenv}")
            st_noenv = handoff_core.read_json_safe(handoff_core.handoff_state_path(data_dir, "hoff-r3"))
            self.assertNotEqual(st_noenv["lifecycle_state"], "VERIFIED")

            # Zero remote archival calls allowed
            with mock.patch.object(handoff_cli, "_optional_client", return_value=fake_client):
                c_cs, _, _ = _run_cli(["close-source", "--handoff-id", "hoff-r3", "--data-dir", str(data_dir)])
            self.assertEqual(c_cs, 1)
            self.assertEqual(fake_client.archived, [])

    def test_04_archival_lease_blocks_concurrent_regression_and_reconciles_confirmed_remote_archive(self) -> None:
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
                    "--handoff-id", "hoff-r4",
                    "--chain-id", "chain-r4",
                    "--source-id", "src-r4",
                    "--project-id", "proj-r4",
                    "--archival-authorized",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_p, 0, e_p)
            Path(json.loads(o_p)["backup_packet_path"]).write_text(
                _make_valid_packet(
                    handoff_id="hoff-r4",
                    chain_id="chain-r4",
                    source_id="src-r4",
                    project_id="proj-r4",
                    archival="authorized",
                    cwd=str(repo),
                    branch_head=f"main @ {head}",
                ),
                encoding="utf-8",
            )
            fake_client = _FakeConvClient()

            def _mat(rec: dict[str, Any]) -> dict[str, Any]:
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
                            "--handoff-id", "hoff-r4",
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
                        "--handoff-id", "hoff-r4",
                        "--cwd", str(repo),
                        "--permissions-verified",
                        "--data-dir", str(data_dir),
                    ],
                    env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-1"},
                )[0],
                0,
            )

            # Inject confirm --status regression AFTER archival lease is acquired, right before remote archive!
            reg_outcome: dict[str, Any] = {}

            def _inject_regression_on_archive(conv_id: str) -> None:
                del conv_id
                c_reg, o_reg, e_reg = _run_cli(
                    [
                        "confirm",
                        "--handoff-id", "hoff-r4",
                        "--cwd", str(repo),
                        "--status", "regression",
                        "--reason", "concurrent regression during archival execution",
                        "--data-dir", str(data_dir),
                    ],
                    env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "dest-1"},
                )
                reg_outcome["rc"] = c_reg
                reg_outcome["out"] = o_reg
                reg_outcome["err"] = e_reg

            fake_client.on_archive = _inject_regression_on_archive
            with mock.patch.object(handoff_cli, "_optional_client", return_value=fake_client):
                c_cs, o_cs, e_cs = _run_cli(
                    ["close-source", "--handoff-id", "hoff-r4", "--data-dir", str(data_dir)]
                )

            # Mutual exclusion: regression MUST NOT overwrite state to BLOCKED while archival lease is active!
            self.assertEqual(reg_outcome["rc"], 1)
            self.assertIn("archival", (reg_outcome["err"] + reg_outcome["out"]).lower())
            self.assertEqual(c_cs, 0, f"close-source must complete ARCHIVED without split-brain: out={o_cs} err={e_cs}")
            st_final = handoff_core.read_json_safe(handoff_core.handoff_state_path(data_dir, "hoff-r4"))
            self.assertEqual(st_final["lifecycle_state"], "ARCHIVED")
            self.assertTrue(st_final["closure"]["archived_confirmed"])

            # Reconciliation path: if lease expired and state drifted to BLOCKED while remote archive succeeded,
            # close-source must persist remote_archived_confirmed=True instead of silently discarding remote truth.
            sp_rec = handoff_core.handoff_state_path(data_dir, "hoff-r4-reconcile")
            pkt_rec = data_dir / "backups" / "hoff-r4-reconcile.md"
            pkt_rec.write_text(
                _make_valid_packet(
                    handoff_id="hoff-r4-reconcile",
                    chain_id="chain-r4",
                    source_id="src-r4-rec",
                    project_id="proj-r4",
                    archival="authorized",
                    cwd=str(repo),
                    branch_head=f"main @ {head}",
                ),
                encoding="utf-8",
            )
            handoff_state.init_prepared_state(
                sp_rec,
                handoff_id="hoff-r4-reconcile",
                chain_id="chain-r4",
                source_id="src-r4-rec",
                project_id="proj-r4",
                backup_packet_path=str(pkt_rec),
                archival_authorized=True,
                workspace=handoff_cli.detect_workspace_info(repo, [repo]),
            )
            handoff_state.record_dispatched(
                sp_rec,
                destination_id="dest-rec-1",
                title="Handoff: rec",
                model=None,
                archival_authorized=True,
                workspace=handoff_cli.detect_workspace_info(repo, [repo]),
                backup_packet_path=str(pkt_rec),
                source_id="src-r4-rec",
                project_id="proj-r4",
                chain_id="chain-r4",
                handoff_id="hoff-r4-reconcile",
                dispatched_packet_sha256=handoff_core.sha256_text(pkt_rec.read_text(encoding="utf-8")),
            )
            handoff_state.record_visibility(
                sp_rec, visibility_verified=True, transcript_path=str(app_dir / "tx.jsonl"), blockers=[]
            )
            handoff_state.record_handshake(
                sp_rec, status="verified", permissions_verified=True, source="confirm", expected_destination_id="dest-rec-1"
            )
            rec_client = _FakeConvClient()

            def _expire_and_block_on_archive(conv_id: str) -> None:
                del conv_id
                st_cur = handoff_core.read_json_safe(sp_rec)
                st_cur["archival_lease"]["expires_at"] = "2020-01-01T00:00:00Z"
                handoff_core.atomic_write_json(sp_rec, st_cur)
                handoff_state.record_handshake(
                    sp_rec, status="regression", permissions_verified=False, source="confirm", mismatches=["late"]
                )

            rec_client.on_archive = _expire_and_block_on_archive
            with mock.patch.object(handoff_cli, "_optional_client", return_value=rec_client):
                c_rec, o_rec, _ = _run_cli(
                    ["close-source", "--handoff-id", "hoff-r4-reconcile", "--data-dir", str(data_dir)]
                )
            self.assertEqual(c_rec, 1)
            rec_out = json.loads(o_rec)
            self.assertTrue(rec_out.get("remote_archived_confirmed"))
            st_rec_after = handoff_core.read_json_safe(sp_rec)
            self.assertTrue(st_rec_after["closure"].get("remote_archived_confirmed"))

    def test_05_prepare_from_file_rejects_stale_workspace_commit_in_packet_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            head_a = _init_git_repo(repo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            # Generate packet for commit A
            pkt_a = root / "pkt_commit_a.md"
            pkt_a.write_text(
                _make_valid_packet(
                    handoff_id="hoff-r5-stale",
                    cwd=str(repo),
                    branch_head=f"main @ {head_a}",
                ),
                encoding="utf-8",
            )

            # Advance repo to commit B BEFORE prepare --from-file
            (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "commit B"], cwd=str(repo), check=True, capture_output=True)
            head_b = _git_head(repo)
            self.assertNotEqual(head_a, head_b)

            c_p, o_p, e_p = _run_cli(
                [
                    "prepare",
                    "--cwd", str(repo),
                    "--workspace-root", str(repo),
                    "--from-file", str(pkt_a),
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(
                c_p,
                1,
                f"prepare --from-file MUST reject packet whose Branch & HEAD ({head_a}) differs from live HEAD ({head_b}): out={o_p}",
            )
            self.assertFalse(handoff_core.handoff_state_path(data_dir, "hoff-r5-stale").exists())
            self.assertIn("workspace", (e_p + o_p).lower())

            # Packet with unparseable/unverifiable Branch & HEAD on a git repo must also be rejected
            pkt_vague = root / "pkt_vague.md"
            pkt_vague.write_text(
                _make_valid_packet(
                    handoff_id="hoff-r5-vague",
                    cwd=str(repo),
                    branch_head="some-legacy-description-without-sha",
                ),
                encoding="utf-8",
            )
            c_v, o_v, _ = _run_cli(
                [
                    "prepare",
                    "--cwd", str(repo),
                    "--workspace-root", str(repo),
                    "--from-file", str(pkt_vague),
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_v, 1, f"Unverifiable Branch & HEAD must be rejected on git repo: {o_v}")

    def test_06_uncertain_reconcile_rejects_other_tag_truncated_list_and_title_only_match(self) -> None:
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
                    "--handoff-id", "hoff-r6",
                    "--chain-id", "chain-r6",
                    "--source-id", "src-r6",
                    "--project-id", "proj-r6",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_p, 0, e_p)
            pkt_path = Path(json.loads(o_p)["backup_packet_path"])
            pkt_path.write_text(
                _make_valid_packet(
                    handoff_id="hoff-r6",
                    chain_id="chain-r6",
                    source_id="src-r6",
                    project_id="proj-r6",
                    cwd=str(repo),
                    branch_head=f"main @ {head}",
                ),
                encoding="utf-8",
            )

            # 1. Trigger uncertain CreateConversation outcome
            drop_client = _FakeConvClient()

            def _drop(rec: dict[str, Any]) -> dict[str, Any]:
                del rec
                err = conversation_bridge.ConversationServiceError("CreateConversation transport error: timed out")
                err.uncertain = True
                raise err

            drop_client.on_create = _drop
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=drop_client):
                c_d1, _, _ = _run_cli(
                    [
                        "dispatch",
                        "--handoff-id", "hoff-r6",
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(c_d1, 1)
            expected_title = handoff_core.read_json_safe(
                handoff_core.handoff_state_path(data_dir, "hoff-r6")
            )["dispatch_uncertain"]["title"]

            # Prepare transcript for bogus old conversation so visibility would have passed if wrongly bound
            tr_old = app_dir / "brain" / "old-conv-other" / ".system_generated" / "logs" / "transcript.jsonl"
            tr_old.parent.mkdir(parents=True, exist_ok=True)
            tr_old.write_text('{"type":"USER_INPUT"}\n', encoding="utf-8")

            # 2a. Conflicting tag handoff:other + truncated list MUST stay BLOCKED / dispatch_uncertain
            client_other = _FakeConvClient()
            client_other.last_list_truncated = True
            client_other.convs["old-conv-other"] = {
                "id": "old-conv-other",
                "annotations": {"title": expected_title, "pinned": False, "archived": False},
                "metadata": {"projectId": "proj-r6"},
                "tags": ["context-handoff", "handoff:other"],
            }
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=client_other):
                c_r1, o_r1, _ = _run_cli(
                    [
                        "dispatch",
                        "--handoff-id", "hoff-r6",
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(c_r1, 1, f"Must NOT bind conversation with handoff:other tag: {o_r1}")
            self.assertEqual(json.loads(o_r1)["block_reason"], "dispatch_uncertain")

            # 2b. Title-only match (no handoff:hoff-r6 tag) even when NOT truncated MUST stay uncertain
            client_title_only = _FakeConvClient()
            client_title_only.last_list_truncated = False
            client_title_only.convs["old-conv-other"] = {
                "id": "old-conv-other",
                "annotations": {"title": expected_title, "pinned": False, "archived": False},
                "metadata": {"projectId": "proj-r6"},
                "tags": ["context-handoff"],
            }
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=client_title_only):
                c_r2, o_r2, _ = _run_cli(
                    [
                        "dispatch",
                        "--handoff-id", "hoff-r6",
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(c_r2, 1, f"Must NOT bind title-only match without exact handoff tag: {o_r2}")
            self.assertEqual(json.loads(o_r2)["block_reason"], "dispatch_uncertain")

            # 2c. Exact tag match with truncated list MUST STILL stay uncertain (could be duplicates on unread pages)
            client_trunc_exact = _FakeConvClient()
            client_trunc_exact.last_list_truncated = True
            client_trunc_exact.convs["old-conv-other"] = {
                "id": "old-conv-other",
                "annotations": {"title": expected_title, "pinned": False, "archived": False},
                "metadata": {"projectId": "proj-r6"},
                "tags": ["context-handoff", "handoff:hoff-r6"],
            }
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=client_trunc_exact):
                c_r3, o_r3, _ = _run_cli(
                    [
                        "dispatch",
                        "--handoff-id", "hoff-r6",
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(c_r3, 1, f"Truncated list must NOT auto-bind even with tag match: {o_r3}")
            self.assertEqual(json.loads(o_r3)["block_reason"], "dispatch_uncertain")

    def test_08_prune_preserves_active_tmp_suffix_backup_and_only_cleans_managed_dot_tmp(self) -> None:
        now = datetime.now(timezone.utc)
        old_dt = now - timedelta(days=45)
        old_iso = handoff_core.format_utc_z(old_dt)
        old_ts = old_dt.timestamp()

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            handoffs_dir = data_dir / "handoffs"
            backups_dir = data_dir / "backups"
            handoffs_dir.mkdir(parents=True)
            backups_dir.mkdir(parents=True)

            active_md = backups_dir / "active.md"
            active_tmp = backups_dir / "active.tmp"
            user_tmp = backups_dir / "custom_unmanaged.tmp"
            managed_orphan_tmp = backups_dir / ".hoff-old.md.abcd1234.tmp"

            for f in (active_md, active_tmp, user_tmp, managed_orphan_tmp):
                f.write_text("# Context Handoff Packet\n- Created: 2026-01-01T00:00:00Z\n- Handoff ID: h1\n- Chain ID: c1\n", encoding="utf-8")
                os.utime(f, (old_ts, old_ts))

            for hid, bp in (("hoff-active-md", active_md), ("hoff-active-tmp", active_tmp)):
                sp = handoffs_dir / f"{hid}.json"
                handoff_core.atomic_write_json(
                    sp,
                    {
                        "schema_version": 2,
                        "handoff_id": hid,
                        "lifecycle_state": "VERIFIED",
                        "backup_packet_path": str(bp),
                        "created_at": old_iso,
                        "updated_at": old_iso,
                    },
                )
                os.utime(sp, (old_ts, old_ts))

            context_health._prune_stale_handoffs(data_dir, now, 30)

            self.assertTrue(active_md.exists(), "Active .md backup must be preserved")
            self.assertTrue(active_tmp.exists(), "Active .tmp backup explicitly referenced by VERIFIED record must be preserved")
            self.assertTrue(user_tmp.exists(), "Non-managed custom .tmp file must not be blindly deleted")
            self.assertFalse(managed_orphan_tmp.exists(), "Stale managed dot-prefixed .tmp file should be pruned")


class TestP2ReauditFixes(unittest.TestCase):
    def test_11_hook_detects_inplace_equal_length_edit_with_identical_trailing_256_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tr = Path(tmp) / "transcript.jsonl"
            filler = "x" * 320
            line_a = json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 110000,
                    "cache_read_tokens": 0,
                    "output_tokens": 0,
                    "content": filler,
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
                    "content": filler,
                }
            ) + "\n"
            self.assertEqual(len(line_a.encode("utf-8")), len(line_b.encode("utf-8")))
            self.assertEqual(line_a.encode("utf-8")[-256:], line_b.encode("utf-8")[-256:])

            tr.write_text(line_a, encoding="utf-8")
            state = context_health._default_state("2026-12-12T00:00:00Z")
            caught_1, _ = context_health._tail_transcript(tr, state)
            self.assertTrue(caught_1)
            self.assertEqual(state["last_context_tokens"], 110000)

            # In-place equal-length overwrite preserving inode AND trailing 256 bytes,
            # while bumping mtime by 1s (and also verify head change even with same mtime).
            st_before = tr.stat()
            with open(tr, "r+b") as fh:
                fh.seek(0)
                fh.write(line_b.encode("utf-8"))
                fh.flush()
            os.utime(tr, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 1_000_000_000))

            caught_2, _ = context_health._tail_transcript(tr, state)
            self.assertTrue(caught_2)
            self.assertEqual(
                state["last_context_tokens"],
                460000,
                "In-place equal-length edit with identical trailing 256 bytes must trigger rescan",
            )

    def test_13_await_handshake_does_not_inflate_10ms_budget_to_50ms(self) -> None:
        class _SlowHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                time.sleep(0.25)
                body = json.dumps({"conversation": {"id": "dest-slow", "state": {"runState": "RUN_STATE_RUNNING"}}}).encode("utf-8")
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

        server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = server.server_address
            client = conversation_bridge.ConversationClient(
                address=f"http://{host}:{port}",
                csrf_token="tok-13",
                timeout=5.0,
            )
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                t0 = time.monotonic()
                res = conversation_bridge.await_handshake(
                    client,
                    handoff_id="hoff-r13",
                    destination_id="dest-slow",
                    data_dir=root / "plugin_data",
                    app_data_dir=root / "app_data",
                    timeout_sec=0.01,
                    poll_interval=0.05,
                )
                elapsed = time.monotonic() - t0
                self.assertEqual(res["status"], "timeout")
                self.assertLess(
                    elapsed,
                    0.04,
                    f"10ms remaining budget must NOT be inflated to 50ms! elapsed={elapsed:.4f}s",
                )

                # Direct _call with <=0 timeout_sec must fail immediately without blocking
                t1 = time.monotonic()
                with self.assertRaises(conversation_bridge.ConversationServiceError):
                    client.get_conversation("dest-slow", timeout_sec=0.0)
                self.assertLess(time.monotonic() - t1, 0.02)
        finally:
            server.shutdown()
            server.server_close()

    def test_14_handoffs_prune_advances_past_250_active_pairs_and_cleans_tail_and_orphan_backups(self) -> None:
        now = datetime.now(timezone.utc)
        old_dt = now - timedelta(days=45)
        old_iso = handoff_core.format_utc_z(old_dt)
        old_ts = old_dt.timestamp()
        fresh_iso = handoff_core.format_utc_z(now - timedelta(days=1))

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            handoffs_dir = data_dir / "handoffs"
            backups_dir = data_dir / "backups"
            handoffs_dir.mkdir(parents=True)
            backups_dir.mkdir(parents=True)

            # 250 active .json + 250 .json.lock = 500 entries before tail expired records
            for i in range(250):
                hid = f"a-{i:04d}"
                sp = handoffs_dir / f"{hid}.json"
                bp = backups_dir / f"{hid}.md"
                bp.write_text(f"# Context Handoff Packet\n- Created: {fresh_iso}\n- Handoff ID: {hid}\n- Chain ID: c\n", encoding="utf-8")
                handoff_core.atomic_write_json(
                    sp,
                    {
                        "schema_version": 2,
                        "handoff_id": hid,
                        "lifecycle_state": "VERIFIED",
                        "backup_packet_path": str(bp),
                        "created_at": fresh_iso,
                        "updated_at": fresh_iso,
                    },
                )
                (handoffs_dir / f"{hid}.json.lock").write_text("", encoding="utf-8")

            # Tail expired ARCHIVED records + expired orphan backup
            tail_records: list[Path] = []
            for j in range(3):
                hid = f"z-expired-{j:02d}"
                sp = handoffs_dir / f"{hid}.json"
                handoff_core.atomic_write_json(
                    sp,
                    {
                        "schema_version": 2,
                        "handoff_id": hid,
                        "lifecycle_state": "ARCHIVED",
                        "backup_packet_path": None,
                        "created_at": old_iso,
                        "updated_at": old_iso,
                    },
                )
                os.utime(sp, (old_ts, old_ts))
                tail_records.append(sp)

            orphan_bp = backups_dir / "z-orphan-old.md"
            orphan_bp.write_text(
                f"# Context Handoff Packet\n- Created: {old_iso}\n- Handoff ID: z-orphan-old\n- Chain ID: c\n",
                encoding="utf-8",
            )
            os.utime(orphan_bp, (old_ts, old_ts))

            for _ in range(5):
                context_health._prune_stale_handoffs(data_dir, now, 30)

            for sp in tail_records:
                self.assertFalse(sp.exists(), f"Tail expired handoff {sp.name} starved after 5 prune calls")
            self.assertFalse(orphan_bp.exists(), "Orphan backup stage failed to progress with 250 active pairs")

            # Also verify >MAX_PRUNE_SCAN_ENTRIES .json records: cursor rotates to prune tail records
            # while conservatively skipping backup deletion until a complete reference scan succeeds.
            d2 = Path(tmp) / "plugin_data_over_cap"
            h2 = d2 / "handoffs"
            b2 = d2 / "backups"
            h2.mkdir(parents=True)
            b2.mkdir(parents=True)
            active_tail_bp = b2 / "m-active-ref.md"
            active_tail_bp.write_text(
                f"# Context Handoff Packet\n- Created: {old_iso}\n- Handoff ID: m-active-ref\n- Chain ID: c\n",
                encoding="utf-8",
            )
            os.utime(active_tail_bp, (old_ts, old_ts))
            for i in range(12):
                hid = f"a-{i:02d}"
                sp = h2 / f"{hid}.json"
                handoff_core.atomic_write_json(
                    sp,
                    {
                        "schema_version": 2,
                        "handoff_id": hid,
                        "lifecycle_state": "VERIFIED",
                        "backup_packet_path": str(active_tail_bp) if i == 11 else None,
                        "created_at": fresh_iso,
                        "updated_at": fresh_iso,
                    },
                )
            z_tail = h2 / "z-tail-exp.json"
            handoff_core.atomic_write_json(
                z_tail,
                {
                    "schema_version": 2,
                    "handoff_id": "z-tail-exp",
                    "lifecycle_state": "ARCHIVED",
                    "backup_packet_path": None,
                    "created_at": old_iso,
                    "updated_at": old_iso,
                },
            )
            os.utime(z_tail, (old_ts, old_ts))

            with mock.patch.object(context_health, "MAX_PRUNE_SCAN_ENTRIES", 5):
                for _ in range(4):
                    context_health._prune_stale_handoffs(d2, now, 30)

            self.assertFalse(z_tail.exists(), "Tail expired record must be pruned via cursor rotation even when >MAX_PRUNE_SCAN_ENTRIES")
            self.assertTrue(
                active_tail_bp.exists(),
                "Backup referenced by record outside incomplete scan window MUST NOT be deleted",
            )


if __name__ == "__main__":
    unittest.main()
