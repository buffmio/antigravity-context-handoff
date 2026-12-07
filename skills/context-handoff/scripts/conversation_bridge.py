#!/usr/bin/env python3
"""ConversationService HTTP+JSON client, visibility verifier, and observer-only handshake watcher."""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from handoff_core import (  # noqa: E402
    HANDSHAKE_STATUSES,
    HANDSHAKE_STATUS_TO_MARKER,
    extract_tool_json_objects,
    handoff_state_path,
    load_transcript_full_contents,
    read_json_safe,
    resolve_app_data_dir,
    validate_identifier,
)
from handoff_state import extract_persisted_handshake  # noqa: E402

MAX_WAIT_SECONDS = 60.0
_LOCAL_CHECK_SLICE_SECONDS = 0.05

_MARKER_TO_STATUS: dict[str, str] = {
    marker: status for status, marker in HANDSHAKE_STATUS_TO_MARKER.items()
}
_MARKER_LINE_RE = re.compile(
    r"^\s*(HANDOFF VERIFIED|HANDOFF REGRESSION|HANDOFF NEEDS COMPATIBLE PERMISSIONS)\b"
)
_CONFIRM_CMD_RE = re.compile(r"\bconfirm\b")


class ConversationServiceError(RuntimeError):
    """Raised when ConversationService communication fails or returns an error."""


class PermissionDeniedError(ConversationServiceError):
    """Raised when ConversationService denies access (HTTP 403 / permission_denied)."""


def _is_permission_denied_text(text: str) -> bool:
    lowered = text.lower()
    return "permission_denied" in lowered or "not allowed for http" in lowered


def _normalize_base_url(address: str) -> str:
    clean = address.strip().rstrip("/")
    if not clean:
        return ""
    if clean.startswith(("http://", "https://")):
        return clean
    return f"http://{clean}"


class ConversationClient:
    """Pure-stdlib Connect HTTP+JSON client for Antigravity ConversationService."""

    def __init__(
        self,
        address: str | None = None,
        csrf_token: str | None = None,
        timeout: float = 15.0,
    ) -> None:
        raw_addr = (
            address
            if address is not None
            else os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
        )
        raw_csrf = (
            csrf_token
            if csrf_token is not None
            else os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
        )
        self.address = raw_addr.strip()
        self.base_url = _normalize_base_url(self.address)
        self.csrf_token = raw_csrf.strip()
        self.timeout = float(timeout)
        if self.timeout <= 0:
            raise ValueError("timeout must be positive")

    def _call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.base_url:
            raise ConversationServiceError("ANTIGRAVITY_LS_ADDRESS is not configured")

        url = f"{self.base_url}/product.v1.ConversationService/{method}"
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": self.csrf_token,
        }
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")

        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw_resp = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except OSError:
                detail = str(exc)
            finally:
                exc.close()
            if exc.code == 403 or _is_permission_denied_text(detail):
                raise PermissionDeniedError(
                    f"{method} permission denied (HTTP {exc.code}): {detail}"
                ) from exc
            raise ConversationServiceError(
                f"{method} failed with HTTP {exc.code}: {detail}"
            ) from exc
        except urllib.error.URLError as exc:
            reason = str(exc.reason)
            if _is_permission_denied_text(reason):
                raise PermissionDeniedError(f"{method} permission denied: {reason}") from exc
            raise ConversationServiceError(f"{method} connection error: {reason}") from exc
        except (OSError, TimeoutError) as exc:
            raise ConversationServiceError(f"{method} I/O error: {exc}") from exc

        try:
            parsed = json.loads(raw_resp) if raw_resp.strip() else {}
        except json.JSONDecodeError as exc:
            raise ConversationServiceError(
                f"{method} returned invalid JSON: {exc}"
            ) from exc

        if not isinstance(parsed, dict):
            raise ConversationServiceError(
                f"{method} returned non-object JSON response"
            )

        code = str(parsed.get("code", "")).lower()
        msg = str(parsed.get("message", ""))
        if code == "permission_denied" or _is_permission_denied_text(msg):
            raise PermissionDeniedError(f"{method} permission denied: {msg or code}")

        return parsed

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
        """Create a new conversation and submit its initial prompt."""
        payload: dict[str, Any] = {"title": title}
        if prompt_text:
            payload["prompt"] = [{"text": prompt_text}]
        if project_id:
            payload["projectId"] = project_id
        if environment_id:
            payload["environmentId"] = environment_id
        if tags is not None:
            payload["tags"] = list(tags)
        if model:
            payload["model"] = model

        resp = self._call("CreateConversation", payload)
        conv = resp.get("conversation", resp)
        if not isinstance(conv, dict):
            raise ConversationServiceError("CreateConversation returned invalid conversation")
        return conv

    def list_conversations(
        self,
        *,
        project_id: str | None = None,
        include_archived: bool = False,
        page_size: int = 50,
        max_pages: int = 10,
    ) -> list[dict[str, Any]]:
        """List conversations across up to max_pages pages."""
        results: list[dict[str, Any]] = []
        page_token: str | None = None

        for _ in range(max(1, int(max_pages))):
            payload: dict[str, Any] = {
                "pageSize": int(page_size),
                "includeArchived": bool(include_archived),
            }
            if project_id:
                payload["projectId"] = project_id
            if page_token:
                payload["pageToken"] = page_token

            resp = self._call("ListConversations", payload)
            raw_items = resp.get("conversations", [])
            if not isinstance(raw_items, list):
                raise ConversationServiceError("ListConversations 'conversations' must be a list")
            for item in raw_items:
                if isinstance(item, dict):
                    results.append(item)

            next_token = resp.get("nextPageToken")
            if not isinstance(next_token, str) or not next_token or next_token == page_token:
                break
            page_token = next_token

        return results

    def get_conversation(self, conversation_id: str) -> dict[str, Any]:
        """Fetch a single conversation by ID."""
        clean_id = validate_identifier(conversation_id, "conversation_id")
        resp = self._call("GetConversation", {"conversationId": clean_id})
        conv = resp.get("conversation", resp)
        if not isinstance(conv, dict):
            raise ConversationServiceError("GetConversation returned invalid conversation")
        return conv

    def archive_conversation(self, conversation_id: str) -> dict[str, Any]:
        """Archive a conversation via UpdateConversation without deleting it."""
        clean_id = validate_identifier(conversation_id, "conversation_id")
        resp = self._call(
            "UpdateConversation",
            {
                "conversationId": clean_id,
                "annotations": {"archived": True},
            },
        )
        conv = resp.get("conversation", resp)
        if not isinstance(conv, dict):
            raise ConversationServiceError("UpdateConversation returned invalid conversation")
        return conv


