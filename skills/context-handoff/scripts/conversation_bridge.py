#!/usr/bin/env python3
"""ConversationService HTTP+JSON client and zero-token bounded handshake watcher."""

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
    extract_json_objects,
    handoff_state_path,
    locked_update_json,
    read_json_safe,
    resolve_app_data_dir,
    utc_now_iso,
)

MAX_WAIT_SECONDS = 60.0
_LOCAL_CHECK_SLICE_SECONDS = 0.05

_MARKER_TO_STATUS: dict[str, str] = {
    "HANDOFF VERIFIED": "verified",
    "HANDOFF REGRESSION": "regression",
    "HANDOFF NEEDS COMPATIBLE PERMISSIONS": "needs-compatible-permissions",
    "HANDOFF GOAL UNVERIFIED": "goal-unverified",
}
_STATUS_TO_MARKER: dict[str, str] = {v: k for k, v in _MARKER_TO_STATUS.items()}
_STATUS_TO_LIFECYCLE: dict[str, str] = {
    "verified": "HANDSHAKE_VERIFIED",
    "regression": "HANDOFF_REGRESSION",
    "needs-compatible-permissions": "HANDOFF_NEEDS_COMPATIBLE_PERMISSIONS",
    "goal-unverified": "HANDOFF_GOAL_UNVERIFIED",
}
_LIFECYCLE_TO_STATUS: dict[str, str] = {v: k for k, v in _STATUS_TO_LIFECYCLE.items()}

_MARKER_LINE_RE = re.compile(
    r"^\s*(HANDOFF VERIFIED|HANDOFF REGRESSION|HANDOFF NEEDS COMPATIBLE PERMISSIONS|HANDOFF GOAL UNVERIFIED)\b"
)
_REPORT_HANDSHAKE_CMD_RE = re.compile(r"\breport-handshake\b")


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


def _validate_conversation_id(conversation_id: str) -> str:
    clean = conversation_id.strip() if isinstance(conversation_id, str) else ""
    if not clean or "/" in clean or "\\" in clean or clean in {".", ".."}:
        raise ValueError(f"Invalid conversation_id: {conversation_id!r}")
    return clean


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
        """Create a new conversation and optionally submit its initial prompt."""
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
        tags: list[str] | None = None,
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
            if tags:
                payload["tags"] = list(tags)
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
        clean_id = _validate_conversation_id(conversation_id)
        resp = self._call("GetConversation", {"conversationId": clean_id})
        conv = resp.get("conversation", resp)
        if not isinstance(conv, dict):
            raise ConversationServiceError("GetConversation returned invalid conversation")
        return conv

    def archive_conversation(self, conversation_id: str) -> dict[str, Any]:
        """Archive a conversation via UpdateConversation without deleting it."""
        clean_id = _validate_conversation_id(conversation_id)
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


def destination_transcript_path(app_data_dir: Path, conversation_id: str) -> Path:
    """Return the exact Antigravity transcript.jsonl path for a conversation ID."""
    clean_id = _validate_conversation_id(conversation_id)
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
    dest_id = _validate_conversation_id(destination_id)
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
        expected_proj_norm = expected_project_id.strip() if isinstance(expected_project_id, str) else ""
        actual_proj_norm = actual_project_id.strip() if isinstance(actual_project_id, str) else ""
        if expected_proj_norm and actual_proj_norm != expected_proj_norm:
            blockers.append(
                f"project_id_mismatch: expected {expected_proj_norm!r}, got {actual_project_id!r}"
            )

    transcript_path = destination_transcript_path(app_data_dir, dest_id)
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
        "verified": verified,
        "visibility_verified": verified,
        "lifecycle_state": "VISIBILITY_VERIFIED" if verified else "HANDOFF_VISIBILITY_UNVERIFIED",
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


def _load_full_contents(transcript_path: Path) -> dict[int, str]:
    full_path = transcript_path.parent / "transcript_full.jsonl"
    if not full_path.is_file():
        return {}
    mapping: dict[int, str] = {}
    with open(full_path, "r", encoding="utf-8") as handle:
        for raw_line in handle:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            idx = obj.get("step_index")
            content = obj.get("content")
            if type(idx) is int and idx >= 0 and isinstance(content, str):
                mapping[idx] = content
    return mapping


