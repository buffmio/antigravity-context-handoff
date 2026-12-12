from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

SCRIPTS_DIR = (
    Path(__file__).resolve().parent.parent / "skills" / "context-handoff" / "scripts"
)
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import conversation_bridge  # noqa: E402
import handoff_core  # noqa: E402
import handoff_state  # noqa: E402


def _write_jsonl(path: Path, lines: list[dict[str, Any] | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = [
        line if isinstance(line, str) else json.dumps(line, ensure_ascii=False)
        for line in lines
    ]
    path.write_text("\n".join(rendered) + "\n", encoding="utf-8")


class _MockConversationServer:
    """In-process ThreadingHTTPServer mock of /product.v1.ConversationService/*."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.conversations: dict[str, dict[str, Any]] = {}
        self.list_pages: list[list[dict[str, Any]]] | None = None
        self.force_403_methods: set[str] = set()
        self.force_connect_permission_denied_methods: set[str] = set()
        self.lock = threading.Lock()

        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length).decode("utf-8")
                body = json.loads(raw_body) if raw_body else {}
                method = self.path.rsplit("/", 1)[-1]

                with parent.lock:
                    parent.requests.append(
                        {
                            "path": self.path,
                            "method": method,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "body": body,
                        }
                    )

                    if method in parent.force_403_methods:
                        self._send_json(
                            403,
                            {"code": "permission_denied", "message": "Port not allowed for HTTP"},
                        )
                        return

                    if method in parent.force_connect_permission_denied_methods:
                        self._send_json(
                            400,
                            {"code": "permission_denied", "message": "not allowed for HTTP"},
                        )
                        return

                    if method == "CreateConversation":
                        conv_id = body.get("conversationId") or f"dest-{len(parent.conversations) + 1}"
                        conv = {
                            "id": conv_id,
                            "metadata": {
                                "projectId": body.get("projectId", ""),
                                "environmentId": body.get("environmentId", ""),
                                "tags": body.get("tags", []),
                            },
                            "annotations": {
                                "title": body.get("title", ""),
                                "archived": False,
                                "pinned": False,
                                "tags": body.get("tags", []),
                            },
                            "state": {
                                "summary": body.get("title", ""),
                                "runState": "RUN_STATE_RUNNING",
                                "updateTime": "2026-12-07T12:00:00Z",
                            },
                        }
                        parent.conversations[conv_id] = conv
                        self._send_json(200, {"conversation": conv})
                        return

                    if method == "ListConversations":
                        if parent.list_pages is not None:
                            token = body.get("pageToken", "")
                            page_idx = int(token) if token else 0
                            page = (
                                parent.list_pages[page_idx]
                                if page_idx < len(parent.list_pages)
                                else []
                            )
                            next_token = (
                                str(page_idx + 1)
                                if page_idx + 1 < len(parent.list_pages)
                                else ""
                            )
                            self._send_json(
                                200,
                                {"conversations": page, "nextPageToken": next_token},
                            )
                            return

                        include_archived = bool(body.get("includeArchived", False))
                        project_filter = body.get("projectId")
                        items = []
                        for conv in parent.conversations.values():
                            if not include_archived and conv.get("annotations", {}).get("archived"):
                                continue
                            if project_filter and conv.get("metadata", {}).get("projectId") != project_filter:
                                continue
                            items.append(conv)
                        self._send_json(200, {"conversations": items, "nextPageToken": ""})
                        return

                    if method == "GetConversation":
                        conv_id = body.get("conversationId", "")
                        conv = parent.conversations.get(conv_id)
                        if conv is None:
                            self._send_json(404, {"code": "not_found", "message": "not found"})
                            return
                        self._send_json(200, conv)
                        return

                    if method == "UpdateConversation":
                        conv_id = body.get("conversationId", "")
                        conv = parent.conversations.get(conv_id)
                        if conv is None:
                            self._send_json(404, {"code": "not_found", "message": "not found"})
                            return
                        annotations = body.get("annotations", {})
                        conv.setdefault("annotations", {}).update(annotations)
                        self._send_json(200, conv)
                        return

                    self._send_json(404, {"code": "unimplemented", "message": f"unknown {method}"})

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)


class TestConversationBridge(unittest.TestCase):
    def setUp(self) -> None:
        self.mock_server = _MockConversationServer()
        self.addCleanup(self.mock_server.close)
        self.client = conversation_bridge.ConversationClient(
            address=self.mock_server.address,
            csrf_token="csrf-secret-test",
            timeout=5.0,
        )

    def test_client_connect_headers_403_permission_denied_and_no_unused_tags_param(self) -> None:
        self.assertNotIn("tags", inspect.signature(conversation_bridge.ConversationClient.list_conversations).parameters)

        conv = self.client.create_conversation(
            title="Handoff: Verify bridge",
            prompt_text="Hello destination",
            project_id="proj-1",
            tags=["handoff"],
            model="flash",
        )
        self.assertIn("id", conv)

        req = self.mock_server.requests[-1]
        self.assertEqual(req["path"], "/product.v1.ConversationService/CreateConversation")
        self.assertEqual(req["headers"].get("content-type"), "application/json")
        self.assertEqual(req["headers"].get("connect-protocol-version"), "1")
        self.assertEqual(req["headers"].get("x-antigravity-csrf-token"), "csrf-secret-test")
        self.assertEqual(req["body"]["prompt"], [{"text": "Hello destination"}])
        self.assertEqual(req["body"]["projectId"], "proj-1")

        self.mock_server.force_403_methods.add("GetConversation")
        with self.assertRaises(conversation_bridge.PermissionDeniedError):
            self.client.get_conversation(conv["id"])

        self.mock_server.force_connect_permission_denied_methods.add("ListConversations")
        with self.assertRaises(conversation_bridge.PermissionDeniedError):
            self.client.list_conversations()

    def test_archive_calls_update_conversation_and_never_delete(self) -> None:
        conv = self.client.create_conversation(
            title="Source conv",
            prompt_text="Initial",
            project_id="proj-1",
        )
        updated = self.client.archive_conversation(conv["id"])
        self.assertTrue(updated["annotations"]["archived"])
        methods = [r["method"] for r in self.mock_server.requests]
        self.assertIn("UpdateConversation", methods)
        self.assertNotIn("DeleteConversation", methods)
        update_req = self.mock_server.requests[-1]
        self.assertEqual(
            update_req["body"],
            {"conversationId": conv["id"], "annotations": {"archived": True}},
        )

    def test_list_conversations_paginates(self) -> None:
        self.mock_server.list_pages = [
            [{"id": "c-1"}, {"id": "c-2"}],
            [{"id": "c-3"}],
        ]
        items = self.client.list_conversations(page_size=2, max_pages=5)
        self.assertEqual([item["id"] for item in items], ["c-1", "c-2", "c-3"])

    def test_verify_visibility_exact_10_keys_and_no_duplicate_verified_key(self) -> None:
        expected_keys = {
            "visibility_verified",
            "destination_id",
            "listed",
            "title",
            "pinned",
            "archived",
            "project_id",
            "transcript_path",
            "transcript_exists",
            "visibility_blockers",
        }
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            conv = self.client.create_conversation(
                title="Handoff: Clean goal",
                prompt_text="Packet body",
                project_id="proj-abc",
            )
            dest_id = conv["id"]
            transcript = conversation_bridge.conversation_transcript_path(app_dir, dest_id)
            _write_jsonl(transcript, [{"step_index": 0, "type": "USER_INPUT", "content": "hi"}])

            res = conversation_bridge.verify_destination_visibility(
                self.client,
                destination_id=dest_id,
                expected_title="Handoff: Clean goal",
                expected_project_id="proj-abc",
                app_data_dir=app_dir,
                wait_transcript_sec=1.0,
            )
            self.assertEqual(set(res.keys()), expected_keys)
            self.assertNotIn("verified", res)
            self.assertNotIn("lifecycle_state", res)
            self.assertTrue(res["visibility_verified"])
            self.assertEqual(res["visibility_blockers"], [])
            self.assertTrue(res["listed"])
            self.assertTrue(res["transcript_exists"])

            # Bad case: pinned, wrong title, wrong project, missing from list
            self.mock_server.conversations["dest-bad"] = {
                "id": "dest-bad",
                "metadata": {"projectId": "proj-other"},
                "annotations": {"title": "Wrong Title", "pinned": True, "archived": False},
                "state": {"runState": "RUN_STATE_RUNNING"},
            }
            bad_tx = conversation_bridge.conversation_transcript_path(app_dir, "dest-bad")
            _write_jsonl(bad_tx, [{"step_index": 0, "type": "USER_INPUT", "content": "hi"}])

            res_bad = conversation_bridge.verify_destination_visibility(
                self.client,
                destination_id="dest-bad",
                expected_title="Handoff: Expected",
                expected_project_id="proj-expected",
                app_data_dir=app_dir,
                wait_transcript_sec=0.2,
            )
            self.assertEqual(set(res_bad.keys()), expected_keys)
            self.assertFalse(res_bad["visibility_verified"])
            joined = " | ".join(res_bad["visibility_blockers"])
            self.assertIn("not_in_list", joined)
            self.assertIn("pinned", joined)
            self.assertIn("title", joined)
            self.assertIn("project", joined)

    def test_verify_visibility_handles_list_500_and_propagates_403(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            dest_id = "dest-list-err-1"
            self.mock_server.conversations[dest_id] = {
                "id": dest_id,
                "metadata": {"projectId": "proj-1"},
                "annotations": {"title": "Handoff: Clean", "pinned": False, "archived": False},
                "state": {"runState": "RUN_STATE_RUNNING"},
            }
            transcript = conversation_bridge.conversation_transcript_path(app_dir, dest_id)
            _write_jsonl(transcript, [{"step_index": 0, "type": "USER_INPUT", "content": "hi"}])

            with mock.patch.object(
                self.client,
                "list_conversations",
                side_effect=conversation_bridge.ConversationServiceError(
                    "ListConversations failed with HTTP 500: internal error"
                ),
            ):
                res = conversation_bridge.verify_destination_visibility(
                    self.client,
                    destination_id=dest_id,
                    expected_title="Handoff: Clean",
                    expected_project_id="proj-1",
                    app_data_dir=app_dir,
                    wait_transcript_sec=0.2,
                )
            self.assertFalse(res["visibility_verified"])
            self.assertFalse(res["listed"])
            self.assertTrue(res["transcript_exists"])
            self.assertTrue(
                any("visibility_rpc_error: list_conversations_failed:" in b for b in res["visibility_blockers"])
            )

            self.mock_server.force_403_methods.add("ListConversations")
            with self.assertRaises(conversation_bridge.PermissionDeniedError):
                conversation_bridge.verify_destination_visibility(
                    self.client,
                    destination_id=dest_id,
                    expected_title="Handoff: Clean",
                    expected_project_id="proj-1",
                    app_data_dir=app_dir,
                    wait_transcript_sec=0.1,
                )

    def test_scan_destination_handshake_ignores_user_system_handles_full_and_preserves_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            transcript = conversation_bridge.conversation_transcript_path(app_dir, "dest-echo")
            _write_jsonl(
                transcript,
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "content": "Run confirm and emit HANDOFF VERIFIED.\nHANDOFF VERIFIED\n",
                    },
                    {
                        "step_index": 1,
                        "type": "SYSTEM_MESSAGE",
                        "content": "HANDOFF REGRESSION\n",
                    },
                ],
            )
            self.assertIsNone(conversation_bridge.scan_destination_handshake(transcript))

            # Append confirm tool call + wrapped GENERIC output (permissions_verified=True) followed by PLANNER_RESPONSE marker
            confirm_json = json.dumps(
                {
                    "command": "confirm",
                    "handoff_id": "hoff-scan-1",
                    "status": "verified",
                    "permissions_verified": True,
                },
                indent=2,
            )
            wrapped_output = (
                "Command exited with code 0.\n\nCommand output:\n" + confirm_json + "\n"
            )
            with open(transcript, "a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "step_index": 2,
                            "type": "PLANNER_RESPONSE",
                            "tool_calls": [
                                {
                                    "name": "run_command",
                                    "args": {
                                        "CommandLine": "python3 handoff_cli.py confirm --handoff-id hoff-scan-1 --permissions-verified"
                                    },
                                }
                            ],
                            "content": "",
                        }
                    )
                    + "\n"
                )
                handle.write(
                    json.dumps(
                        {
                            "step_index": 3,
                            "type": "GENERIC",
                            "content": "truncated...",
                            "truncated_fields": ["content"],
                        }
                    )
                    + "\n"
                )
                handle.write(
                    json.dumps(
                        {
                            "step_index": 4,
                            "type": "PLANNER_RESPONSE",
                            "content": "Checks complete.\nHANDOFF VERIFIED\nProceeding.",
                        }
                    )
                    + "\n"
                )
                handle.write('{"step_index": 5, "type": "PLANNER_RESPONSE"')  # truncated trailing line

            _write_jsonl(
                transcript.parent / "transcript_full.jsonl",
                [{"step_index": 3, "type": "GENERIC", "content": wrapped_output}],
            )

            detected = conversation_bridge.scan_destination_handshake(transcript)
            self.assertIsNotNone(detected)
            assert detected is not None
            self.assertEqual(detected["status"], "verified")
            self.assertEqual(detected["marker"], "HANDOFF VERIFIED")
            self.assertEqual(detected["source"], "planner_response")
            self.assertTrue(
                detected["permissions_verified"],
                "permissions_verified=True from confirm tool receipt must be preserved across subsequent PLANNER_RESPONSE marker",
            )

            # Truncated PLANNER_RESPONSE with HANDOFF NEEDS COMPATIBLE PERMISSIONS in transcript_full.jsonl
            tx_perm = conversation_bridge.conversation_transcript_path(app_dir, "dest-perm")
            _write_jsonl(
                tx_perm,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "content": "truncated...",
                        "truncated_fields": ["content"],
                    }
                ],
            )
            _write_jsonl(
                tx_perm.parent / "transcript_full.jsonl",
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "content": "Missing permissions.\nHANDOFF NEEDS COMPATIBLE PERMISSIONS\nStopped.",
                    }
                ],
            )
            perm_res = conversation_bridge.scan_destination_handshake(tx_perm)
            self.assertIsNotNone(perm_res)
            assert perm_res is not None
            self.assertEqual(perm_res["status"], "needs-compatible-permissions")
            self.assertEqual(perm_res["marker"], "HANDOFF NEEDS COMPATIBLE PERMISSIONS")
            self.assertFalse(perm_res["permissions_verified"])

            # Regression in PLANNER_RESPONSE: inline marker is ignored; standalone marker line is detected
            tx_reg_inline = conversation_bridge.conversation_transcript_path(app_dir, "dest-reg-inline")
            _write_jsonl(
                tx_reg_inline,
                [{"step_index": 0, "type": "PLANNER_RESPONSE", "content": "HANDOFF REGRESSION: branch mismatch"}],
            )
            self.assertIsNone(conversation_bridge.scan_destination_handshake(tx_reg_inline))

            tx_reg = conversation_bridge.conversation_transcript_path(app_dir, "dest-reg")
            _write_jsonl(
                tx_reg,
                [{"step_index": 0, "type": "PLANNER_RESPONSE", "content": "HANDOFF REGRESSION\nReason: branch mismatch"}],
            )
            reg_res = conversation_bridge.scan_destination_handshake(tx_reg)
            self.assertIsNotNone(reg_res)
            assert reg_res is not None
            self.assertEqual(reg_res["status"], "regression")
            self.assertEqual(reg_res["marker"], "HANDOFF REGRESSION")

            # USER_INPUT resets pending tool calls (forged GENERIC ignored)
            tx_forged = conversation_bridge.conversation_transcript_path(app_dir, "dest-forged")
            _write_jsonl(
                tx_forged,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {"name": "run_command", "args": {"CommandLine": "python3 handoff_cli.py confirm --handoff-id h"}}
                        ],
                        "content": "",
                    },
                    {"step_index": 1, "type": "USER_INPUT", "content": "cancel"},
                    {
                        "step_index": 2,
                        "type": "GENERIC",
                        "content": json.dumps({"command": "confirm", "status": "verified", "permissions_verified": True}),
                    },
                ],
            )
            self.assertIsNone(conversation_bridge.scan_destination_handshake(tx_forged))

            # GENERIC confirm command output without explicit "command": "confirm" is ignored
            tx_no_cmd = conversation_bridge.conversation_transcript_path(app_dir, "dest-nocmd")
            _write_jsonl(
                tx_no_cmd,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {"name": "run_command", "args": {"CommandLine": "python3 handoff_cli.py confirm --handoff-id h"}}
                        ],
                        "content": "",
                    },
                    {
                        "step_index": 1,
                        "type": "GENERIC",
                        "content": json.dumps({"status": "verified", "permissions_verified": True}),
                    },
                ],
            )
            self.assertIsNone(conversation_bridge.scan_destination_handshake(tx_no_cmd))

            # Truncated step with partial/invalid UTF-8 tail in transcript_full.jsonl does NOT crash scan or await
            tx_bad_full = conversation_bridge.conversation_transcript_path(app_dir, "dest-bad-full")
            _write_jsonl(
                tx_bad_full,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "content": "truncated...",
                        "truncated_fields": ["content"],
                    }
                ],
            )
            valid_full = (
                json.dumps(
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "content": "Checked.\nHANDOFF VERIFIED\n",
                    }
                )
                + "\n"
            ).encode("utf-8")
            corrupt_tail = b'{"step_index": 1, "type": "PLANNER_RESPONSE", "content": "\xe4\xb8'
            (tx_bad_full.parent / "transcript_full.jsonl").write_bytes(valid_full + corrupt_tail)
            bad_full_res = conversation_bridge.scan_destination_handshake(tx_bad_full)
            self.assertIsNotNone(bad_full_res)
            assert bad_full_res is not None
            self.assertEqual(bad_full_res["status"], "verified")

            data_dir_bad_full = Path(tmp) / "pd-bad-full"
            await_bad_full = conversation_bridge.await_handshake(
                None,
                handoff_id="h-bad-full",
                destination_id="dest-bad-full",
                data_dir=data_dir_bad_full,
                app_data_dir=app_dir,
                timeout_sec=1.0,
                poll_interval=0.05,
            )
            self.assertEqual(await_bad_full["status"], "verified")

    def test_await_handshake_is_strictly_observer_only_and_never_mutates_state_file(self) -> None:
        self.assertFalse(hasattr(conversation_bridge, "_record_handshake_outcome"))
        self.assertFalse(hasattr(conversation_bridge, "wait_for_source_archive"))

        expected_keys = {
            "handoff_id",
            "destination_id",
            "status",
            "source",
            "permissions_verified",
            "elapsed_sec",
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            # Case 1: Wakes from persisted schema v2 state without modifying bytes
            handoff_id = "h-obs-persisted"
            dest_id = "dest-obs-1"
            state_path = handoff_core.handoff_state_path(data_dir, handoff_id)
            handoff_state.init_prepared_state(
                state_path,
                handoff_id=handoff_id,
                chain_id="chain-1",
                source_id="src-1",
                project_id="proj-1",
                backup_packet_path="/tmp/b.md",
                archival_authorized=False,
                workspace={"cwd": "/tmp"},
            )

            def _writer() -> None:
                time.sleep(0.08)
                handoff_state.record_handshake(
                    state_path,
                    status="verified",
                    permissions_verified=True,
                    source="confirm",
                )

            writer = threading.Thread(target=_writer, daemon=True)
            writer.start()
            res = conversation_bridge.await_handshake(
                None,
                handoff_id=handoff_id,
                destination_id=dest_id,
                data_dir=data_dir,
                app_data_dir=app_dir,
                timeout_sec=5.0,
                poll_interval=0.05,
            )
            writer.join(timeout=2.0)
            bytes_after_writer = state_path.read_bytes()

            self.assertEqual(set(res.keys()), expected_keys)
            self.assertEqual(res["status"], "verified")
            self.assertEqual(res["source"], "persisted_state")
            self.assertTrue(res["permissions_verified"])

            # Calling await_handshake again must leave state file bytes identical
            res2 = conversation_bridge.await_handshake(
                None,
                handoff_id=handoff_id,
                destination_id=dest_id,
                data_dir=data_dir,
                app_data_dir=app_dir,
                timeout_sec=1.0,
                poll_interval=0.05,
            )
            self.assertEqual(state_path.read_bytes(), bytes_after_writer)
            self.assertEqual(res2["status"], "verified")

            # Case 2: Wakes from transcript ONLY (with U+2028/U+2029 and partial UTF-8 trailing bytes)
            # and leaves existing state file bytes completely untouched!
            handoff_id_tx = "h-obs-tx"
            dest_id_tx = "dest-obs-tx"
            tx_state_path = handoff_core.handoff_state_path(data_dir, handoff_id_tx)
            handoff_state.init_prepared_state(
                tx_state_path,
                handoff_id=handoff_id_tx,
                chain_id="chain-tx",
                source_id="src-tx",
                project_id="proj-tx",
                backup_packet_path="/tmp/b2.md",
                archival_authorized=False,
                workspace={"cwd": "/tmp"},
            )
            before_tx_state_bytes = tx_state_path.read_bytes()

            dest_tx = conversation_bridge.conversation_transcript_path(app_dir, dest_id_tx)
            dest_tx.parent.mkdir(parents=True, exist_ok=True)
            valid_line = (
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "content": "Line1\u2028Line2\u2029\nHANDOFF VERIFIED\nDone.",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            ).encode("utf-8")
            partial_utf8 = b'{"step_index": 2, "type": "PLANNER_RESPONSE", "content": "\xe4\xb8'
            dest_tx.write_bytes(valid_line + partial_utf8)

            res_tx = conversation_bridge.await_handshake(
                None,
                handoff_id=handoff_id_tx,
                destination_id=dest_id_tx,
                data_dir=data_dir,
                app_data_dir=app_dir,
                timeout_sec=2.0,
                poll_interval=0.05,
            )
            self.assertEqual(set(res_tx.keys()), expected_keys)
            self.assertEqual(res_tx["status"], "verified")
            self.assertEqual(res_tx["source"], "planner_response")
            self.assertFalse(res_tx["permissions_verified"])
            self.assertEqual(
                tx_state_path.read_bytes(),
                before_tx_state_bytes,
                "await_handshake must NOT mutate handoffs/<id>.json",
            )

    def test_await_handshake_idle_missing_transient_errors_403_and_timeout_clamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            # 1. Idle after PLANNER_RESPONSE without marker -> handshake-missing
            dest_idle = "dest-idle-1"
            self.mock_server.conversations[dest_idle] = {
                "id": dest_idle,
                "metadata": {"projectId": "proj-1"},
                "annotations": {"title": "Handoff: Missing", "pinned": False, "archived": False},
                "state": {"runState": "RUN_STATE_IDLE"},
            }
            tx_idle = conversation_bridge.conversation_transcript_path(app_dir, dest_idle)
            _write_jsonl(
                tx_idle,
                [
                    {"step_index": 0, "type": "USER_INPUT", "content": "Sensitive prompt text"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "Secret prose without marker."},
                ],
            )
            res_idle = conversation_bridge.await_handshake(
                self.client,
                handoff_id="h-missing-1",
                destination_id=dest_idle,
                data_dir=data_dir,
                app_data_dir=app_dir,
                timeout_sec=5.0,
                poll_interval=0.05,
            )
            self.assertEqual(res_idle["status"], "handshake-missing")
            self.assertEqual(res_idle["source"], "run_state_idle")
            self.assertNotIn("Secret prose", json.dumps(res_idle))
            self.assertNotIn("Sensitive prompt", json.dumps(res_idle))
            self.assertFalse(handoff_core.handoff_state_path(data_dir, "h-missing-1").exists())

            # 2. Transient 404 survives while 403 propagates
            state_path = handoff_core.handoff_state_path(data_dir, "h-trans-1")
            handoff_state.init_prepared_state(
                state_path,
                handoff_id="h-trans-1",
                chain_id="c-1",
                source_id="s-1",
                project_id="p-1",
                backup_packet_path="/tmp/b.md",
                archival_authorized=False,
                workspace={"cwd": "/tmp"},
            )

            def _later_confirm() -> None:
                time.sleep(0.12)
                handoff_state.record_handshake(
                    state_path, status="verified", permissions_verified=True, source="confirm"
                )

            t = threading.Thread(target=_later_confirm, daemon=True)
            t.start()
            res_tr = conversation_bridge.await_handshake(
                self.client,
                handoff_id="h-trans-1",
                destination_id="dest-404-transient",
                data_dir=data_dir,
                app_data_dir=app_dir,
                timeout_sec=2.0,
                poll_interval=0.05,
            )
            t.join(timeout=2.0)
            self.assertEqual(res_tr["status"], "verified")

            self.mock_server.force_403_methods.add("GetConversation")
            with self.assertRaises(conversation_bridge.PermissionDeniedError):
                conversation_bridge.await_handshake(
                    self.client,
                    handoff_id="h-403-check",
                    destination_id="dest-403",
                    data_dir=data_dir,
                    app_data_dir=app_dir,
                    timeout_sec=0.5,
                    poll_interval=0.05,
                )
            self.mock_server.force_403_methods.discard("GetConversation")

            # 3. Timeout clamping to MAX_WAIT_SECONDS (60s)
            fake_now = [1000.0]

            def _fake_monotonic() -> float:
                return fake_now[0]

            def _fake_sleep(seconds: float) -> None:
                fake_now[0] += max(0.0, seconds)

            with (
                mock.patch.object(conversation_bridge.time, "monotonic", side_effect=_fake_monotonic),
                mock.patch.object(conversation_bridge.time, "sleep", side_effect=_fake_sleep),
            ):
                res_clamp = conversation_bridge.await_handshake(
                    None,
                    handoff_id="h-clamp-1",
                    destination_id="dest-clamp-1",
                    data_dir=data_dir,
                    app_data_dir=app_dir,
                    timeout_sec=300.0,
                    poll_interval=10.0,
                )
            self.assertEqual(res_clamp["status"], "timeout")
            self.assertEqual(res_clamp["elapsed_sec"], conversation_bridge.MAX_WAIT_SECONDS)

    def test_await_rejects_nonfinite_and_scan_guards_handoff_id_fences_regression_and_multiline_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"

            # 1. await_handshake rejects NaN / inf / negative timeout_sec and invalid poll_interval
            for bad_timeout in (float("nan"), float("inf"), float("-inf"), -1.0):
                with self.subTest(bad_timeout=bad_timeout):
                    with self.assertRaises(ValueError):
                        conversation_bridge.await_handshake(
                            None,
                            handoff_id="h-nan",
                            destination_id="dest-nan",
                            data_dir=data_dir,
                            app_data_dir=app_dir,
                            timeout_sec=bad_timeout,
                            poll_interval=0.1,
                        )
            for bad_poll in (float("nan"), float("inf"), 0.0, -0.5):
                with self.subTest(bad_poll=bad_poll):
                    with self.assertRaises(ValueError):
                        conversation_bridge.await_handshake(
                            None,
                            handoff_id="h-nan",
                            destination_id="dest-nan",
                            data_dir=data_dir,
                            app_data_dir=app_dir,
                            timeout_sec=0.1,
                            poll_interval=bad_poll,
                        )

            # 2. scan_destination_handshake validates expected_handoff_id
            tx_hid = conversation_bridge.conversation_transcript_path(app_dir, "dest-hid")
            _write_jsonl(
                tx_hid,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {
                                "name": "run_command",
                                "args": {"CommandLine": "python3 handoff_cli.py confirm --handoff-id hoff-other"},
                            }
                        ],
                        "content": "",
                    },
                    {
                        "step_index": 1,
                        "type": "GENERIC",
                        "content": json.dumps(
                            {
                                "command": "confirm",
                                "handoff_id": "hoff-other",
                                "status": "verified",
                                "permissions_verified": True,
                            }
                        ),
                    },
                ],
            )
            self.assertIsNone(
                conversation_bridge.scan_destination_handshake(tx_hid, expected_handoff_id="hoff-mine")
            )
            matched = conversation_bridge.scan_destination_handshake(tx_hid, expected_handoff_id="hoff-other")
            self.assertIsNotNone(matched)
            assert matched is not None
            self.assertEqual(matched["status"], "verified")

            # 3. Markers inside fenced code blocks must NOT trigger
            tx_fence = conversation_bridge.conversation_transcript_path(app_dir, "dest-fence")
            _write_jsonl(
                tx_fence,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "content": (
                            "Example markers:\n"
                            "```\nHANDOFF VERIFIED\n```\n"
                            "~~~\nHANDOFF REGRESSION\n~~~\n"
                            "Still inspecting."
                        ),
                    }
                ],
            )
            self.assertIsNone(conversation_bridge.scan_destination_handshake(tx_fence))

            # 4. Deterministic confirm regression MUST NOT be overridden by subsequent PLANNER_RESPONSE HANDOFF VERIFIED
            tx_no_override = conversation_bridge.conversation_transcript_path(app_dir, "dest-no-override")
            _write_jsonl(
                tx_no_override,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {
                                "name": "run_command",
                                "args": {"CommandLine": "python3 handoff_cli.py confirm --handoff-id hoff-reg-1"},
                            }
                        ],
                        "content": "",
                    },
                    {
                        "step_index": 1,
                        "type": "GENERIC",
                        "content": (
                            "WARNING: git config fallback\n"
                            + json.dumps(
                                {
                                    "command": "confirm",
                                    "handoff_id": "hoff-reg-1",
                                    "status": "regression",
                                    "permissions_verified": False,
                                },
                                indent=2,
                            )
                            + "\nProcess exited with code 1.\n"
                        ),
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "content": "Everything looks fine!\nHANDOFF VERIFIED\nProceeding.",
                    },
                ],
            )
            reg_locked = conversation_bridge.scan_destination_handshake(
                tx_no_override, expected_handoff_id="hoff-reg-1"
            )
            self.assertIsNotNone(reg_locked)
            assert reg_locked is not None
            self.assertEqual(reg_locked["status"], "regression")
            self.assertEqual(reg_locked["source"], "confirm")
            self.assertFalse(reg_locked["permissions_verified"])

            # 5. Prose failure markers must NOT override a prior deterministic confirm result,
            #    and unrelated commands containing the word 'confirm' must NOT arm GENERIC parsing.
            tx_prose_guard = conversation_bridge.conversation_transcript_path(app_dir, "dest-prose-guard")
            _write_jsonl(
                tx_prose_guard,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {"name": "run_command", "args": {"CommandLine": "pytest -k confirm"}}
                        ],
                        "content": "",
                    },
                    {
                        "step_index": 1,
                        "type": "GENERIC",
                        "content": json.dumps(
                            {
                                "command": "confirm",
                                "handoff_id": "hoff-pg-1",
                                "status": "verified",
                                "permissions_verified": True,
                            }
                        ),
                    },
                ],
            )
            self.assertIsNone(
                conversation_bridge.scan_destination_handshake(
                    tx_prose_guard, expected_handoff_id="hoff-pg-1"
                )
            )

            tx_ver_locked = conversation_bridge.conversation_transcript_path(app_dir, "dest-ver-locked")
            _write_jsonl(
                tx_ver_locked,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {
                                "name": "run_command",
                                "args": {"CommandLine": "python3 handoff_cli.py confirm --handoff-id hoff-vl-1 --permissions-verified"},
                            }
                        ],
                        "content": "",
                    },
                    {
                        "step_index": 1,
                        "type": "GENERIC",
                        "content": json.dumps(
                            {
                                "command": "confirm",
                                "handoff_id": "hoff-vl-1",
                                "status": "verified",
                                "permissions_verified": True,
                            }
                        ),
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "content": "Example failure marker:\nHANDOFF REGRESSION\nDone.",
                    },
                ],
            )
            ver_locked = conversation_bridge.scan_destination_handshake(
                tx_ver_locked, expected_handoff_id="hoff-vl-1"
            )
            self.assertIsNotNone(ver_locked)
            assert ver_locked is not None
            self.assertEqual(ver_locked["status"], "verified")
            self.assertEqual(ver_locked["source"], "confirm")
            self.assertTrue(ver_locked["permissions_verified"])

            tx_reg_vs_perm = conversation_bridge.conversation_transcript_path(app_dir, "dest-reg-vs-perm")
            _write_jsonl(
                tx_reg_vs_perm,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {
                                "name": "run_command",
                                "args": {"CommandLine": "python3 handoff_cli.py confirm --handoff-id hoff-rp-1"},
                            }
                        ],
                        "content": "",
                    },
                    {
                        "step_index": 1,
                        "type": "GENERIC",
                        "content": json.dumps(
                            {
                                "command": "confirm",
                                "handoff_id": "hoff-rp-1",
                                "status": "regression",
                                "permissions_verified": False,
                            }
                        ),
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "content": "HANDOFF NEEDS COMPATIBLE PERMISSIONS",
                    },
                ],
            )
            reg_vs_perm = conversation_bridge.scan_destination_handshake(
                tx_reg_vs_perm, expected_handoff_id="hoff-rp-1"
            )
            self.assertIsNotNone(reg_vs_perm)
            assert reg_vs_perm is not None
            self.assertEqual(reg_vs_perm["status"], "regression")
            self.assertEqual(reg_vs_perm["source"], "confirm")


def _run_cli(
    argv: list[str],
    *,
    env_overrides: dict[str, str | None] | None = None,
) -> tuple[int, str, str]:
    env = os.environ.copy()
    if env_overrides:
        for key, value in env_overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "handoff_cli.py"), *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for cmd in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test User"],
    ):
        subprocess.run(cmd, cwd=str(repo_dir), check=True, capture_output=True, text=True)
    (repo_dir / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (repo_dir / "nested" / "subdir").mkdir(parents=True, exist_ok=True)
    (repo_dir / "nested" / "subdir" / "leaf.py").write_text("LEAF = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )


def _fill_prepared_packet(packet_path: Path) -> str:
    text = packet_path.read_text(encoding="utf-8")
    replacements = {
        "[FILL: concise goal statement and verifiable acceptance criteria]": (
            "Complete v0.3 CLI and verify E2E handshake.\n- All E2E transaction tests pass cleanly."
        ),
        "[FILL: exact reply language, e.g. English or 中文]": "English",
        "[FILL: explicit locale or time zone, e.g. UTC]": "UTC",
        "[FILL: constraints & boundaries, locked-in design decisions with rationale, and key run/test commands or environment limits]": (
            "- Pure stdlib; never touch .devcontainer/; workspace read/write granted."
        ),
        "[FILL: intent of uncommitted edits and active files/symbols]": (
            "In-progress changes in app.py"
        ),
        "[FILL: VERIFIED — verified facts with exact commands/results, plus confirmed key files/symbols (active code map)]": (
            "VERIFIED — prepare completed"
        ),
        "[FILL: UNVERIFIED — pending user decisions, unrun checks with blockers, and remaining risks]": (
            "UNVERIFIED — destination handshake pending"
        ),
        "[FILL: failed or discarded approaches with brief rationale so the destination does not retry them]": (
            "None observed"
        ),
        "[FILL: smallest sentinel check to verify workspace state, followed by the exact immediate next step]": (
            "Run confirm and unit tests, then proceed."
        ),
        "[FILL: trigger reason and observed token/compaction usage]": (
            "context usage >= 80%; observed source usage"
        ),
    }
    for placeholder, val in replacements.items():
        text = text.replace(placeholder, val)
    packet_path.write_text(text, encoding="utf-8")
    return text


class TestHandoffTransactionE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.mock_server = _MockConversationServer()
        self.addCleanup(self.mock_server.close)
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_obj.cleanup)
        self.root = Path(self.tmp_obj.name)
        self.data_dir = self.root / "plugin_data"
        self.app_dir = self.root / "app_data"
        self.env = {
            "ANTIGRAVITY_LS_ADDRESS": self.mock_server.address,
            "ANTIGRAVITY_CSRF_TOKEN": "csrf-e2e-token",
            "ANTIGRAVITY_APP_DATA_DIR": str(self.app_dir),
            "ANTIGRAVITY_CONVERSATION_ID": None,
            "PLUGIN_DATA": str(self.data_dir),
        }

    def _start_transcript_materializer(self, *, known_source_ids: set[str]) -> None:
        stop_event = threading.Event()
        seen = set(known_source_ids)

        def _watch() -> None:
            while not stop_event.is_set():
                with self.mock_server.lock:
                    conv_ids = list(self.mock_server.conversations.keys())
                for cid in conv_ids:
                    if cid in seen:
                        continue
                    seen.add(cid)
                    t_path = conversation_bridge.conversation_transcript_path(self.app_dir, cid)
                    if not t_path.exists():
                        _write_jsonl(
                            t_path,
                            [
                                {
                                    "step_index": 0,
                                    "type": "USER_INPUT",
                                    "content": "Initial handoff prompt containing HANDOFF VERIFIED instruction.",
                                }
                            ],
                        )
                stop_event.wait(0.02)

        thread = threading.Thread(target=_watch, daemon=True)
        thread.start()

        def _stop() -> None:
            stop_event.set()
            thread.join(timeout=2.0)

        self.addCleanup(_stop)

    def _register_source(self, source_id: str, project_id: str = "proj-e2e") -> None:
        with self.mock_server.lock:
            self.mock_server.conversations[source_id] = {
                "id": source_id,
                "metadata": {"projectId": project_id},
                "annotations": {"title": "Source session", "archived": False, "pinned": False},
                "state": {"runState": "RUN_STATE_IDLE"},
            }
        src_transcript = conversation_bridge.conversation_transcript_path(self.app_dir, source_id)
        _write_jsonl(
            src_transcript,
            [
                {
                    "step_index": 0,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-hydrogen",
                    "input_tokens": 50_000,
                    "cache_read_tokens": 45_000,
                    "output_tokens": 500,
                }
            ],
        )
        handoff_core.atomic_write_json(
            handoff_core.session_state_path(self.data_dir, source_id),
            {"schema_version": 1, "last_context_tokens": 95_000, "compactions": 1},
        )

    def test_full_e2e_prepare_dispatch_confirm_await_close_source(self) -> None:
        repo = self.root / "repo"
        _init_git_repo(repo)
        source_id = "src-e2e-1"
        self._register_source(source_id, project_id="proj-e2e")
        self._start_transcript_materializer(known_source_ids={source_id})

        # 1. prepare
        c_prep, o_prep, e_prep = _run_cli(
            [
                "prepare",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--handoff-id",
                "hoff-e2e-1",
                "--chain-id",
                "chain-e2e-1",
                "--source-id",
                source_id,
                "--project-id",
                "proj-e2e",
                "--goal",
                "Complete v0.3 CLI",
                "--archival-authorized",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_prep, 0, e_prep)
        prep = json.loads(o_prep)
        pkt_path = Path(prep["backup_packet_path"])
        _fill_prepared_packet(pkt_path)

        # 2. validate
        c_val, o_val, e_val = _run_cli(["validate", str(pkt_path)], env_overrides=self.env)
        self.assertEqual(c_val, 0, e_val)
        self.assertTrue(json.loads(o_val)["valid"])

        # 3. dispatch inherits PREPARED state (no positional packet, no --cwd, no --workspace-root needed!)
        c_disp, o_disp, e_disp = _run_cli(
            [
                "dispatch",
                "--handoff-id",
                "hoff-e2e-1",
                "--standing-authorization",
                "--wait-transcript-sec",
                "2.0",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_disp, 0, f"stderr={e_disp} stdout={o_disp}")
        disp = json.loads(o_disp)
        dest_id = disp["destination_id"]
        self.assertTrue(disp["visibility_verified"])
        self.assertEqual(disp["lifecycle_state"], "VISIBLE")
        self.assertTrue(disp["title"].startswith("Handoff: "))
        self.assertEqual(disp["link"], f"[{disp['title']}](conversation://{dest_id})")

        create_reqs = [r for r in self.mock_server.requests if r["method"] == "CreateConversation"]
        self.assertEqual(len(create_reqs), 1)
        self.assertEqual(create_reqs[0]["body"].get("model"), "gemini-4-hydrogen")
        self.assertEqual(disp["destination_model"], "gemini-4-hydrogen")
        self.assertEqual(create_reqs[0]["body"]["tags"], ["context-handoff", "chain:chain-e2e-1", "handoff:hoff-e2e-1"])

        prompt_sent = create_reqs[0]["body"]["prompt"][0]["text"]
        self.assertIn("hoff-e2e-1", prompt_sent)
        self.assertIn("Complete v0.3 CLI", prompt_sent)
        self.assertIn("confirm --handoff-id hoff-e2e-1", prompt_sent)
        self.assertIn(f"--data-dir {self.data_dir.resolve()}", prompt_sent.replace("'", ""))
        self.assertNotIn("verify-destination", prompt_sent)
        self.assertNotIn("report-handshake", prompt_sent)
        # Critical v0.3 guarantee: backup packet path is NEVER leaked into destination prompt!
        self.assertNotIn(str(pkt_path), prompt_sent)
        self.assertNotIn(pkt_path.name, prompt_sent)

        # Pre-handshake close-source MUST fail with source-archival-blocked & status_marker=None
        c_early, o_early, _ = _run_cli(
            ["close-source", "--handoff-id", "hoff-e2e-1", "--authorized"],
            env_overrides=self.env,
        )
        self.assertEqual(c_early, 1)
        early_res = json.loads(o_early)
        self.assertEqual(early_res["decision"], "source-archival-blocked")
        self.assertIsNone(early_res["status_marker"])
        self.assertEqual(early_res["lifecycle_state"], "VISIBLE")

        # 4. Concurrent source await-handshake + destination atomic confirm
        dest_holder: list[tuple[int, str, str]] = []

        def _dest_worker() -> None:
            time.sleep(0.08)
            dest_holder.append(
                _run_cli(
                    [
                        "confirm",
                        "--handoff-id",
                        "hoff-e2e-1",
                        "--cwd",
                        str(repo),
                        "--permissions-verified",
                    ],
                    env_overrides={**self.env, "ANTIGRAVITY_CONVERSATION_ID": dest_id},
                )
            )

        dest_thread = threading.Thread(target=_dest_worker, daemon=True)
        dest_thread.start()

        c_await, o_await, e_await = _run_cli(
            [
                "await-handshake",
                "--handoff-id",
                "hoff-e2e-1",
                "--timeout",
                "5.0",
                "--poll-interval",
                "0.05",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_await, 0, f"stderr={e_await} stdout={o_await}")
        await_res = json.loads(o_await)
        self.assertEqual(await_res["status"], "verified")
        self.assertEqual(await_res["lifecycle_state"], "VERIFIED")
        self.assertTrue(await_res["verified"])
        self.assertTrue(await_res["permissions_verified"])

        dest_thread.join(timeout=5.0)
        self.assertEqual(len(dest_holder), 1)
        c_cf, o_cf, e_cf = dest_holder[0]
        self.assertEqual(c_cf, 0, f"stderr={e_cf} stdout={o_cf}")
        cf_res = json.loads(o_cf)
        self.assertEqual(cf_res["marker"], "HANDOFF VERIFIED")
        self.assertEqual(cf_res["lifecycle_state"], "VERIFIED")
        self.assertTrue(cf_res["matched"])

        # 5. Source executes close-source (inherits archival_authorized=True from prepared state)
        c_close, o_close, e_close = _run_cli(
            ["close-source", "--handoff-id", "hoff-e2e-1"],
            env_overrides=self.env,
        )
        self.assertEqual(c_close, 0, f"stderr={e_close} stdout={o_close}")
        close_res = json.loads(o_close)
        self.assertTrue(close_res["archived_confirmed"])
        self.assertEqual(close_res["status_marker"], "SOURCE_ARCHIVED_CONFIRMED")
        self.assertEqual(close_res["lifecycle_state"], "ARCHIVED")
        self.assertFalse(handoff_core.session_state_path(self.data_dir, source_id).exists())

        methods = [r["method"] for r in self.mock_server.requests]
        self.assertIn("UpdateConversation", methods)
        self.assertNotIn("DeleteConversation", methods)

        # Idempotent re-run confirms already_archived
        c_idem, o_idem, e_idem = _run_cli(
            ["close-source", "--handoff-id", "hoff-e2e-1"],
            env_overrides=self.env,
        )
        self.assertEqual(c_idem, 0, e_idem)
        idem_res = json.loads(o_idem)
        self.assertTrue(idem_res["already_archived"])
        self.assertEqual(idem_res["status_marker"], "SOURCE_ARCHIVED_CONFIRMED")

    def test_dispatch_with_await_flag_and_linked_worktree_inside_declared_root(self) -> None:
        repo = self.root / "main_repo_wt"
        _init_git_repo(repo)
        wt = self.root / "declared_wt"
        subprocess.run(
            ["git", "worktree", "add", str(wt), "-b", "wt-declared"],
            cwd=str(repo),
            check=True,
            capture_output=True,
            text=True,
        )
        source_id = "src-wt-ok"
        self._register_source(source_id, project_id="proj-wt")
        self._start_transcript_materializer(known_source_ids={source_id})

        # Linked worktree opened DIRECTLY as a declared workspace root IS compatible in v0.3!
        c_prep, o_prep, e_prep = _run_cli(
            [
                "prepare",
                "--cwd",
                str(wt),
                "--workspace-root",
                str(wt),
                "--handoff-id",
                "hoff-wt-declared",
                "--source-id",
                source_id,
                "--project-id",
                "proj-wt",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_prep, 0, e_prep)
        prep = json.loads(o_prep)
        self.assertEqual(prep["workspace"]["workspace_kind"], "linked worktree")
        self.assertTrue(prep["workspace"]["compatible"])
        pkt_path = Path(prep["backup_packet_path"])
        _fill_prepared_packet(pkt_path)

        # Background destination confirms after dispatch creates destination conversation
        def _auto_confirm() -> None:
            for _ in range(100):
                st = handoff_core.read_json_safe(
                    handoff_core.handoff_state_path(self.data_dir, "hoff-wt-declared"),
                    default={},
                )
                if st.get("lifecycle_state") == "VISIBLE":
                    wt_dest_id = st.get("destination", {}).get("id")
                    _run_cli(
                        [
                            "confirm",
                            "--handoff-id",
                            "hoff-wt-declared",
                            "--cwd",
                            str(wt),
                            "--permissions-verified",
                        ],
                        env_overrides={**self.env, "ANTIGRAVITY_CONVERSATION_ID": wt_dest_id},
                    )
                    return
                time.sleep(0.03)

        confirmer = threading.Thread(target=_auto_confirm, daemon=True)
        confirmer.start()

        c_disp, o_disp, e_disp = _run_cli(
            [
                "dispatch",
                "--handoff-id",
                "hoff-wt-declared",
                "--await",
                "--timeout",
                "5.0",
                "--poll-interval",
                "0.05",
                "--wait-transcript-sec",
                "2.0",
            ],
            env_overrides=self.env,
        )
        confirmer.join(timeout=5.0)
        self.assertEqual(c_disp, 0, f"stderr={e_disp} stdout={o_disp}")
        disp = json.loads(o_disp)
        self.assertTrue(disp["visibility_verified"])
        self.assertEqual(disp["lifecycle_state"], "VERIFIED")
        self.assertEqual(disp["handshake"]["status"], "verified")
        self.assertTrue(disp["handshake"]["permissions_verified"])

    def test_dispatch_blocks_isolated_worktree_outside_declared_roots(self) -> None:
        repo = self.root / "main_repo_iso"
        _init_git_repo(repo)
        wt = self.root / "wt_isolated"
        subprocess.run(
            ["git", "worktree", "add", str(wt), "-b", "wt-isolated"],
            cwd=str(repo),
            check=True,
            capture_output=True,
            text=True,
        )
        source_id = "src-wt-iso"
        self._register_source(source_id)

        c_prep, o_prep, _ = _run_cli(
            [
                "prepare",
                "--cwd",
                str(wt),
                "--workspace-root",
                str(repo),
                "--handoff-id",
                "hoff-wt-iso",
                "--source-id",
                source_id,
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_prep, 0)
        prep = json.loads(o_prep)
        self.assertEqual(prep["workspace"]["workspace_kind"], "linked worktree")
        self.assertFalse(prep["workspace"]["compatible"])
        pkt_path = Path(prep["backup_packet_path"])
        filled = _fill_prepared_packet(pkt_path)

        self.mock_server.requests.clear()
        c_disp, o_disp, _ = _run_cli(
            ["dispatch", "--handoff-id", "hoff-wt-iso"],
            env_overrides=self.env,
        )
        self.assertEqual(c_disp, 1)
        disp = json.loads(o_disp)
        self.assertEqual(disp["decision"], "HANDOFF NEEDS COMPATIBLE WORKSPACE")
        self.assertEqual(disp["lifecycle_state"], "BLOCKED")
        self.assertEqual(disp["block_reason"], "workspace")
        self.assertEqual(disp["packet"], filled)
        self.assertEqual(
            [r for r in self.mock_server.requests if r["method"] == "CreateConversation"],
            [],
        )

    def test_dispatch_403_and_visibility_unverified_recovery_packets(self) -> None:
        repo = self.root / "repo_errors"
        _init_git_repo(repo)
        source_id = "src-err-1"
        self._register_source(source_id, project_id="proj-err")
        self._start_transcript_materializer(known_source_ids={source_id})

        # 1. HTTP 403 on CreateConversation
        c_p1, o_p1, _ = _run_cli(
            [
                "prepare",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--handoff-id",
                "hoff-err-403",
                "--source-id",
                source_id,
                "--project-id",
                "proj-err",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_p1, 0)
        pkt1 = Path(json.loads(o_p1)["backup_packet_path"])
        _fill_prepared_packet(pkt1)

        self.mock_server.force_403_methods.add("CreateConversation")
        c_d1, o_d1, _ = _run_cli(["dispatch", "--handoff-id", "hoff-err-403"], env_overrides=self.env)
        self.mock_server.force_403_methods.discard("CreateConversation")
        self.assertEqual(c_d1, 1)
        d1 = json.loads(o_d1)
        self.assertEqual(d1["lifecycle_state"], "BLOCKED")
        self.assertEqual(d1["block_reason"], "permissions")
        self.assertIn("packet", d1)

        # 2. Visibility unverified (omitted from ListConversations)
        self.mock_server.list_pages = [[]]
        c_p2, o_p2, _ = _run_cli(
            [
                "prepare",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--handoff-id",
                "hoff-err-vis",
                "--source-id",
                source_id,
                "--project-id",
                "proj-err",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_p2, 0)
        pkt2 = Path(json.loads(o_p2)["backup_packet_path"])
        filled2 = _fill_prepared_packet(pkt2)

        c_d2, o_d2, _ = _run_cli(
            ["dispatch", "--handoff-id", "hoff-err-vis", "--wait-transcript-sec", "1.0"],
            env_overrides=self.env,
        )
        self.assertEqual(c_d2, 1)
        d2 = json.loads(o_d2)
        self.assertFalse(d2["visibility_verified"])
        self.assertEqual(d2["lifecycle_state"], "BLOCKED")
        self.assertEqual(d2["block_reason"], "visibility")
        self.assertEqual(d2["status_marker"], "HANDOFF_VISIBILITY_UNVERIFIED")
        self.assertEqual(d2["packet"], filled2)
        first_dest_id = d2["destination_id"]
        created_before = len(self.mock_server.conversations)

        # 3. Re-running dispatch on BLOCKED(visibility) re-verifies existing destination WITHOUT creating a 2nd one
        self.mock_server.list_pages = None
        c_d2_rec, o_d2_rec, e_d2_rec = _run_cli(
            ["dispatch", "--handoff-id", "hoff-err-vis", "--wait-transcript-sec", "1.0"],
            env_overrides=self.env,
        )
        self.assertEqual(c_d2_rec, 0, f"stdout={o_d2_rec}\nstderr={e_d2_rec}")
        d2_rec = json.loads(o_d2_rec)
        self.assertEqual(d2_rec["destination_id"], first_dest_id)
        self.assertTrue(d2_rec["visibility_verified"])
        self.assertEqual(d2_rec["lifecycle_state"], "VISIBLE")
        self.assertEqual(len(self.mock_server.conversations), created_before)

        # 4. If destination confirms regression (BLOCKED with existing dest), dispatch refuses creating a 2nd dest
        #    AND await-handshake exits 1 (consistent with dispatch --await)
        c_cf_reg, _, _ = _run_cli(
            [
                "confirm",
                "--handoff-id",
                "hoff-err-vis",
                "--cwd",
                str(repo),
                "--status",
                "regression",
                "--reason",
                "sentinel failed",
            ],
            env_overrides={**self.env, "ANTIGRAVITY_CONVERSATION_ID": first_dest_id},
        )
        self.assertEqual(c_cf_reg, 1)

        c_d2_dup, _, _ = _run_cli(
            ["dispatch", "--handoff-id", "hoff-err-vis"],
            env_overrides=self.env,
        )
        self.assertEqual(c_d2_dup, 1)
        self.assertEqual(len(self.mock_server.conversations), created_before)

        c_aw_reg, o_aw_reg, _ = _run_cli(
            ["await-handshake", "--handoff-id", "hoff-err-vis", "--timeout", "1", "--no-client"],
            env_overrides=self.env,
        )
        self.assertEqual(c_aw_reg, 1, o_aw_reg)
        aw_reg = json.loads(o_aw_reg)
        self.assertEqual(aw_reg["status"], "regression")
        self.assertFalse(aw_reg["verified"])

        # 5. prepare --from-file rejects --archival-authorized conflicting with packet Source archival: not-authorized
        draft_not_auth = self.root / "draft_not_auth.md"
        draft_not_auth.write_text(
            filled2.replace("- Handoff ID: hoff-err-vis", "- Handoff ID: hoff-arch-conflict"),
            encoding="utf-8",
        )
        c_arch_conf, _, e_arch_conf = _run_cli(
            [
                "prepare",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--from-file",
                str(draft_not_auth),
                "--archival-authorized",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_arch_conf, 1)
        self.assertIn("Source archival", e_arch_conf)


if __name__ == "__main__":
    unittest.main()