def conversation_transcript_path(app_data_dir: Path, conversation_id: str) -> Path:
    """Return the exact Antigravity transcript.jsonl path for a conversation ID."""
    clean_id = validate_identifier(conversation_id, "conversation_id")
    base = resolve_app_data_dir(app_data_dir)
    return base / "brain" / clean_id / ".system_generated" / "logs" / "transcript.jsonl"


def verify_destination_visibility(
    client: ConversationClient,
    *,
    destination_id: str,
    expected_title: str,
    expected_project_id: str | None,
    app_data_dir: Path,
    wait_transcript_sec: float = 5.0,
) -> dict[str, Any]:
    """Verify destination is listed, unpinned, unarchived, accurately titled, and reachable."""
    dest_id = validate_identifier(destination_id, "conversation_id")
    blockers: list[str] = []

    listed_found = False
    try:
        listed_items = client.list_conversations(
            project_id=expected_project_id,
            include_archived=False,
        )
    except PermissionDeniedError:
        raise
    except ConversationServiceError as exc:
        blockers.append(f"visibility_rpc_error: list_conversations_failed: {exc}")
    else:
        for item in listed_items:
            if item.get("id") == dest_id:
                listed_found = True
                break
        if not listed_found:
            blockers.append("destination_not_in_list: not found in ListConversations")

    actual_title: Any = None
    pinned = False
    archived = False
    actual_project_id: Any = None

    try:
        conv = client.get_conversation(dest_id)
    except PermissionDeniedError:
        raise
    except ConversationServiceError as exc:
        blockers.append(f"get_conversation_failed: {exc}")
    else:
        annotations = conv.get("annotations")
        if not isinstance(annotations, dict):
            annotations = {}
        metadata = conv.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}

        actual_title = annotations.get("title")
        if actual_title != expected_title:
            blockers.append(
                f"title_mismatch: expected {expected_title!r}, got {actual_title!r}"
            )

        pinned = bool(annotations.get("pinned", False))
        if pinned:
            blockers.append("destination_is_pinned: annotations.pinned must be false")

        archived = bool(annotations.get("archived", False))
        if archived:
            blockers.append("destination_is_archived: annotations.archived must be false")

        actual_project_id = metadata.get("projectId")
        expected_proj_norm = (
            expected_project_id.strip() if isinstance(expected_project_id, str) else ""
        )
        actual_proj_norm = (
            actual_project_id.strip() if isinstance(actual_project_id, str) else ""
        )
        if expected_proj_norm and actual_proj_norm != expected_proj_norm:
            blockers.append(
                f"project_id_mismatch: expected {expected_proj_norm!r}, got {actual_project_id!r}"
            )

    transcript_path = conversation_transcript_path(app_data_dir, dest_id)
    wait_budget = max(0.0, float(wait_transcript_sec))
    deadline = time.monotonic() + wait_budget
    transcript_exists = transcript_path.is_file()
    while not transcript_exists and time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_LOCAL_CHECK_SLICE_SECONDS, remaining))
        transcript_exists = transcript_path.is_file()

    if not transcript_exists:
        blockers.append(f"transcript_missing: {transcript_path}")

    verified = len(blockers) == 0
    return {
        "visibility_verified": verified,
        "destination_id": dest_id,
        "listed": listed_found,
        "title": actual_title,
        "pinned": pinned,
        "archived": archived,
        "project_id": actual_project_id,
        "transcript_path": str(transcript_path),
        "transcript_exists": transcript_exists,
        "visibility_blockers": blockers,
    }