def _resolve_step_content(
    step: dict[str, Any],
    transcript_path: Path,
    full_contents: dict[int, str] | None,
) -> tuple[Any, dict[int, str] | None]:
    content = step.get("content")
    truncated = step.get("truncated_fields")
    if isinstance(truncated, list) and "content" in truncated:
        if full_contents is None:
            full_contents = _load_full_contents(transcript_path)
        idx = step.get("step_index")
        if type(idx) is int and idx in full_contents:
            content = full_contents[idx]
    return content, full_contents


def _extract_tool_json_objects(content: Any) -> list[dict[str, Any]]:
    if not isinstance(content, str) or not content.strip():
        return []
    objs = list(extract_json_objects(content))
    if not objs and "Command output:" in content:
        objs = list(extract_json_objects(content.split("Command output:", 1)[1]))
    return objs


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
    """Scan PLANNER_RESPONSE markers and positional report-handshake tool outputs only."""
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
                        detected = {
                            "status": _MARKER_TO_STATUS[marker],
                            "marker": marker,
                            "source": "planner_response",
                            "step_index": step.get("step_index"),
                        }
            continue

        if upper_type == "GENERIC" and pending_tool_calls:
            call = pending_tool_calls.pop(0)
            if call.get("name") != "run_command":
                continue
            args = call.get("args")
            cmd_line = args.get("CommandLine") if isinstance(args, dict) else None
            if not isinstance(cmd_line, str) or not _REPORT_HANDSHAKE_CMD_RE.search(cmd_line):
                continue

            content, full_contents = _resolve_step_content(step, target, full_contents)
            for obj in _extract_tool_json_objects(content):
                cmd = obj.get("command")
                if cmd is not None and cmd != "report-handshake":
                    continue
                status = obj.get("handshake_status") or obj.get("status")
                if not isinstance(status, str) or status not in HANDSHAKE_STATUSES:
                    lifecycle = obj.get("lifecycle_state")
                    if isinstance(lifecycle, str):
                        status = _LIFECYCLE_TO_STATUS.get(lifecycle)
                if isinstance(status, str) and status in HANDSHAKE_STATUSES:
                    detected = {
                        "status": status,
                        "marker": _STATUS_TO_MARKER[status],
                        "source": "report-handshake",
                        "step_index": step.get("step_index"),
                    }

    return detected


def _transcript_has_planner_response(transcript_path: Path) -> bool:
    for step in _iter_transcript_steps(transcript_path):
        step_type = step.get("type")
        if isinstance(step_type, str) and step_type.strip().upper() == "PLANNER_RESPONSE":
            return True
    return False


def _extract_persisted_handshake(state: dict[str, Any]) -> tuple[str, str] | None:
    if not isinstance(state, dict):
        return None

    report = state.get("handshake_report")
    if isinstance(report, dict):
        raw_status = report.get("status") or report.get("handshake_status")
        if isinstance(raw_status, str) and raw_status in HANDSHAKE_STATUSES:
            return raw_status, "persisted_state"

    top_status = state.get("handshake_status")
    if isinstance(top_status, str) and top_status in HANDSHAKE_STATUSES:
        return top_status, "persisted_state"

    lifecycle = state.get("lifecycle_state")
    if isinstance(lifecycle, str) and lifecycle in _LIFECYCLE_TO_STATUS:
        return _LIFECYCLE_TO_STATUS[lifecycle], "persisted_state"

    return None


def _resolve_lifecycle_for_handshake(
    status: str,
    state: dict[str, Any],
) -> str:
    if state.get("provisional_mode") is True and status == "verified":
        return "HANDOFF_PROVISIONAL_VERIFIED"
    return _STATUS_TO_LIFECYCLE[status]


