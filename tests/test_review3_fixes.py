"""Deterministic regression tests for round-3 review findings (#1, #3, #4, #5, #6, #8, #11, #13, #14)."""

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
        ["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True
    ).stdout.strip()


def _make_valid_packet(
    *,
    handoff_id: str,
    chain_id: str = "chain-r3",
    source_id: str = "src-a",
    project_id: str = "proj-r3",
    archival: str = "not-authorized",
    cwd: str = "/tmp/repo",
    branch_head: str = "main @ abc1234",
    working_state: str = "clean",
    kind: str = "primary git checkout",
    compat: str = "compatible",
    extra_ws: str = "",
) -> str:
    ws_extra = f"\n{extra_ws}" if extra_ws else ""
    return f"""# Context Handoff Packet

- Created: 2026-12-12T00:00:00Z
- Handoff ID: {handoff_id}
- Chain ID: {chain_id}
- Source conversation: {source_id}
- Source project: {project_id}

## Goal & Acceptance Criteria
Verify round-3 review fix for {handoff_id}.

## Communication Preferences
- Reply language: English
- Locale or time zone: UTC

## Constraints
- Pure stdlib, strict fail-closed validation.

## Workspace
- Path: {cwd}
- Kind: {kind}
- Compatibility: {compat}
- Repo: repo
- Branch & HEAD: {branch_head}
- Working state: {working_state}{ws_extra}

## Verified
- VERIFIED — baseline checks executed.

## Unverified & Open
- UNVERIFIED — pending destination handshake.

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
        self.on_get: Any = None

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

    def list_conversations(self, **kwargs: Any) -> list[dict[str, Any]]:
        del kwargs
        return list(self.convs.values())

    def get_conversation(self, conversation_id: str, *, timeout_sec: float | None = None) -> dict[str, Any]:
        del timeout_sec
        if self.on_get is not None:
            override = self.on_get(conversation_id)
            if override is not None:
                return override
        if conversation_id not in self.convs:
            self.convs[conversation_id] = {
                "id": conversation_id,
                "annotations": {"title": "Source", "pinned": False, "archived": False},
                "metadata": {"projectId": "proj-r3"},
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
        self.archived.append(conversation_id)
        rec = self.get_conversation(conversation_id)
        rec["annotations"]["archived"] = True
        if self.on_archive is not None:
            self.on_archive(conversation_id)
        return rec


class TestReview3Fixes(unittest.TestCase):
    def test_01_dispatch_rejects_stale_packet_and_subrepo_branch_and_dirty_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            head_a = _init_git_repo(repo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            pkt_a = root / "pkt_a.md"
            pkt_a.write_text(
                _make_valid_packet(
                    handoff_id="hoff-r3-stale1",
                    cwd=str(repo),
                    branch_head=f"main @ {head_a}",
                ),
                encoding="utf-8",
            )

            # Advance repo to commit B
            (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "commit B"], cwd=str(repo), check=True, capture_output=True)

            # 1a. Direct dispatch --packet pkt_a on commit B MUST fail with 0 CreateConversation calls
            fake_client = _FakeConvClient()
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=fake_client):
                c_d1, o_d1, e_d1 = _run_cli(
                    [
                        "dispatch",
                        "--packet", str(pkt_a),
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(c_d1, 1, f"Direct dispatch must reject stale packet A on commit B: {o_d1}")
            self.assertEqual(fake_client.created, [])
            self.assertIn("head", (e_d1 + o_d1).lower())

            # 1b. Prepare on B then dispatch with stale pkt_a for same handoff_id MUST also fail
            pkt_a2 = root / "pkt_a2.md"
            pkt_a2.write_text(
                _make_valid_packet(
                    handoff_id="hoff-r3-stale2",
                    cwd=str(repo),
                    branch_head=f"main @ {head_a}",
                ),
                encoding="utf-8",
            )
            c_p2, _, e_p2 = _run_cli(
                [
                    "prepare",
                    "--handoff-id", "hoff-r3-stale2",
                    "--chain-id", "chain-r3",
                    "--source-id", "src-a",
                    "--project-id", "proj-r3",
                    "--cwd", str(repo),
                    "--workspace-root", str(repo),
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_p2, 0, e_p2)
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=fake_client):
                c_d2, o_d2, _ = _run_cli(
                    [
                        "dispatch",
                        str(pkt_a2),
                        "--handoff-id", "hoff-r3-stale2",
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
            self.assertEqual(c_d2, 1, f"Dispatch with replacement stale packet A must fail: {o_d2}")
            self.assertEqual(fake_client.created, [])

            # 1c. Tracked subrepo branch switch (main -> next at SAME commit) MUST be rejected!
            ws_parent = root / "ws_parent"
            ws_parent.mkdir()
            subrepo = ws_parent / "sub"
            sub_head = _init_git_repo(subrepo)
            pkt_sub = root / "pkt_sub.md"
            pkt_sub.write_text(
                _make_valid_packet(
                    handoff_id="hoff-r3-sub-br",
                    cwd=str(ws_parent),
                    kind="projectless directory",
                    compat="portable-projectless",
                    branch_head=f"projectless directory @ {ws_parent}",
                    working_state="projectless directory (no git repository)",
                    extra_ws=f"- Tracked subrepos: {subrepo} (main @ {sub_head[:7]}, clean)",
                ),
                encoding="utf-8",
            )
            subprocess.run(["git", "checkout", "-b", "next"], cwd=str(subrepo), check=True, capture_output=True)
            c_sb, o_sb, e_sb = _run_cli(
                [
                    "prepare",
                    "--cwd", str(ws_parent),
                    "--workspace-root", str(ws_parent),
                    "--portable-projectless",
                    "--track-repo", str(subrepo),
                    "--from-file", str(pkt_sub),
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_sb, 1, f"Subrepo branch switch main->next at same commit MUST be rejected: {o_sb}")
            self.assertIn("branch", (e_sb + o_sb).lower())

            # 1d. Tracked subrepo dirty (nested parens 'dirty (1 changed)') template roundtrip MUST succeed!
            (subrepo / "app.py").write_text("print('dirty')\n", encoding="utf-8")
            c_pdirty, o_pdirty, e_pdirty = _run_cli(
                [
                    "prepare",
                    "--handoff-id", "hoff-r3-sub-dirty-tpl",
                    "--chain-id", "chain-r3",
                    "--source-id", "src-a",
                    "--project-id", "proj-r3",
                    "--cwd", str(ws_parent),
                    "--workspace-root", str(ws_parent),
                    "--portable-projectless",
                    "--track-repo", str(subrepo),
                    "--goal", "Verify dirty subrepo roundtrip",
                    "--reply-language", "English",
                    "--locale", "UTC",
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_pdirty, 0, e_pdirty)
            tpl_path = Path(json.loads(o_pdirty)["backup_packet_path"])
            tpl_text = tpl_path.read_text(encoding="utf-8")
            self.assertIn("dirty (1 changed)", tpl_text)
            filled = (
                tpl_text.replace("hoff-r3-sub-dirty-tpl", "hoff-r3-sub-dirty-rt")
                .replace(
                    "[FILL: constraints & boundaries, locked-in design decisions with rationale, and key run/test commands or environment limits]",
                    "Pure stdlib only.",
                )
                .replace("[FILL: intent of uncommitted edits and active files/symbols]", "Editing app.py")
                .replace(
                    "[FILL: VERIFIED — verified facts with exact commands/results, plus confirmed key files/symbols (active code map)]",
                    "VERIFIED — subrepo dirty state observed.",
                )
                .replace(
                    "[FILL: UNVERIFIED — pending user decisions, unrun checks with blockers, and remaining risks]",
                    "UNVERIFIED — destination check pending.",
                )
                .replace(
                    "[FILL: failed or discarded approaches with brief rationale so the destination does not retry them]",
                    "None so far.",
                )
                .replace(
                    "[FILL: smallest sentinel check to verify workspace state, followed by the exact immediate next step]",
                    "Check git status in subrepo.",
                )
            )
            rt_file = root / "dirty_subrepo_rt.md"
            rt_file.write_text(filled, encoding="utf-8")
            c_rt, o_rt, e_rt = _run_cli(
                [
                    "prepare",
                    "--cwd", str(ws_parent),
                    "--workspace-root", str(ws_parent),
                    "--portable-projectless",
                    "--track-repo", str(subrepo),
                    "--from-file", str(rt_file),
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ]
            )
            self.assertEqual(c_rt, 0, f"Dirty subrepo template roundtrip MUST succeed: out={o_rt} err={e_rt}")

    def test_02_closure_evidence_preserved_across_retries_and_unknown_outcome(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            head = _init_git_repo(repo)
            data_dir = root / "plugin_data"
            ws_info = handoff_cli.detect_workspace_info(repo, [repo])

            def _setup_verified(hid: str, src_id: str) -> Path:
                sp = handoff_core.handoff_state_path(data_dir, hid)
                bp = data_dir / "backups" / f"{hid}.md"
                bp.parent.mkdir(parents=True, exist_ok=True)
                txt = _make_valid_packet(
                    handoff_id=hid,
                    source_id=src_id,
                    archival="authorized",
                    cwd=str(repo),
                    branch_head=f"main @ {head}",
                )
                bp.write_text(txt, encoding="utf-8")
                handoff_state.init_prepared_state(
                    sp, handoff_id=hid, chain_id="chain-r3", source_id=src_id, project_id="proj-r3",
                    backup_packet_path=str(bp), archival_authorized=True, workspace=ws_info,
                )
                handoff_state.record_dispatched(
                    sp, destination_id=f"dest-{hid}", title="Handoff: t", model=None,
                    archival_authorized=True, workspace=ws_info, backup_packet_path=str(bp),
                    source_id=src_id, project_id="proj-r3", chain_id="chain-r3", handoff_id=hid,
                    dispatched_packet_sha256=handoff_core.sha256_text(txt),
                )
                handoff_state.record_visibility(sp, visibility_verified=True, transcript_path="/tmp/tx.jsonl", blockers=[])
                handoff_state.record_handshake(
                    sp, status="verified", permissions_verified=True, source="confirm", expected_destination_id=f"dest-{hid}"
                )
                return sp

            # 2a. remote_archived_confirmed persists across repeated close-source calls!
            sp1 = _setup_verified("hoff-r3-c1", "src-c1")
            c1 = _FakeConvClient()

            def _expire_and_block(cid: str) -> None:
                del cid
                st = handoff_core.read_json_safe(sp1)
                st["archival_lease"]["expires_at"] = "2020-01-01T00:00:00Z"
                handoff_core.atomic_write_json(sp1, st)
                handoff_state.record_handshake(
                    sp1, status="regression", permissions_verified=False, source="confirm", mismatches=["late"]
                )

            c1.on_archive = _expire_and_block
            with mock.patch.object(handoff_cli, "_optional_client", return_value=c1):
                rc1, out1, _ = _run_cli(["close-source", "--handoff-id", "hoff-r3-c1", "--data-dir", str(data_dir)])
                self.assertEqual(rc1, 1)
                self.assertTrue(json.loads(out1).get("remote_archived_confirmed"))
                # Second call MUST preserve remote_archived_confirmed and NOT claim source is active!
                rc2, out2, _ = _run_cli(["close-source", "--handoff-id", "hoff-r3-c1", "--data-dir", str(data_dir)])
            self.assertEqual(rc2, 1)
            j2 = json.loads(out2)
            self.assertTrue(j2.get("remote_archived_confirmed"), f"2nd close-source lost remote_archived_confirmed: {j2}")
            self.assertEqual(j2.get("decision"), "remote-archived-reconciliation-required")
            st1_after = handoff_core.read_json_safe(sp1)
            self.assertTrue(st1_after["closure"].get("remote_archived_confirmed"))

            # 2b. Lost archive response MUST preserve archival_outcome_unknown & NOT claim SOURCE_STILL_ACTIVE!
            sp2 = _setup_verified("hoff-r3-c2", "src-c2")
            c2 = _FakeConvClient()
            fail_get = {"active": False}

            def _drop_after_archive(cid: str) -> None:
                del cid
                fail_get["active"] = True
                raise conversation_bridge.ConversationServiceError("UpdateConversation transport timeout", uncertain=True)

            def _maybe_fail_get(cid: str) -> dict[str, Any] | None:
                del cid
                if fail_get["active"]:
                    raise conversation_bridge.ConversationServiceError("GetConversation unreachable", uncertain=True)
                return None

            c2.on_archive = _drop_after_archive
            c2.on_get = _maybe_fail_get
            with mock.patch.object(handoff_cli, "_optional_client", return_value=c2):
                rc_u1, out_u1, _ = _run_cli(["close-source", "--handoff-id", "hoff-r3-c2", "--data-dir", str(data_dir)])
            self.assertEqual(rc_u1, 1)
            ju1 = json.loads(out_u1)
            self.assertEqual(ju1.get("decision"), "source-archival-outcome-unknown", f"Must report unknown, not still active: {ju1}")
            self.assertIsNone(ju1.get("status_marker"))
            st2_mid = handoff_core.read_json_safe(sp2)
            self.assertTrue(st2_mid["closure"].get("archival_outcome_unknown"))

            # Retry while still unreachable -> MUST still preserve unknown & NOT claim SOURCE_STILL_ACTIVE
            with mock.patch.object(handoff_cli, "_optional_client", return_value=c2):
                rc_u2, out_u2, _ = _run_cli(["close-source", "--handoff-id", "hoff-r3-c2", "--data-dir", str(data_dir)])
            self.assertEqual(rc_u2, 1)
            ju2 = json.loads(out_u2)
            self.assertEqual(ju2.get("decision"), "source-archival-outcome-unknown", ju2)
            self.assertIsNone(ju2.get("status_marker"))
            self.assertTrue(handoff_core.read_json_safe(sp2)["closure"].get("archival_outcome_unknown"))

            # Retry once GetConversation recovers -> detects archived==True via read-only probe & confirms ARCHIVED!
            fail_get["active"] = False
            c2.on_archive = None
            with mock.patch.object(handoff_cli, "_optional_client", return_value=c2):
                rc_u3, out_u3, _ = _run_cli(["close-source", "--handoff-id", "hoff-r3-c2", "--data-dir", str(data_dir)])
            self.assertEqual(rc_u3, 0, out_u3)
            self.assertEqual(json.loads(out_u3).get("status_marker"), "SOURCE_ARCHIVED_CONFIRMED")

    def test_03_archival_authorized_rejects_implicit_header_source_when_env_differs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            head = _init_git_repo(repo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            pkt = root / "pkt_other_src.md"
            pkt.write_text(
                _make_valid_packet(
                    handoff_id="hoff-r3-src-conflict",
                    source_id="src-B",
                    archival="authorized",
                    cwd=str(repo),
                    branch_head=f"main @ {head}",
                ),
                encoding="utf-8",
            )

            # In conversation src-A, importing src-B packet with --archival-authorized WITHOUT explicit --source-id MUST fail!
            c_p, o_p, e_p = _run_cli(
                [
                    "prepare",
                    "--from-file", str(pkt),
                    "--archival-authorized",
                    "--cwd", str(repo),
                    "--workspace-root", str(repo),
                    "--data-dir", str(data_dir),
                    "--app-data-dir", str(app_dir),
                ],
                env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "src-A"},
            )
            self.assertEqual(c_p, 1, f"prepare --archival-authorized must not implicitly authorize header src-B from src-A: {o_p}")
            self.assertIn("--source-id", (e_p + o_p))

            # Direct dispatch from src-A with --archival-authorized WITHOUT explicit --source-id MUST also fail!
            fake_client = _FakeConvClient()
            with mock.patch.object(handoff_cli, "ConversationClient", return_value=fake_client):
                c_d, o_d, e_d = _run_cli(
                    [
                        "dispatch",
                        str(pkt),
                        "--archival-authorized",
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ],
                    env_overrides={"ANTIGRAVITY_CONVERSATION_ID": "src-A"},
                )
            self.assertEqual(c_d, 1, f"dispatch --archival-authorized must not implicitly authorize header src-B from src-A: {o_d}")
            self.assertEqual(fake_client.created, [])
            self.assertIn("--source-id", (e_d + o_d))

    def test_04_malformed_create_conversation_success_response_marks_uncertain(self) -> None:
        create_calls: list[int] = []

        class _NullConvHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                if self.path.endswith("/CreateConversation"):
                    create_calls.append(1)
                    body = json.dumps({"conversation": None}).encode("utf-8")
                elif self.path.endswith("/ListConversations"):
                    body = json.dumps({"conversations": []}).encode("utf-8")
                else:
                    body = json.dumps({}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

        server = ThreadingHTTPServer(("127.0.0.1", 0), _NullConvHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = server.server_address
            addr = f"http://{host}:{port}"
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = root / "repo"
                head = _init_git_repo(repo)
                data_dir = root / "plugin_data"
                app_dir = root / "app_data"
                pkt = root / "pkt.md"
                pkt.write_text(
                    _make_valid_packet(
                        handoff_id="hoff-r3-nullconv",
                        cwd=str(repo),
                        branch_head=f"main @ {head}",
                    ),
                    encoding="utf-8",
                )
                c1, o1, _ = _run_cli(
                    [
                        "dispatch", str(pkt),
                        "--cwd", str(repo), "--workspace-root", str(repo),
                        "--data-dir", str(data_dir), "--app-data-dir", str(app_dir),
                        "--ls-address", addr, "--csrf-token", "tok",
                    ]
                )
                self.assertEqual(c1, 1)
                self.assertEqual(json.loads(o1).get("block_reason"), "dispatch_uncertain", o1)
                # Retry MUST NOT call CreateConversation a second time!
                c2, o2, _ = _run_cli(
                    [
                        "dispatch", str(pkt),
                        "--cwd", str(repo), "--workspace-root", str(repo),
                        "--data-dir", str(data_dir), "--app-data-dir", str(app_dir),
                        "--ls-address", addr, "--csrf-token", "tok",
                    ]
                )
                self.assertEqual(c2, 1)
                self.assertEqual(len(create_calls), 1, f"Malformed HTTP 200 response must not allow duplicate CreateConversation: {o2}")
        finally:
            server.shutdown()
            server.server_close()

    def test_05_string_false_permissions_verified_is_not_truthy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tr = Path(tmp) / "transcript.jsonl"
            tr.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "step_index": 0,
                                "type": "PLANNER_RESPONSE",
                                "tool_calls": [
                                    {
                                        "name": "run_command",
                                        "args": {"CommandLine": "python3 handoff_cli.py confirm --handoff-id hoff-str"},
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
                                        "handoff_id": "hoff-str",
                                        "status": "verified",
                                        "permissions_verified": "false",
                                    }
                                ),
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            scanned = conversation_bridge.scan_destination_handshake(tr, expected_handoff_id="hoff-str")
            self.assertIsNotNone(scanned)
            assert scanned is not None
            self.assertFalse(scanned["permissions_verified"], "String 'false' must NOT coerce to True via bool()")

            persisted = handoff_state.extract_persisted_handshake(
                {"handshake": {"status": "verified", "permissions_verified": "false"}}
            )
            self.assertIsNotNone(persisted)
            assert persisted is not None
            self.assertFalse(persisted["permissions_verified"])

    def test_06_prepare_rejects_reserved_internal_output_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            reserved_paths = [
                data_dir / "backups" / ".prune_cursor",
                data_dir / "handoffs" / ".active.tmp",
                data_dir / "handoffs" / "custom.md",
                data_dir / "sessions" / "custom.md",
                data_dir / "backups" / ".dot_temp.tmp",
                data_dir / "backups" / "hoff-x.md.lock",
            ]
            for idx, bad_out in enumerate(reserved_paths):
                c_p, o_p, e_p = _run_cli(
                    [
                        "prepare",
                        "--handoff-id", f"hoff-res-{idx}",
                        "--cwd", str(repo),
                        "--workspace-root", str(repo),
                        "--output", str(bad_out),
                        "--data-dir", str(data_dir),
                        "--app-data-dir", str(app_dir),
                    ]
                )
                self.assertEqual(c_p, 1, f"Reserved output path {bad_out} must be rejected: out={o_p} err={e_p}")
                self.assertFalse(bad_out.exists(), f"Rejected output path {bad_out} must not be created")

    def test_07_hook_detects_midfile_usage_mutation_with_concurrent_append(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tr = Path(tmp) / "transcript.jsonl"
            head_line = json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "H" * 320}) + "\n"
            mid_a = json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 110000,
                    "cache_read_tokens": 0,
                    "output_tokens": 0,
                }
            ) + "\n"
            mid_b = json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 460000,
                    "cache_read_tokens": 0,
                    "output_tokens": 0,
                }
            ) + "\n"
            tail_line = json.dumps({"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "T" * 320}) + "\n"
            extra_append = json.dumps({"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "ok"}) + "\n"

            self.assertEqual(len(mid_a.encode("utf-8")), len(mid_b.encode("utf-8")))
            tr.write_text(head_line + mid_a + tail_line, encoding="utf-8")

            state = context_health._default_state("2026-12-12T00:00:00Z")
            caught_1, _ = context_health._tail_transcript(tr, state)
            self.assertTrue(caught_1)
            self.assertEqual(state["last_context_tokens"], 110000)

            # Mutate mid-file usage line (same length, head 256B and pre-offset tail 256B UNCHANGED) AND append!
            with open(tr, "r+b") as fh:
                fh.seek(len(head_line.encode("utf-8")))
                fh.write(mid_b.encode("utf-8"))
                fh.seek(0, os.SEEK_END)
                fh.write(extra_append.encode("utf-8"))
                fh.flush()

            caught_2, _ = context_health._tail_transcript(tr, state)
            self.assertTrue(caught_2)
            self.assertEqual(
                state["last_context_tokens"],
                460000,
                "Mid-file usage mutation combined with append must trigger rescan",
            )

    def test_08_chunked_streaming_http_response_obeys_overall_deadline(self) -> None:
        class _TrickleHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                chunks = [
                    b'{"conversation":',
                    b'{"id":"dest-tr",',
                    b'"state":{',
                    b'"runState":',
                    b'"RUN_STATE_RUNNING"',
                    b"}}}",
                ]
                total_len = sum(len(c) for c in chunks)
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(total_len))
                    self.end_headers()
                    for chunk in chunks:
                        time.sleep(0.03)
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except OSError:
                    pass

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

        server = ThreadingHTTPServer(("127.0.0.1", 0), _TrickleHandler)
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
                    handoff_id="hoff-r13-trickle",
                    destination_id="dest-tr",
                    data_dir=root / "plugin_data",
                    app_data_dir=root / "app_data",
                    timeout_sec=0.08,
                    poll_interval=0.05,
                )
                elapsed = time.monotonic() - t0
                self.assertEqual(res["status"], "timeout")
                self.assertLess(
                    elapsed,
                    0.135,
                    f"Chunked streaming read must obey overall 80ms deadline! elapsed={elapsed:.4f}s",
                )
        finally:
            server.shutdown()
            server.server_close()

    def test_09_prune_exposes_observable_skip_reason_when_handoffs_scan_incomplete(self) -> None:
        now = datetime.now(timezone.utc)
        old_dt = now - timedelta(days=45)
        old_iso = handoff_core.format_utc_z(old_dt)
        old_ts = old_dt.timestamp()
        fresh_iso = handoff_core.format_utc_z(now - timedelta(days=1))

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin_data"
            h_dir = data_dir / "handoffs"
            b_dir = data_dir / "backups"
            h_dir.mkdir(parents=True)
            b_dir.mkdir(parents=True)

            for i in range(6):
                sp = h_dir / f"a-{i:02d}.json"
                handoff_core.atomic_write_json(
                    sp,
                    {
                        "schema_version": 2,
                        "handoff_id": f"a-{i:02d}",
                        "lifecycle_state": "VERIFIED",
                        "backup_packet_path": None,
                        "created_at": fresh_iso,
                        "updated_at": fresh_iso,
                    },
                )
            orphan = b_dir / "orphan.md"
            orphan.write_text(
                f"# Context Handoff Packet\n- Created: {old_iso}\n- Handoff ID: orphan\n- Chain ID: c\n",
                encoding="utf-8",
            )
            os.utime(orphan, (old_ts, old_ts))

            # Bounded scan (< 6) skips orphan backup deletion safely and reports observable reason
            stats_inc = context_health._prune_stale_handoffs(data_dir, now, 30, max_scan_entries=5)
            self.assertIsInstance(stats_inc, dict)
            self.assertEqual(stats_inc.get("backups_skipped_reason"), "incomplete_handoffs_scan")
            self.assertTrue(orphan.exists())

            # Explicit unbounded maintenance scan completes and prunes orphan backup
            stats_full = context_health._prune_stale_handoffs(data_dir, now, 30, max_scan_entries=None, time_budget_sec=5.0)
            self.assertIsInstance(stats_full, dict)
            self.assertIsNone(stats_full.get("backups_skipped_reason"))
            self.assertFalse(orphan.exists())


if __name__ == "__main__":
    unittest.main()