def _resolve_step_content(
    step: dict[str, Any],
    transcript_path: Path,
    full_contents: dict[int, str] | None,
) -> tuple[Any, dict[int, str] | None]:
    content = step.get("content")
    truncated = step.get("truncated_fields")
    if isinstance(truncated, list) and "content" in truncated:
        if full_contents is None:
            full_contents = load_transcript_full_contents(transcript_path, strict=False)
        idx = step.get("step_index")
        if type(idx) is int and idx in full_contents:
            content = full_contents[idx]
    return content, full_contents


def _iter_transcript_steps(transcript_path: Path) -> list[dict[str, Any]]:
    """Read valid JSON object steps from transcript_path, skipping incomplete trailing lines."""
    if not transcript_path.is_file():
        return []
    raw_lines = transcript_path.read_text(encoding="utf-8", errors="replace").split("\n")
    last_non_empty = -1
    for idx, line in enumerate(raw_lines):
        if line.strip():
            last_non_empty = idx

    steps: list[dict[str, Any]] = []
    for idx, line in enumerate(raw_lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            if idx == last_non_empty:
                break
            continue
        if isinstance(obj, dict):
            steps.append(obj)
    return steps


def scan_destination_handshake(transcript_path: Path) -> dict[str, Any] | None:
    """Scan PLANNER_RESPONSE markers and confirm tool JSON outputs, ignoring user/system steps."""
    target = Path(transcript_path)
    steps = _iter_transcript_steps(target)
    if not steps:
        return None

    pending_tool_calls: list[dict[str, Any]] = []
    full_contents: dict[int, str] | None = None
    detected: dict[str, Any] | None = None

    for step in steps:
        step_type = step.get("type")
        upper_type = step_type.strip().upper() if isinstance(step_type, str) else ""

        if upper_type in {"USER_INPUT", "SYSTEM_MESSAGE"}:
            if upper_type == "USER_INPUT":
                pending_tool_calls = []
            continue

        if upper_type == "PLANNER_RESPONSE":
            raw_calls = step.get("tool_calls")
            pending_tool_calls = (
                [c for c in raw_calls if isinstance(c, dict)]
                if isinstance(raw_calls, list)
                else []
            )
            content, full_contents = _resolve_step_content(step, target, full_contents)
            if isinstance(content, str) and content:
                for line in content.splitlines():
                    match = _MARKER_LINE_RE.match(line)
                    if match:
                        marker = match.group(1)
                        marker_status = _MARKER_TO_STATUS[marker]
                        preserve_perms = bool(
                            detected is not None
                            and marker_status == "verified"
                            and detected.get("status") == "verified"
                            and detected.get("permissions_verified") is True
                        )
                        detected = {
                            "status": marker_status,
                            "marker": marker,
                            "source": "planner_response",
                            "permissions_verified": preserve_perms,
                            "step_index": step.get("step_index"),
                        }
            continue

        if upper_type == "GENERIC" and pending_tool_calls:
            call = pending_tool_calls.pop(0)
            if call.get("name") != "run_command":
                continue
            args = call.get("args")
            cmd_line = args.get("CommandLine") if isinstance(args, dict) else None
            if not isinstance(cmd_line, str) or not _CONFIRM_CMD_RE.search(cmd_line):
                continue

            content, full_contents = _resolve_step_content(step, target, full_contents)
            for obj in extract_tool_json_objects(content):
                if obj.get("command") != "confirm":
                    continue
                status = obj.get("status")
                if isinstance(status, str) and status in HANDSHAKE_STATUSES:
                    perms_ok = bool(obj.get("permissions_verified", False)) and status == "verified"
                    detected = {
                        "status": status,
                        "marker": HANDSHAKE_STATUS_TO_MARKER[status],
                        "source": "confirm",
                        "permissions_verified": perms_ok,
                        "step_index": step.get("step_index"),
                    }

    return detected


def _transcript_has_planner_response(transcript_path: Path) -> bool:
    for step in _iter_transcript_steps(transcript_path):
        step_type = step.get("type")
        if isinstance(step_type, str) and step_type.strip().upper() == "PLANNER_RESPONSE":
            return True
    return False


def _transcript_signature(transcript_path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = transcript_path.stat()
    except OSError:
        return None
    full_path = transcript_path.parent / "transcript_full.jsonl"
    try:
        fst = full_path.stat()
        return (st.st_mtime_ns, st.st_size, fst.st_mtime_ns, fst.st_size)
    except OSError:
        return (st.st_mtime_ns, st.st_size, 0, 0)


def await_handshake(
    client: ConversationClient | None,
    *,
    handoff_id: str,
    destination_id: str,
    data_dir: Path,
    app_data_dir: Path,
    timeout_sec: float = 60.0,
    poll_interval: float = 2.0,
) -> dict[str, Any]:
    """Bounded zero-token observer for destination handshake (never mutates handoff state)."""
    dest_id = validate_identifier(destination_id, "conversation_id")
    state_path = handoff_state_path(data_dir, handoff_id)
    dest_transcript = conversation_transcript_path(app_data_dir, dest_id)

    bounded_timeout = min(max(float(timeout_sec), 0.0), MAX_WAIT_SECONDS)
    rpc_interval = max(float(poll_interval), 0.05)

    start = time.monotonic()
    deadline = start + bounded_timeout
    last_rpc_check = -float("inf")
    last_transcript_sig: tuple[int, int, int, int] | None = None
    cached_scan: dict[str, Any] | None = None
    saw_running = False

    def _make_result(
        status: str,
        source: str,
        permissions_verified: bool,
    ) -> dict[str, Any]:
        return {
            "handoff_id": handoff_id,
            "destination_id": dest_id,
            "status": status,
            "source": source,
            "permissions_verified": bool(permissions_verified),
            "elapsed_sec": round(time.monotonic() - start, 3),
        }

    def _check_local_handshake() -> tuple[str, str, bool] | None:
        nonlocal last_transcript_sig, cached_scan
        state = read_json_safe(state_path, default={})
        persisted = extract_persisted_handshake(state)
        if persisted is not None:
            return (
                str(persisted["status"]),
                str(persisted["source"]),
                bool(persisted.get("permissions_verified", False)),
            )

        sig = _transcript_signature(dest_transcript)
        if sig is not None:
            if sig != last_transcript_sig:
                last_transcript_sig = sig
                cached_scan = scan_destination_handshake(dest_transcript)
            if cached_scan is not None:
                return (
                    str(cached_scan["status"]),
                    str(cached_scan["source"]),
                    bool(cached_scan.get("permissions_verified", False)),
                )
        return None

    while True:
        found = _check_local_handshake()
        if found is not None:
            return _make_result(*found)

        now = time.monotonic()
        if client is not None and (now - last_rpc_check) >= rpc_interval:
            last_rpc_check = now
            try:
                conv = client.get_conversation(dest_id)
            except PermissionDeniedError:
                raise
            except ConversationServiceError:
                conv = None

            if conv is not None:
                conv_state = conv.get("state")
                run_state = (
                    conv_state.get("runState") if isinstance(conv_state, dict) else None
                )
                if run_state in {"RUN_STATE_RUNNING", "RUN_STATE_CANCELLING"}:
                    saw_running = True
                elif run_state == "RUN_STATE_IDLE" and (
                    saw_running or _transcript_has_planner_response(dest_transcript)
                ):
                    found_after_idle = _check_local_handshake()
                    if found_after_idle is not None:
                        return _make_result(*found_after_idle)
                    return _make_result("handshake-missing", "run_state_idle", False)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_LOCAL_CHECK_SLICE_SECONDS, rpc_interval, remaining))

    return _make_result("timeout", "timeout", False)