def _record_handshake_outcome(
    state_path: Path,
    *,
    status: str,
    source: str,
) -> dict[str, Any]:
    now = utc_now_iso()

    def _updater(current: dict[str, Any]) -> dict[str, Any]:
        updated = dict(current)
        lifecycle_state = _resolve_lifecycle_for_handshake(status, updated)
        updated["handshake_status"] = status
        updated["handshake_source"] = source
        updated["handshake_observed_at"] = now
        updated["lifecycle_state"] = lifecycle_state
        updated["destination_verified"] = (
            status == "verified" and updated.get("provisional_mode") is not True
        )
        updated["destination_regression"] = status == "regression"
        return updated

    return locked_update_json(state_path, _updater)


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
    """Bounded zero-token wait for destination handshake via state file, transcript, and runState."""
    dest_id = _validate_conversation_id(destination_id)
    state_path = handoff_state_path(data_dir, handoff_id)
    dest_transcript = destination_transcript_path(app_data_dir, dest_id)

    bounded_timeout = min(max(float(timeout_sec), 0.0), MAX_WAIT_SECONDS)
    rpc_interval = max(float(poll_interval), 0.05)

    start = time.monotonic()
    deadline = start + bounded_timeout
    last_rpc_check = -float("inf")
    last_transcript_sig: tuple[int, int] | None = None
    cached_scan: dict[str, Any] | None = None
    saw_running = False

    def _check_local_handshake() -> tuple[str, str] | None:
        nonlocal last_transcript_sig, cached_scan
        state = read_json_safe(state_path, default={})
        persisted = _extract_persisted_handshake(state)
        if persisted is not None:
            return persisted

        if dest_transcript.is_file():
            stat = dest_transcript.stat()
            sig = (stat.st_mtime_ns, stat.st_size)
            if sig != last_transcript_sig:
                last_transcript_sig = sig
                cached_scan = scan_destination_handshake(dest_transcript)
            if cached_scan is not None:
                return str(cached_scan["status"]), str(cached_scan["source"])
        return None

    while True:
        found = _check_local_handshake()
        if found is not None:
            status, source = found
            updated = _record_handshake_outcome(state_path, status=status, source=source)
            return {
                "handoff_id": handoff_id,
                "destination_id": dest_id,
                "status": status,
                "handshake_status": status,
                "lifecycle_state": updated["lifecycle_state"],
                "verified": bool(updated.get("destination_verified")),
                "source": source,
                "elapsed_sec": round(time.monotonic() - start, 3),
            }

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
                run_state = conv_state.get("runState") if isinstance(conv_state, dict) else None
                if run_state in {"RUN_STATE_RUNNING", "RUN_STATE_CANCELLING"}:
                    saw_running = True
                elif run_state == "RUN_STATE_IDLE" and (
                    saw_running or _transcript_has_planner_response(dest_transcript)
                ):
                    # Re-check local signals once more before reporting missing.
                    found_after_idle = _check_local_handshake()
                    if found_after_idle is not None:
                        status, source = found_after_idle
                        updated = _record_handshake_outcome(
                            state_path, status=status, source=source
                        )
                        return {
                            "handoff_id": handoff_id,
                            "destination_id": dest_id,
                            "status": status,
                            "handshake_status": status,
                            "lifecycle_state": updated["lifecycle_state"],
                            "verified": bool(updated.get("destination_verified")),
                            "source": source,
                            "elapsed_sec": round(time.monotonic() - start, 3),
                        }

                    def _mark_missing(current: dict[str, Any]) -> dict[str, Any]:
                        updated = dict(current)
                        updated["handshake_status"] = "handshake-missing"
                        updated["handshake_observed_at"] = utc_now_iso()
                        updated["destination_verified"] = False
                        return updated

                    updated = locked_update_json(state_path, _mark_missing)
                    return {
                        "handoff_id": handoff_id,
                        "destination_id": dest_id,
                        "status": "handshake-missing",
                        "handshake_status": "handshake-missing",
                        "lifecycle_state": updated.get("lifecycle_state", "VISIBILITY_VERIFIED"),
                        "verified": False,
                        "source": "run_state_idle",
                        "elapsed_sec": round(time.monotonic() - start, 3),
                    }

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_LOCAL_CHECK_SLICE_SECONDS, rpc_interval, remaining))

    current_state = read_json_safe(state_path, default={})
    return {
        "handoff_id": handoff_id,
        "destination_id": dest_id,
        "status": "timeout",
        "handshake_status": "timeout",
        "lifecycle_state": current_state.get("lifecycle_state", "VISIBILITY_VERIFIED"),
        "verified": False,
        "source": "timeout",
        "elapsed_sec": round(time.monotonic() - start, 3),
    }


