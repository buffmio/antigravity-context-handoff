from __future__ import annotations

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
import handoff_cli  # noqa: E402
import handoff_core  # noqa: E402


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
                                "updateTime": "2026-12-02T12:00:00Z",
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

    def test_client_sends_required_connect_headers_and_maps_403_to_permission_denied(self) -> None:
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

    def test_verify_visibility_succeeds_when_listed_unpinned_titled_and_transcript_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            conv = self.client.create_conversation(
                title="Handoff: Clean goal",
                prompt_text="Packet body",
                project_id="proj-abc",
            )
            dest_id = conv["id"]
            transcript = conversation_bridge.destination_transcript_path(app_dir, dest_id)
            _write_jsonl(transcript, [{"step_index": 0, "type": "USER_INPUT", "content": "hi"}])

            res = conversation_bridge.verify_destination_visibility(
                self.client,
                destination_id=dest_id,
                expected_title="Handoff: Clean goal",
                expected_project_id="proj-abc",
                app_data_dir=app_dir,
                wait_transcript_sec=1.0,
            )
            self.assertTrue(res["visibility_verified"])
            self.assertEqual(res["visibility_blockers"], [])
            self.assertEqual(res["lifecycle_state"], "VISIBILITY_VERIFIED")
            self.assertTrue(res["listed"])
            self.assertTrue(res["transcript_exists"])

    def test_verify_visibility_rejects_pinned_wrong_title_or_missing_from_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            # Case 1: pinned and wrong title
            self.mock_server.conversations["dest-bad"] = {
                "id": "dest-bad",
                "metadata": {"projectId": "proj-other"},
                "annotations": {
                    "title": "Wrong Title",
                    "pinned": True,
                    "archived": False,
                },
                "state": {"runState": "RUN_STATE_RUNNING"},
            }
            transcript = conversation_bridge.destination_transcript_path(app_dir, "dest-bad")
            _write_jsonl(transcript, [{"step_index": 0, "type": "USER_INPUT", "content": "hi"}])

            res = conversation_bridge.verify_destination_visibility(
                self.client,
                destination_id="dest-bad",
                expected_title="Handoff: Expected",
                expected_project_id="proj-expected",
                app_data_dir=app_dir,
                wait_transcript_sec=0.2,
            )
            self.assertFalse(res["visibility_verified"])
            self.assertEqual(res["lifecycle_state"], "HANDOFF_VISIBILITY_UNVERIFIED")
            blockers_joined = " | ".join(res["visibility_blockers"])
            self.assertIn("not_in_list", blockers_joined)
            self.assertIn("pinned", blockers_joined)
            self.assertIn("title", blockers_joined)
            self.assertIn("project", blockers_joined)

    def test_scan_destination_handshake_ignores_user_input_echo_and_detects_planner_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            transcript = conversation_bridge.destination_transcript_path(app_dir, "dest-echo")
            _write_jsonl(
                transcript,
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "content": (
                            "Run verify-destination and then emit HANDOFF VERIFIED or HANDOFF REGRESSION.\n"
                            "HANDOFF VERIFIED\n"
                        ),
                    },
                    {
                        "step_index": 1,
                        "type": "SYSTEM_MESSAGE",
                        "content": "HANDOFF REGRESSION\n",
                    },
                ],
            )
            self.assertIsNone(conversation_bridge.scan_destination_handshake(transcript))

            # Append PLANNER_RESPONSE with verified marker (and trailing incomplete line).
            with open(transcript, "a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "step_index": 2,
                            "type": "PLANNER_RESPONSE",
                            "content": "Checks complete.\nHANDOFF VERIFIED\nProceeding.",
                        }
                    )
                    + "\n"
                )
                handle.write('{"step_index": 3, "type": "PLANNER_RESPONSE"')  # truncated trailing line

            detected = conversation_bridge.scan_destination_handshake(transcript)
            self.assertIsNotNone(detected)
            assert detected is not None
            self.assertEqual(detected["status"], "verified")
            self.assertEqual(detected["marker"], "HANDOFF VERIFIED")

            # Also verify regression detection and positional GENERIC tool receipt.
            transcript_reg = conversation_bridge.destination_transcript_path(app_dir, "dest-reg")
            _write_jsonl(
                transcript_reg,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "content": "HANDOFF REGRESSION: branch mismatch",
                    }
                ],
            )
            reg = conversation_bridge.scan_destination_handshake(transcript_reg)
            self.assertIsNotNone(reg)
            assert reg is not None
            self.assertEqual(reg["status"], "regression")
            self.assertEqual(reg["marker"], "HANDOFF REGRESSION")

            transcript_tool = conversation_bridge.destination_transcript_path(app_dir, "dest-tool")
            _write_jsonl(
                transcript_tool,
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {
                                "name": "run_command",
                                "args": {"CommandLine": "python3 handoff_cli.py report-handshake --status needs-compatible-permissions"},
                            }
                        ],
                        "content": "",
                    },
                    {
                        "step_index": 1,
                        "type": "GENERIC",
                        "content": json.dumps(
                            {
                                "command": "report-handshake",
                                "status": "needs-compatible-permissions",
                                "lifecycle_state": "HANDOFF_NEEDS_COMPATIBLE_PERMISSIONS",
                            }
                        ),
                    },
                ],
            )
            tool_res = conversation_bridge.scan_destination_handshake(transcript_tool)
            self.assertIsNotNone(tool_res)
            assert tool_res is not None
            self.assertEqual(tool_res["status"], "needs-compatible-permissions")
            self.assertEqual(tool_res["marker"], "HANDOFF NEEDS COMPATIBLE PERMISSIONS")

            # Also verify transcript_full.jsonl fallback for truncated PLANNER_RESPONSE content.
            transcript_trunc = conversation_bridge.destination_transcript_path(app_dir, "dest-trunc")
            _write_jsonl(
                transcript_trunc,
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
                transcript_trunc.parent / "transcript_full.jsonl",
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "content": "Full response.\nHANDOFF GOAL UNVERIFIED\nCannot migrate daemon.",
                    }
                ],
            )
            trunc_res = conversation_bridge.scan_destination_handshake(transcript_trunc)
            self.assertIsNotNone(trunc_res)
            assert trunc_res is not None
            self.assertEqual(trunc_res["status"], "goal-unverified")
            self.assertEqual(trunc_res["marker"], "HANDOFF GOAL UNVERIFIED")

    def test_await_handshake_wakes_immediately_from_persisted_state_and_merges_without_clobbering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"
            handoff_id = "h-merge-1"
            dest_id = "dest-wake-1"

            self.mock_server.conversations[dest_id] = {
                "id": dest_id,
                "metadata": {"projectId": "proj-1"},
                "annotations": {"title": "Handoff: Merge", "pinned": False, "archived": False},
                "state": {"runState": "RUN_STATE_RUNNING"},
            }

            state_path = handoff_core.handoff_state_path(data_dir, handoff_id)
            handoff_core.locked_update_json(
                state_path,
                lambda _: {
                    "handoff_id": handoff_id,
                    "source_id": "src-1",
                    "destination_id": dest_id,
                    "lifecycle_state": "VISIBILITY_VERIFIED",
                    "source_custom_field": "must-survive",
                },
            )

            def _writer() -> None:
                time.sleep(0.1)
                handoff_core.locked_update_json(
                    state_path,
                    lambda s: {
                        **s,
                        "handshake_report": {
                            "status": "verified",
                            "permissions_verified": True,
                            "goal_continuity_verified": True,
                        },
                        "destination_note": "also-must-survive",
                    },
                )

            writer_thread = threading.Thread(target=_writer, daemon=True)
            writer_thread.start()

            t0 = time.monotonic()
            res = conversation_bridge.await_handshake(
                self.client,
                handoff_id=handoff_id,
                destination_id=dest_id,
                data_dir=data_dir,
                app_data_dir=app_dir,
                timeout_sec=10.0,
                poll_interval=2.0,
            )
            elapsed = time.monotonic() - t0
            writer_thread.join(timeout=2.0)

            self.assertLess(elapsed, 1.0)
            self.assertEqual(res["lifecycle_state"], "HANDSHAKE_VERIFIED")
            self.assertEqual(res["handshake_status"], "verified")
            self.assertTrue(res["verified"])

            persisted = handoff_core.read_json_safe(state_path)
            self.assertEqual(persisted["source_custom_field"], "must-survive")
            self.assertEqual(persisted["destination_note"], "also-must-survive")
            self.assertEqual(persisted["lifecycle_state"], "HANDSHAKE_VERIFIED")

    def test_await_handshake_returns_handshake_missing_when_idle_without_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"
            handoff_id = "h-missing-1"
            dest_id = "dest-idle-1"

            self.mock_server.conversations[dest_id] = {
                "id": dest_id,
                "metadata": {"projectId": "proj-1"},
                "annotations": {"title": "Handoff: Missing", "pinned": False, "archived": False},
                "state": {"runState": "RUN_STATE_IDLE"},
            }
            transcript = conversation_bridge.destination_transcript_path(app_dir, dest_id)
            _write_jsonl(
                transcript,
                [
                    {"step_index": 0, "type": "USER_INPUT", "content": "Sensitive prompt text"},
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "content": "Secret prose without marker.",
                    },
                ],
            )

            res = conversation_bridge.await_handshake(
                self.client,
                handoff_id=handoff_id,
                destination_id=dest_id,
                data_dir=data_dir,
                app_data_dir=app_dir,
                timeout_sec=5.0,
                poll_interval=0.05,
            )
            self.assertEqual(res["status"], "handshake-missing")
            self.assertFalse(res["verified"])
            self.assertNotIn("Secret prose", json.dumps(res))
            self.assertNotIn("Sensitive prompt", json.dumps(res))

    def test_wait_for_source_archive_requires_independent_get_conversation_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            handoff_id = "h-archive-1"
            source_id = "src-arch-1"

            self.mock_server.conversations[source_id] = {
                "id": source_id,
                "metadata": {"projectId": "proj-1"},
                "annotations": {"title": "Source", "archived": False},
                "state": {"runState": "RUN_STATE_IDLE"},
            }
            state_path = handoff_core.handoff_state_path(data_dir, handoff_id)
            handoff_core.locked_update_json(
                state_path,
                lambda _: {
                    "handoff_id": handoff_id,
                    "source_id": source_id,
                    "lifecycle_state": "SOURCE_ARCHIVED_CONFIRMED",
                    "preserve_me": "keep",
                },
            )

            # Persisted state says SOURCE_ARCHIVED_CONFIRMED, but GetConversation still says archived=False -> must time out with proceed=False.
            fail_res = conversation_bridge.wait_for_source_archive(
                self.client,
                handoff_id=handoff_id,
                source_id=source_id,
                data_dir=data_dir,
                timeout_sec=0.2,
                poll_interval=0.05,
            )
            self.assertFalse(fail_res["proceed"])
            self.assertEqual(
                fail_res["lifecycle_state"],
                "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE",
            )

            # Now reset persisted state to HANDSHAKE_VERIFIED and update both state & server asynchronously.
            handoff_core.locked_update_json(
                state_path,
                lambda s: {**s, "lifecycle_state": "HANDSHAKE_VERIFIED"},
            )

            def _archiver() -> None:
                time.sleep(0.08)
                with self.mock_server.lock:
                    self.mock_server.conversations[source_id]["annotations"]["archived"] = True
                handoff_core.locked_update_json(
                    state_path,
                    lambda s: {
                        **s,
                        "lifecycle_state": "SOURCE_ARCHIVED_CONFIRMED",
                        "source_archived_confirmed": True,
                    },
                )

            t = threading.Thread(target=_archiver, daemon=True)
            t.start()
            ok_res = conversation_bridge.wait_for_source_archive(
                self.client,
                handoff_id=handoff_id,
                source_id=source_id,
                data_dir=data_dir,
                timeout_sec=2.0,
                poll_interval=0.05,
            )
            t.join(timeout=2.0)

            self.assertTrue(ok_res["proceed"])
            self.assertTrue(ok_res["source_archived_confirmed"])
            self.assertEqual(ok_res["lifecycle_state"], "SOURCE_ARCHIVED_CONFIRMED")
            persisted = handoff_core.read_json_safe(state_path)
            self.assertEqual(persisted["preserve_me"], "keep")

    def test_wait_for_source_archive_throttles_rpc_after_state_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            handoff_id = "h-throttle-1"
            source_id = "src-throttle-1"

            self.mock_server.conversations[source_id] = {
                "id": source_id,
                "metadata": {"projectId": "proj-1"},
                "annotations": {"title": "Source", "archived": False},
                "state": {"runState": "RUN_STATE_IDLE"},
            }
            state_path = handoff_core.handoff_state_path(data_dir, handoff_id)
            handoff_core.locked_update_json(
                state_path,
                lambda _: {
                    "handoff_id": handoff_id,
                    "source_id": source_id,
                    "lifecycle_state": "SOURCE_ARCHIVED_CONFIRMED",
                },
            )

            self.mock_server.requests.clear()
            res = conversation_bridge.wait_for_source_archive(
                self.client,
                handoff_id=handoff_id,
                source_id=source_id,
                data_dir=data_dir,
                timeout_sec=0.35,
                poll_interval=0.25,
            )
            self.assertFalse(res["proceed"])
            get_calls = [
                r for r in self.mock_server.requests if r["method"] == "GetConversation"
            ]
            # With timeout=0.35s and rpc_interval=0.25s, expect at most 2 RPC calls (t=0 and t>=0.25s), not ~7.
            self.assertLessEqual(len(get_calls), 2)

    def test_await_handshake_survives_transient_conversation_service_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"
            handoff_id = "h-transient-1"
            dest_id = "dest-transient-1"  # Not registered in mock_server initially -> 404

            state_path = handoff_core.handoff_state_path(data_dir, handoff_id)
            handoff_core.locked_update_json(
                state_path,
                lambda _: {
                    "handoff_id": handoff_id,
                    "source_id": "src-1",
                    "destination_id": dest_id,
                    "lifecycle_state": "VISIBILITY_VERIFIED",
                },
            )

            def _recover_and_report() -> None:
                time.sleep(0.12)
                handoff_core.locked_update_json(
                    state_path,
                    lambda s: {**s, "handshake_status": "verified"},
                )

            t = threading.Thread(target=_recover_and_report, daemon=True)
            t.start()
            res = conversation_bridge.await_handshake(
                self.client,
                handoff_id=handoff_id,
                destination_id=dest_id,
                data_dir=data_dir,
                app_data_dir=app_dir,
                timeout_sec=2.0,
                poll_interval=0.05,
            )
            t.join(timeout=2.0)

            self.assertEqual(res["status"], "verified")
            self.assertEqual(res["lifecycle_state"], "HANDSHAKE_VERIFIED")
            get_calls = [
                r for r in self.mock_server.requests if r["method"] == "GetConversation"
            ]
            self.assertGreaterEqual(len(get_calls), 1)

            # PermissionDeniedError must still propagate immediately.
            handoff_core.locked_update_json(
                state_path,
                lambda s: {
                    "handoff_id": handoff_id,
                    "destination_id": dest_id,
                    "lifecycle_state": "VISIBILITY_VERIFIED",
                },
            )
            self.mock_server.force_403_methods.add("GetConversation")
            with self.assertRaises(conversation_bridge.PermissionDeniedError):
                conversation_bridge.await_handshake(
                    self.client,
                    handoff_id=handoff_id,
                    destination_id=dest_id,
                    data_dir=data_dir,
                    app_data_dir=app_dir,
                    timeout_sec=0.5,
                    poll_interval=0.05,
                )

    def test_verify_visibility_handles_list_conversations_500_and_propagates_403(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            dest_id = "dest-list-err-1"
            self.mock_server.conversations[dest_id] = {
                "id": dest_id,
                "metadata": {"projectId": "proj-1"},
                "annotations": {"title": "Handoff: Clean", "pinned": False, "archived": False},
                "state": {"runState": "RUN_STATE_RUNNING"},
            }
            transcript = conversation_bridge.destination_transcript_path(app_dir, dest_id)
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
            self.assertEqual(res["lifecycle_state"], "HANDOFF_VISIBILITY_UNVERIFIED")
            self.assertFalse(res["listed"])
            self.assertTrue(res["transcript_exists"])
            self.assertEqual(res["title"], "Handoff: Clean")
            self.assertTrue(
                any(
                    "visibility_rpc_error: list_conversations_failed:" in b
                    for b in res["visibility_blockers"]
                ),
                res["visibility_blockers"],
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

    def test_await_handshake_clamps_timeout_to_max_wait_seconds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"
            fake_now = [1000.0]

            def _fake_monotonic() -> float:
                return fake_now[0]

            def _fake_sleep(seconds: float) -> None:
                fake_now[0] += max(0.0, seconds)

            with (
                mock.patch.object(conversation_bridge.time, "monotonic", side_effect=_fake_monotonic),
                mock.patch.object(conversation_bridge.time, "sleep", side_effect=_fake_sleep),
            ):
                res_await = conversation_bridge.await_handshake(
                    None,
                    handoff_id="h-clamp-1",
                    destination_id="dest-clamp-1",
                    data_dir=data_dir,
                    app_data_dir=app_dir,
                    timeout_sec=300.0,
                    poll_interval=10.0,
                )
            self.assertEqual(res_await["status"], "timeout")
            self.assertEqual(res_await["elapsed_sec"], conversation_bridge.MAX_WAIT_SECONDS)
            self.assertAlmostEqual(fake_now[0] - 1000.0, conversation_bridge.MAX_WAIT_SECONDS, places=6)

            fake_now[0] = 2000.0
            with (
                mock.patch.object(conversation_bridge.time, "monotonic", side_effect=_fake_monotonic),
                mock.patch.object(conversation_bridge.time, "sleep", side_effect=_fake_sleep),
            ):
                res_arch = conversation_bridge.wait_for_source_archive(
                    self.client,
                    handoff_id="h-clamp-2",
                    source_id="src-clamp-2",
                    data_dir=data_dir,
                    timeout_sec=300.0,
                    poll_interval=10.0,
                )
            self.assertFalse(res_arch["proceed"])
            self.assertEqual(res_arch["elapsed_sec"], conversation_bridge.MAX_WAIT_SECONDS)
            self.assertAlmostEqual(fake_now[0] - 2000.0, conversation_bridge.MAX_WAIT_SECONDS, places=6)

    def test_await_handshake_wakes_from_transcript_only_with_u2028_and_partial_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "plugin_data"
            app_dir = root / "app_data"
            handoff_id = "h-tx-only-1"
            dest_id = "dest-tx-only-1"

            state_path = handoff_core.handoff_state_path(data_dir, handoff_id)
            handoff_core.locked_update_json(
                state_path,
                lambda _: {
                    "handoff_id": handoff_id,
                    "source_id": "src-tx-1",
                    "destination_id": dest_id,
                    "lifecycle_state": "VISIBILITY_VERIFIED",
                },
            )
            transcript = conversation_bridge.destination_transcript_path(app_dir, dest_id)
            transcript.parent.mkdir(parents=True, exist_ok=True)
            transcript.write_bytes(
                (
                    json.dumps(
                        {
                            "step_index": 0,
                            "type": "USER_INPUT",
                            "content": "Prompt line\u2028with line sep\u2029and instruction.",
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                ).encode("utf-8")
            )

            def _write_transcript_marker() -> None:
                time.sleep(0.08)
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
                # Append incomplete trailing line ending in partial multi-byte UTF-8 sequence
                partial_utf8_line = b'{"step_index": 2, "type": "PLANNER_RESPONSE", "content": "\xe4\xb8'
                with open(transcript, "ab") as handle:
                    handle.write(valid_line + partial_utf8_line)

            writer = threading.Thread(target=_write_transcript_marker, daemon=True)
            writer.start()
            t0 = time.monotonic()
            res = conversation_bridge.await_handshake(
                None,
                handoff_id=handoff_id,
                destination_id=dest_id,
                data_dir=data_dir,
                app_data_dir=app_dir,
                timeout_sec=5.0,
                poll_interval=0.05,
            )
            elapsed = time.monotonic() - t0
            writer.join(timeout=2.0)

            self.assertLess(elapsed, 1.5)
            self.assertEqual(res["status"], "verified")
            self.assertTrue(res["verified"])
            self.assertEqual(res["source"], "planner_response")
            self.assertEqual(res["lifecycle_state"], "HANDSHAKE_VERIFIED")
            persisted = handoff_core.read_json_safe(state_path)
            self.assertEqual(persisted["lifecycle_state"], "HANDSHAKE_VERIFIED")
            self.assertTrue(persisted["destination_verified"])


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


def _fill_prepared_packet(
    packet_path: Path,
    *,
    goal_status: str = "active",
    archival_auth: str = "authorized per-handoff",
) -> str:
    text = packet_path.read_text(encoding="utf-8")
    replacements = {
        "[FILL: concise goal statement]": "Complete Task 5 CLI and verify E2E handshake.",
        "[FILL: verifiable acceptance criteria]": "- All E2E transaction tests pass cleanly.",
        "[FILL: exact reply language, e.g. English or 中文]": "English",
        "[FILL: explicit locale or time zone, e.g. UTC]": "UTC",
        "[FILL: constraints, invariants, and boundaries]": "- Pure stdlib; never touch .devcontainer/.",
        "[FILL: active|paused|complete|blocked|none|unknown]": goal_status,
        "[FILL: authorized | not-authorized | conditional]": archival_auth,
        "[FILL: open | archive-pending | archived]": "open",
        "[FILL: goal objective]": "Complete Task 5 transaction state machine.",
        "[FILL: authorization basis for continuing goal]": "user-approved plan",
        "[FILL: remaining budget or time/token limits]": "1 session",
        "[FILL: resume policy on handoff]": "continue from Next action after verification",
        "[FILL: authorized scope and evidence]": "workspace read/write granted",
        "[FILL: pending approvals or exclusions]": "none",
        "[FILL: runtime permissions summary]": "standard workspace permissions",
        "[FILL: destination permission compatibility check]": "compatible with source workspace",
        "[FILL: threshold or user request trigger evidence]": "context usage >= 95% with 1 degradation",
        "[FILL: comparable baseline or none]": "none",
        "[FILL: VERIFIED — items verified with exact checks]": "VERIFIED — prepare completed",
        "[FILL: UNVERIFIED — open or unverified items]": "UNVERIFIED — destination handshake pending",
        "[FILL: failed or discarded approaches]": "None observed",
        "[FILL: concrete immediate next action]": "Run destination sentinel and proceed.",
        "[FILL: destination verification sentinel checks]": "Run verify-destination and unit tests.",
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
                    t_path = conversation_bridge.destination_transcript_path(self.app_dir, cid)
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
        src_transcript = conversation_bridge.destination_transcript_path(self.app_dir, source_id)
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

    def test_full_e2e_prepare_validate_dispatch_await_report_close_source(self) -> None:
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
                "Complete Task 5 CLI",
                "--goal-status",
                "active",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_prep, 0, e_prep)
        prep = json.loads(o_prep)
        pkt_path = Path(prep["backup_packet_path"])
        _fill_prepared_packet(pkt_path, goal_status="active")

        # 2. validate
        c_val, o_val, e_val = _run_cli(["validate", str(pkt_path)], env_overrides=self.env)
        self.assertEqual(c_val, 0, e_val)
        self.assertTrue(json.loads(o_val)["valid"])

        # 3. dispatch
        c_disp, o_disp, e_disp = _run_cli(
            [
                "dispatch",
                str(pkt_path),
                "--handoff-id",
                "hoff-e2e-1",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--archival-authorized",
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
        self.assertEqual(disp["lifecycle_state"], "VISIBILITY_VERIFIED")
        self.assertTrue(disp["title"].startswith("Handoff: "))
        self.assertEqual(disp["link"], f"[{disp['title']}](conversation://{dest_id})")

        create_reqs = [r for r in self.mock_server.requests if r["method"] == "CreateConversation"]
        self.assertEqual(len(create_reqs), 1)
        self.assertNotIn("model", create_reqs[0]["body"])
        self.assertEqual(create_reqs[0]["body"]["tags"], ["context-handoff", "chain:chain-e2e-1"])
        prompt_sent = create_reqs[0]["body"]["prompt"][0]["text"]
        self.assertIn("hoff-e2e-1", prompt_sent)
        self.assertIn("Complete Task 5 CLI", prompt_sent)
        self.assertIn("Complete Task 5 transaction state machine.", prompt_sent)
        self.assertIn(str(pkt_path), prompt_sent)
        self.assertIn("NEVER", prompt_sent.upper())

        # Verify chain ledger recorded timestamp
        chain_data = handoff_core.read_json_safe(
            handoff_core.chain_state_path(self.data_dir, "chain-e2e-1")
        )
        self.assertIn("last_handoff_at", chain_data)

        # 4. Concurrent source await-handshake + destination verify-destination & report-handshake --wait-source-archive
        dest_result_holder: list[tuple[int, str, str]] = []

        def _dest_worker() -> None:
            time.sleep(0.08)
            c_vd, o_vd, e_vd = _run_cli(
                [
                    "verify-destination",
                    "--handoff-id",
                    "hoff-e2e-1",
                    "--cwd",
                    str(repo),
                    "--workspace-root",
                    str(repo),
                ],
                env_overrides=self.env,
            )
            if c_vd != 0:
                dest_result_holder.append((c_vd, o_vd, e_vd))
                return
            c_rh, o_rh, e_rh = _run_cli(
                [
                    "report-handshake",
                    "--handoff-id",
                    "hoff-e2e-1",
                    "--status",
                    "verified",
                    "--permissions-verified",
                    "--goal-continuity-verified",
                    "--wait-source-archive",
                    "--timeout",
                    "5.0",
                    "--poll-interval",
                    "0.05",
                ],
                env_overrides=self.env,
            )
            dest_result_holder.append((c_rh, o_rh, e_rh))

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
        self.assertEqual(await_res["lifecycle_state"], "HANDSHAKE_VERIFIED")
        self.assertTrue(await_res["verified"])

        # 5. Source executes close-source while destination is waiting on --wait-source-archive
        c_close, o_close, e_close = _run_cli(
            ["close-source", "--handoff-id", "hoff-e2e-1", "--authorized"],
            env_overrides=self.env,
        )
        self.assertEqual(c_close, 0, f"stderr={e_close} stdout={o_close}")
        close_res = json.loads(o_close)
        self.assertTrue(close_res["archived_confirmed"])
        self.assertEqual(close_res["lifecycle_state"], "SOURCE_ARCHIVED_CONFIRMED")
        self.assertFalse(
            handoff_core.session_state_path(self.data_dir, source_id).exists(),
            "Source session health state must be removed on confirmed archive",
        )

        dest_thread.join(timeout=5.0)
        self.assertEqual(len(dest_result_holder), 1)
        c_rh, o_rh, e_rh = dest_result_holder[0]
        self.assertEqual(c_rh, 0, f"stderr={e_rh} stdout={o_rh}")
        rh_res = json.loads(o_rh)
        self.assertTrue(rh_res["proceed"])
        self.assertTrue(rh_res["source_archived_confirmed"])
        self.assertEqual(rh_res["lifecycle_state"], "SOURCE_ARCHIVED_CONFIRMED")

        methods = [r["method"] for r in self.mock_server.requests]
        self.assertIn("UpdateConversation", methods)
        self.assertNotIn("DeleteConversation", methods)

    def test_dispatch_blocks_linked_worktree_with_copyable_packet(self) -> None:
        repo = self.root / "main_repo"
        _init_git_repo(repo)
        wt = self.root / "wt_isolated"
        subprocess.run(
            ["git", "worktree", "add", str(wt), "-b", "wt-isolated"],
            cwd=str(repo),
            check=True,
            capture_output=True,
            text=True,
        )
        source_id = "src-wt-1"
        self._register_source(source_id)

        c_prep, o_prep, _ = _run_cli(
            [
                "prepare",
                "--cwd",
                str(wt),
                "--workspace-root",
                str(repo),
                "--handoff-id",
                "hoff-wt-1",
                "--source-id",
                source_id,
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_prep, 0)
        pkt_path = Path(json.loads(o_prep)["backup_packet_path"])
        filled = _fill_prepared_packet(pkt_path)

        self.mock_server.requests.clear()
        c_disp, o_disp, _ = _run_cli(
            [
                "dispatch",
                str(pkt_path),
                "--handoff-id",
                "hoff-wt-1",
                "--cwd",
                str(wt),
                "--workspace-root",
                str(repo),
            ],
            env_overrides=self.env,
        )
        self.assertNotEqual(c_disp, 0)
        disp = json.loads(o_disp)
        self.assertEqual(disp["lifecycle_state"], "HANDOFF_NEEDS_COMPATIBLE_WORKSPACE")
        self.assertEqual(disp["packet"], filled)
        self.assertEqual(
            [r for r in self.mock_server.requests if r["method"] == "CreateConversation"],
            [],
        )
        self.assertEqual(list(self.mock_server.conversations.keys()), [source_id])

    def test_dispatch_allows_main_checkout_subdirectory(self) -> None:
        repo = self.root / "repo_subdir"
        _init_git_repo(repo)
        subdir = repo / "nested" / "subdir"
        source_id = "src-sub-1"
        self._register_source(source_id, project_id="proj-sub")
        self._start_transcript_materializer(known_source_ids={source_id})

        c_prep, o_prep, _ = _run_cli(
            [
                "prepare",
                "--cwd",
                str(subdir),
                "--workspace-root",
                str(repo),
                "--handoff-id",
                "hoff-sub-1",
                "--source-id",
                source_id,
                "--project-id",
                "proj-sub",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_prep, 0)
        pkt_path = Path(json.loads(o_prep)["backup_packet_path"])
        _fill_prepared_packet(pkt_path)

        c_disp, o_disp, e_disp = _run_cli(
            [
                "dispatch",
                str(pkt_path),
                "--handoff-id",
                "hoff-sub-1",
                "--cwd",
                str(subdir),
                "--workspace-root",
                str(repo),
                "--wait-transcript-sec",
                "2.0",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_disp, 0, f"stderr={e_disp} stdout={o_disp}")
        disp = json.loads(o_disp)
        self.assertTrue(disp["visibility_verified"])
        self.assertEqual(disp["lifecycle_state"], "VISIBILITY_VERIFIED")

    def test_dispatch_blocks_known_incompatible_permission_and_http_403(self) -> None:
        repo = self.root / "repo_perm"
        _init_git_repo(repo)
        source_id = "src-perm-1"
        self._register_source(source_id, project_id="proj-perm")

        # Case A: known incompatible permission preflight
        c_p1, o_p1, _ = _run_cli(
            [
                "prepare",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--handoff-id",
                "hoff-perm-preflight",
                "--source-id",
                source_id,
                "--project-id",
                "proj-perm",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_p1, 0)
        pkt1 = Path(json.loads(o_p1)["backup_packet_path"])
        _fill_prepared_packet(pkt1)

        c_d1, o_d1, _ = _run_cli(
            [
                "dispatch",
                str(pkt1),
                "--handoff-id",
                "hoff-perm-preflight",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--known-incompatible-permission",
                "destination sandbox blocks git push",
            ],
            env_overrides=self.env,
        )
        self.assertNotEqual(c_d1, 0)
        self.assertEqual(
            json.loads(o_d1)["lifecycle_state"],
            "HANDOFF_NEEDS_COMPATIBLE_PERMISSIONS",
        )
        self.assertEqual(
            [r for r in self.mock_server.requests if r["method"] == "CreateConversation"],
            [],
        )
        self.assertEqual(
            handoff_core.read_json_safe(
                handoff_core.handoff_state_path(self.data_dir, "hoff-perm-preflight")
            )["lifecycle_state"],
            "HANDOFF_NEEDS_COMPATIBLE_PERMISSIONS",
        )

        # Case B: HTTP 403 on CreateConversation
        c_p2, o_p2, _ = _run_cli(
            [
                "prepare",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--handoff-id",
                "hoff-perm-403",
                "--source-id",
                source_id,
                "--project-id",
                "proj-perm",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_p2, 0)
        pkt2 = Path(json.loads(o_p2)["backup_packet_path"])
        _fill_prepared_packet(pkt2)

        self.mock_server.force_403_methods.add("CreateConversation")
        c_d2, o_d2, _ = _run_cli(
            [
                "dispatch",
                str(pkt2),
                "--handoff-id",
                "hoff-perm-403",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--wait-transcript-sec",
                "2.0",
            ],
            env_overrides=self.env,
        )
        self.assertNotEqual(c_d2, 0)
        d2 = json.loads(o_d2)
        self.assertEqual(d2["lifecycle_state"], "HANDOFF_NEEDS_COMPATIBLE_PERMISSIONS")
        self.assertIn("packet", d2)
        self.assertEqual(list(self.mock_server.conversations.keys()), [source_id])

    def test_provisional_permission_test_never_claims_verified_or_archives(self) -> None:
        repo = self.root / "repo_prov"
        _init_git_repo(repo)
        source_id = "src-prov-1"
        self._register_source(source_id, project_id="proj-prov")
        self._start_transcript_materializer(known_source_ids={source_id})

        c_prep, o_prep, _ = _run_cli(
            [
                "prepare",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--handoff-id",
                "hoff-prov-1",
                "--source-id",
                source_id,
                "--project-id",
                "proj-prov",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_prep, 0)
        pkt = Path(json.loads(o_prep)["backup_packet_path"])
        _fill_prepared_packet(pkt)

        c_disp, o_disp, e_disp = _run_cli(
            [
                "dispatch",
                str(pkt),
                "--handoff-id",
                "hoff-prov-1",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--provisional-permission-test",
                "--archival-authorized",
                "--wait-transcript-sec",
                "2.0",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_disp, 0, f"stderr={e_disp} stdout={o_disp}")
        disp = json.loads(o_disp)
        self.assertTrue(disp["provisional_mode"])

        c_rh, o_rh, e_rh = _run_cli(
            [
                "report-handshake",
                "--handoff-id",
                "hoff-prov-1",
                "--status",
                "verified",
                "--permissions-verified",
                "--goal-continuity-verified",
                "--wait-source-archive",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_rh, 0, e_rh)
        rh = json.loads(o_rh)
        self.assertEqual(rh["lifecycle_state"], "PROVISIONAL_PERMISSION_TEST_PASSED")
        self.assertEqual(rh["provisional_result"], "PROVISIONAL_PERMISSION_TEST_PASSED")
        self.assertFalse(rh["proceed"])

        # close-source must strictly refuse archival in provisional_mode
        c_close, o_close, _ = _run_cli(
            ["close-source", "--handoff-id", "hoff-prov-1", "--authorized"],
            env_overrides=self.env,
        )
        self.assertNotEqual(c_close, 0)
        close_res = json.loads(o_close)
        self.assertFalse(close_res["archived_confirmed"])
        self.assertFalse(
            self.mock_server.conversations[source_id]["annotations"]["archived"]
        )
        self.assertNotIn(
            "UpdateConversation",
            [r["method"] for r in self.mock_server.requests],
        )

    def test_active_goal_unverified_blocks_source_archival(self) -> None:
        repo = self.root / "repo_goal"
        _init_git_repo(repo)
        source_id = "src-goal-1"
        self._register_source(source_id, project_id="proj-goal")
        self._start_transcript_materializer(known_source_ids={source_id})

        c_prep, o_prep, _ = _run_cli(
            [
                "prepare",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--handoff-id",
                "hoff-goal-1",
                "--source-id",
                source_id,
                "--project-id",
                "proj-goal",
                "--goal-status",
                "active",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_prep, 0)
        pkt = Path(json.loads(o_prep)["backup_packet_path"])
        _fill_prepared_packet(pkt, goal_status="active")

        c_disp, _, e_disp = _run_cli(
            [
                "dispatch",
                str(pkt),
                "--handoff-id",
                "hoff-goal-1",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--archival-authorized",
                "--wait-transcript-sec",
                "2.0",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_disp, 0, e_disp)

        c_rh, o_rh, e_rh = _run_cli(
            [
                "report-handshake",
                "--handoff-id",
                "hoff-goal-1",
                "--status",
                "goal-unverified",
                "--permissions-verified",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_rh, 0, e_rh)
        rh = json.loads(o_rh)
        self.assertEqual(rh["lifecycle_state"], "HANDOFF_GOAL_UNVERIFIED")
        self.assertFalse(rh["goal_continuity_verified"])

        c_await, o_await, _ = _run_cli(
            [
                "await-handshake",
                "--handoff-id",
                "hoff-goal-1",
                "--timeout",
                "2.0",
                "--poll-interval",
                "0.05",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_await, 0)
        await_res = json.loads(o_await)
        self.assertEqual(await_res["status"], "goal-unverified")
        self.assertFalse(await_res["verified"])

        # close-source must block archival and preserve source with HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE + manual fallback
        c_close, o_close, _ = _run_cli(
            ["close-source", "--handoff-id", "hoff-goal-1", "--authorized"],
            env_overrides=self.env,
        )
        self.assertNotEqual(c_close, 0)
        close_res = json.loads(o_close)
        self.assertFalse(close_res["archived_confirmed"])
        self.assertEqual(
            close_res["lifecycle_state"],
            "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE",
        )
        self.assertTrue(close_res["manual_fallback_required"])
        self.assertIn(source_id, close_res["manual_fallback_instructions"])
        self.assertFalse(
            self.mock_server.conversations[source_id]["annotations"]["archived"]
        )

    def test_dispatch_title_normalization_cooldown_portable_and_close_source_fallback_and_idempotency(
        self,
    ) -> None:
        repo = self.root / "repo_extra"
        _init_git_repo(repo)
        source_id = "src-extra-1"
        self._register_source(source_id, project_id="proj-extra")
        self._start_transcript_materializer(known_source_ids={source_id})

        c_p1, o_p1, _ = _run_cli(
            [
                "prepare",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--handoff-id",
                "hoff-extra-1",
                "--chain-id",
                "chain-extra-1",
                "--source-id",
                source_id,
                "--project-id",
                "proj-extra",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_p1, 0)
        pkt1 = Path(json.loads(o_p1)["backup_packet_path"])
        _fill_prepared_packet(pkt1, goal_status="active")

        # Custom title starting with "Handoff:" is preserved verbatim and explicit --model is passed
        c_d1, o_d1, e_d1 = _run_cli(
            [
                "dispatch",
                str(pkt1),
                "--handoff-id",
                "hoff-extra-1",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--title",
                "Handoff: Custom Explicit Title",
                "--model",
                "gemini-4-hydrogen-tiered-high",
                "--archival-authorized",
                "--wait-transcript-sec",
                "2.0",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_d1, 0, e_d1)
        d1 = json.loads(o_d1)
        self.assertEqual(d1["title"], "Handoff: Custom Explicit Title")
        self.assertEqual(
            self.mock_server.requests[-3]["body"].get("model"),
            "gemini-4-hydrogen-tiered-high",
        )

        # Second dispatch in same chain within 60m cooldown is deferred without CreateConversation
        c_p2, o_p2, _ = _run_cli(
            [
                "prepare",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--handoff-id",
                "hoff-extra-2",
                "--chain-id",
                "chain-extra-1",
                "--source-id",
                source_id,
                "--project-id",
                "proj-extra",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_p2, 0)
        pkt2 = Path(json.loads(o_p2)["backup_packet_path"])
        _fill_prepared_packet(pkt2, goal_status="active")

        before_creates = len(
            [r for r in self.mock_server.requests if r["method"] == "CreateConversation"]
        )
        c_d2, o_d2, _ = _run_cli(
            [
                "dispatch",
                str(pkt2),
                "--handoff-id",
                "hoff-extra-2",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--wait-transcript-sec",
                "2.0",
            ],
            env_overrides=self.env,
        )
        self.assertNotEqual(c_d2, 0)
        self.assertEqual(json.loads(o_d2)["decision"], "handoff-deferred")
        self.assertTrue(json.loads(o_d2)["cooldown_active"])
        after_creates = len(
            [r for r in self.mock_server.requests if r["method"] == "CreateConversation"]
        )
        self.assertEqual(before_creates, after_creates)

        # Mark hoff-extra-1 verified, then fail UpdateConversation -> HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE
        c_rh, _, e_rh = _run_cli(
            [
                "report-handshake",
                "--handoff-id",
                "hoff-extra-1",
                "--status",
                "verified",
                "--permissions-verified",
                "--goal-continuity-verified",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_rh, 0, e_rh)

        self.mock_server.force_403_methods.add("UpdateConversation")
        c_cf, o_cf, _ = _run_cli(
            ["close-source", "--handoff-id", "hoff-extra-1", "--authorized"],
            env_overrides=self.env,
        )
        self.assertNotEqual(c_cf, 0)
        cf_obj = json.loads(o_cf)
        self.assertEqual(
            cf_obj["lifecycle_state"],
            "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE",
        )
        self.assertTrue(cf_obj["manual_fallback_required"])
        self.assertIn(source_id, cf_obj["manual_fallback_instructions"])
        self.assertTrue(handoff_core.session_state_path(self.data_dir, source_id).exists())

        # Remove 403 and pre-archive on server -> close-source confirms idempotently and cleans up state
        self.mock_server.force_403_methods.discard("UpdateConversation")
        with self.mock_server.lock:
            self.mock_server.conversations[source_id]["annotations"]["archived"] = True
        c_ci, o_ci, e_ci = _run_cli(
            ["close-source", "--handoff-id", "hoff-extra-1"],
            env_overrides=self.env,
        )
        self.assertEqual(c_ci, 0, e_ci)
        ci_obj = json.loads(o_ci)
        self.assertTrue(ci_obj["archived_confirmed"])
        self.assertTrue(ci_obj["already_archived"])
        self.assertEqual(ci_obj["lifecycle_state"], "SOURCE_ARCHIVED_CONFIRMED")
        self.assertFalse(handoff_core.session_state_path(self.data_dir, source_id).exists())

    def test_close_source_authorized_probe_failure_on_inactive_goal_requires_manual_fallback(
        self,
    ) -> None:
        repo = self.root / "repo_none_goal"
        _init_git_repo(repo)
        source_id = "src-none-1"
        self._register_source(source_id, project_id="proj-none")
        self._start_transcript_materializer(known_source_ids={source_id})

        c_prep, o_prep, _ = _run_cli(
            [
                "prepare",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--handoff-id",
                "hoff-none-1",
                "--source-id",
                source_id,
                "--project-id",
                "proj-none",
                "--goal-status",
                "none",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_prep, 0)
        pkt = Path(json.loads(o_prep)["backup_packet_path"])
        _fill_prepared_packet(pkt, goal_status="none", archival_auth="authorized per-handoff")

        c_disp, _, e_disp = _run_cli(
            [
                "dispatch",
                str(pkt),
                "--handoff-id",
                "hoff-none-1",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--wait-transcript-sec",
                "2.0",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_disp, 0, e_disp)

        c_rh, _, e_rh = _run_cli(
            [
                "report-handshake",
                "--handoff-id",
                "hoff-none-1",
                "--status",
                "verified",
                "--permissions-verified",
                "--goal-continuity-verified",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_rh, 0, e_rh)

        # Control: unauthorized close-source on inactive Goal="none" safely skips with exit 0
        c_unauth, o_unauth, e_unauth = _run_cli(
            ["close-source", "--handoff-id", "hoff-none-1"],
            env_overrides=self.env,
        )
        self.assertEqual(c_unauth, 0, e_unauth)
        unauth_obj = json.loads(o_unauth)
        self.assertEqual(unauth_obj["lifecycle_state"], "DESTINATION_VERIFIED")
        self.assertFalse(unauth_obj["manual_fallback_required"])

        # Authorized close-source when GetConversation fails with 403 must exit 1 with manual fallback
        self.mock_server.force_403_methods.add("GetConversation")
        c_403, o_403, _ = _run_cli(
            ["close-source", "--handoff-id", "hoff-none-1", "--authorized"],
            env_overrides=self.env,
        )
        self.assertNotEqual(c_403, 0)
        obj_403 = json.loads(o_403)
        self.assertFalse(obj_403["archived_confirmed"])
        self.assertEqual(
            obj_403["lifecycle_state"],
            "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE",
        )
        self.assertTrue(obj_403["manual_fallback_required"])
        self.assertIn(source_id, obj_403["manual_fallback_instructions"])
        self.assertTrue(handoff_core.session_state_path(self.data_dir, source_id).exists())

        # Also test connection failure when LS address is missing/unavailable
        self.mock_server.force_403_methods.discard("GetConversation")
        no_addr_env = dict(self.env, ANTIGRAVITY_LS_ADDRESS="")
        c_conn, o_conn, _ = _run_cli(
            ["close-source", "--handoff-id", "hoff-none-1", "--authorized"],
            env_overrides=no_addr_env,
        )
        self.assertNotEqual(c_conn, 0)
        obj_conn = json.loads(o_conn)
        self.assertEqual(
            obj_conn["lifecycle_state"],
            "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE",
        )
        self.assertTrue(obj_conn["manual_fallback_required"])
        self.assertIn(source_id, obj_conn["manual_fallback_instructions"])

    def test_dispatch_handles_list_conversations_500_as_visibility_unverified(self) -> None:
        repo = self.root / "repo_list_500"
        _init_git_repo(repo)
        source_id = "src-500-1"
        self._register_source(source_id, project_id="proj-500")
        self._start_transcript_materializer(known_source_ids={source_id})

        outer = self

        class _FlakyListHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length).decode("utf-8")
                body = json.loads(raw_body) if raw_body else {}
                method = self.path.rsplit("/", 1)[-1]
                if method == "CreateConversation":
                    conv = {
                        "id": "dest-500-created",
                        "metadata": {"projectId": body.get("projectId", "")},
                        "annotations": {"title": body.get("title", ""), "archived": False, "pinned": False},
                        "state": {"runState": "RUN_STATE_RUNNING"},
                    }
                    with outer.mock_server.lock:
                        outer.mock_server.conversations["dest-500-created"] = conv
                    payload = json.dumps({"conversation": conv}).encode("utf-8")
                    status = 200
                elif method == "ListConversations":
                    payload = json.dumps({"code": "internal", "message": "HTTP 500 boom"}).encode("utf-8")
                    status = 500
                else:
                    payload = json.dumps({"code": "not_found", "message": "not found"}).encode("utf-8")
                    status = 404
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        flaky_server = ThreadingHTTPServer(("127.0.0.1", 0), _FlakyListHandler)
        flaky_thread = threading.Thread(target=flaky_server.serve_forever, daemon=True)
        flaky_thread.start()

        def _close_flaky() -> None:
            flaky_server.shutdown()
            flaky_server.server_close()
            flaky_thread.join(timeout=2.0)

        self.addCleanup(_close_flaky)
        flaky_addr = f"127.0.0.1:{flaky_server.server_address[1]}"
        flaky_env = dict(self.env, ANTIGRAVITY_LS_ADDRESS=flaky_addr)

        c_prep, o_prep, _ = _run_cli(
            [
                "prepare",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--handoff-id",
                "hoff-500-1",
                "--source-id",
                source_id,
                "--project-id",
                "proj-500",
            ],
            env_overrides=flaky_env,
        )
        self.assertEqual(c_prep, 0)
        pkt = Path(json.loads(o_prep)["backup_packet_path"])
        filled = _fill_prepared_packet(pkt, goal_status="none")

        c_disp, o_disp, err_disp = _run_cli(
            [
                "dispatch",
                str(pkt),
                "--handoff-id",
                "hoff-500-1",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--wait-transcript-sec",
                "2.0",
            ],
            env_overrides=flaky_env,
        )
        self.assertEqual(c_disp, 1)
        self.assertEqual(err_disp, "")
        disp_obj = json.loads(o_disp)
        self.assertEqual(disp_obj["destination_id"], "dest-500-created")
        self.assertEqual(disp_obj["lifecycle_state"], "HANDOFF_VISIBILITY_UNVERIFIED")
        self.assertFalse(disp_obj["visibility_verified"])
        self.assertIn("conversation://dest-500-created", disp_obj["link"])
        self.assertEqual(disp_obj["packet"], filled)
        self.assertTrue(
            any("visibility_rpc_error" in b for b in disp_obj["visibility_blockers"])
        )
        self.assertTrue(
            any("list_conversations_failed" in b for b in disp_obj["visibility_blockers"])
        )
        self.assertIn("visibility", disp_obj)
        self.assertTrue(disp_obj["visibility"]["transcript_exists"])

        persisted = handoff_core.read_json_safe(
            handoff_core.handoff_state_path(self.data_dir, "hoff-500-1")
        )
        self.assertEqual(persisted["lifecycle_state"], "HANDOFF_VISIBILITY_UNVERIFIED")
        self.assertFalse(persisted["visibility_verified"])

    def test_dispatch_includes_recovery_packet_when_visibility_unverified_without_rpc_exception(
        self,
    ) -> None:
        repo = self.root / "repo_vis_missing_list"
        _init_git_repo(repo)
        source_id = "src-vis-rec-1"
        self._register_source(source_id, project_id="proj-vis-rec")
        self._start_transcript_materializer(known_source_ids={source_id})

        # Force ListConversations HTTP 200 to omit the newly created conversation.
        self.mock_server.list_pages = [[]]

        c_prep, o_prep, _ = _run_cli(
            [
                "prepare",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--handoff-id",
                "hoff-vis-rec-1",
                "--source-id",
                source_id,
                "--project-id",
                "proj-vis-rec",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_prep, 0)
        pkt = Path(json.loads(o_prep)["backup_packet_path"])
        filled = _fill_prepared_packet(pkt, goal_status="none")

        c_disp, o_disp, err_disp = _run_cli(
            [
                "dispatch",
                str(pkt),
                "--handoff-id",
                "hoff-vis-rec-1",
                "--cwd",
                str(repo),
                "--workspace-root",
                str(repo),
                "--wait-transcript-sec",
                "1.0",
            ],
            env_overrides=self.env,
        )
        self.assertEqual(c_disp, 1)
        self.assertEqual(err_disp, "")
        disp_obj = json.loads(o_disp)
        self.assertFalse(disp_obj["visibility_verified"])
        self.assertEqual(disp_obj["lifecycle_state"], "HANDOFF_VISIBILITY_UNVERIFIED")
        self.assertEqual(disp_obj["packet"], filled)
        self.assertIn("destination_not_in_list: not found in ListConversations", disp_obj["visibility_blockers"])


if __name__ == "__main__":
    unittest.main()
