from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SCRIPTS_DIR = (
    Path(__file__).resolve().parent.parent / "skills" / "context-handoff" / "scripts"
)
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import conversation_bridge  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