def _is_state_archive_confirmed(state: dict[str, Any]) -> bool:
    return (
        state.get("lifecycle_state") == "SOURCE_ARCHIVED_CONFIRMED"
        or state.get("source_archived_confirmed") is True
        or state.get("source_closure_status") == "archived"
    )


def wait_for_source_archive(
    client: ConversationClient | None,
    *,
    handoff_id: str,
    source_id: str,
    data_dir: Path,
    timeout_sec: float = 60.0,
    poll_interval: float = 2.0,
) -> dict[str, Any]:
    """Wait until both handoff state and GetConversation confirm source archival."""
    clean_source_id = _validate_conversation_id(source_id)
    state_path = handoff_state_path(data_dir, handoff_id)
    bounded_timeout = min(max(float(timeout_sec), 0.0), MAX_WAIT_SECONDS)
    rpc_interval = max(float(poll_interval), 0.05)

    start = time.monotonic()
    if client is None:
        def _mark_unconfirmed_no_client(current: dict[str, Any]) -> dict[str, Any]:
            updated = dict(current)
            updated["lifecycle_state"] = "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE"
            updated["source_archived_confirmed"] = False
            return updated

        locked_update_json(state_path, _mark_unconfirmed_no_client)
        return {
            "handoff_id": handoff_id,
            "source_id": clean_source_id,
            "proceed": False,
            "source_archived_confirmed": False,
            "lifecycle_state": "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE",
            "state_confirmed": _is_state_archive_confirmed(
                read_json_safe(state_path, default={})
            ),
            "api_confirmed": False,
            "elapsed_sec": round(time.monotonic() - start, 3),
        }

    deadline = start + bounded_timeout
    last_rpc_check = -float("inf")
    prev_state_confirmed = False
    state_confirmed = False
    api_confirmed = False

    while True:
        state = read_json_safe(state_path, default={})
        state_confirmed = _is_state_archive_confirmed(state)
        state_just_confirmed = state_confirmed and not prev_state_confirmed
        prev_state_confirmed = state_confirmed

        now = time.monotonic()
        if (now - last_rpc_check) >= rpc_interval or (
            state_just_confirmed and not api_confirmed
        ):
            last_rpc_check = now
            try:
                conv = client.get_conversation(clean_source_id)
            except PermissionDeniedError:
                raise
            except ConversationServiceError:
                api_confirmed = False
            else:
                annotations = conv.get("annotations")
                api_confirmed = (
                    isinstance(annotations, dict) and annotations.get("archived") is True
                )

        if state_confirmed and api_confirmed:
            def _confirm_archive(current: dict[str, Any]) -> dict[str, Any]:
                updated = dict(current)
                updated["lifecycle_state"] = "SOURCE_ARCHIVED_CONFIRMED"
                updated["source_archived_confirmed"] = True
                updated["source_closure_status"] = "archived"
                updated["source_archive_verified_at"] = utc_now_iso()
                return updated

            locked_update_json(state_path, _confirm_archive)
            return {
                "handoff_id": handoff_id,
                "source_id": clean_source_id,
                "proceed": True,
                "source_archived_confirmed": True,
                "lifecycle_state": "SOURCE_ARCHIVED_CONFIRMED",
                "elapsed_sec": round(time.monotonic() - start, 3),
            }

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_LOCAL_CHECK_SLICE_SECONDS, rpc_interval, remaining))

    def _mark_still_active(current: dict[str, Any]) -> dict[str, Any]:
        updated = dict(current)
        updated["lifecycle_state"] = "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE"
        updated["source_archived_confirmed"] = False
        return updated

    locked_update_json(state_path, _mark_still_active)
    return {
        "handoff_id": handoff_id,
        "source_id": clean_source_id,
        "proceed": False,
        "source_archived_confirmed": False,
        "lifecycle_state": "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE",
        "state_confirmed": state_confirmed,
        "api_confirmed": api_confirmed,
        "elapsed_sec": round(time.monotonic() - start, 3),
    }
