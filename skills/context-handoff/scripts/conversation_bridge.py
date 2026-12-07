#!/usr/bin/env python3
"""ConversationService HTTP+JSON client, visibility verifier, and observer-only handshake watcher."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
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
    r"^\s*(HANDOFF VERIFIED|HANDOFF REGRESSION|HANDOFF NEEDS COMPATIBLE PERMISSIONS)\s*$"
)
_CONFIRM_CMD_RE = re.compile(r"\bconfirm\b")
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_HTTP_RESPONSE_BYTES = 16 * 1024 * 1024


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, f"Redirects are disallowed ({msg})", headers, fp)


def _strip_fenced_blocks(text: str) -> str:
    kept: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in text.splitlines():
        if fence_char is not None:
            stripped_l = line.lstrip()
            if (
                stripped_l.startswith(fence_char * fence_len)
                and not stripped_l.rstrip()[fence_len:].strip(fence_char)
            ):
                fence_char = None
                fence_len = 0
            continue
        fence_match = _FENCE_OPEN_RE.match(line)
        if fence_match:
            marker, info = fence_match.group(1), fence_match.group(2)
            if not (marker[0] == "`" and "`" in info):
                fence_char = marker[0]
                fence_len = len(marker)
                continue
        kept.append(line)
    return "\n".join(kept)


def _validate_finite_float(value: float, name: str, *, allow_zero: bool = True) -> float:
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    if allow_zero and val < 0:
        raise ValueError(f"{name} cannot be negative, got {value!r}")
    if not allow_zero and val <= 0:
        raise ValueError(f"{name} must be positive, got {value!r}")
    return val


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
        self.timeout = _validate_finite_float(timeout, "timeout", allow_zero=False)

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

        parsed_url = urllib.parse.urlparse(url)
        host = (parsed_url.hostname or "").lower()
        handlers: list[Any] = [_NoRedirectHandler()]
        if host in _LOOPBACK_HOSTS:
            # Never forward loopback LS requests or x-antigravity-csrf-token to external proxies.
            handlers.insert(0, urllib.request.ProxyHandler({}))
        opener = urllib.request.build_opener(*handlers)

        try:
            with opener.open(req, timeout=self.timeout) as resp:
                raw_resp = resp.read(_MAX_HTTP_RESPONSE_BYTES).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(65_536).decode("utf-8", errors="replace")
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

        code = str(parsed.get("code", "")).strip().lower()
        msg = str(parsed.get("message", ""))
        if code == "permission_denied" or _is_permission_denied_text(msg):
            raise PermissionDeniedError(f"{method} permission denied: {msg or code}")
        if code and code != "ok":
            raise ConversationServiceError(f"{method} returned error code {code!r}: {msg}")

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
        seen_tokens: set[str] = set()

        for _ in range(max(1, int(max_pages))):
            payload: dict[str, Any] = {
                "pageSize": int(page_size),
                "includeArchived": bool(include_archived),
            }
            if project_id:
                payload["projectId"] = project_id
            if page_token:
                payload["pageToken"] = page_token
                seen_tokens.add(page_token)

            resp = self._call("ListConversations", payload)
            raw_items = resp.get("conversations", [])
            if not isinstance(raw_items, list):
                raise ConversationServiceError("ListConversations 'conversations' must be a list")
            for item in raw_items:
                if isinstance(item, dict):
                    results.append(item)

            next_token = resp.get("nextPageToken")
            if not isinstance(next_token, str) or not next_token or next_token in seen_tokens:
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
    wait_budget = min(
        _validate_finite_float(wait_transcript_sec, "wait_transcript_sec", allow_zero=True),
        MAX_WAIT_SECONDS,
    )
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
    needed_indices: set[int] | None = None,
) -> tuple[Any, dict[int, str] | None]:
    content = step.get("content")
    truncated = step.get("truncated_fields")
    if isinstance(truncated, list) and "content" in truncated:
        if full_contents is None:
            full_contents = load_transcript_full_contents(
                transcript_path,
                strict=False,
                step_indices=needed_indices,
            )
        idx = step.get("step_index")
        if type(idx) is int and idx in full_contents:
            content = full_contents[idx]
    return content, full_contents


def _iter_transcript_steps(transcript_path: Path) -> list[dict[str, Any]]:
    """Read valid JSON object steps from transcript_path, skipping incomplete trailing lines."""
    if not transcript_path.is_file():
        return []
    try:
        raw_lines = transcript_path.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return []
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


def _has_confirm_tool_call(calls: list[dict[str, Any]]) -> bool:
    for call in calls:
        if call.get("name") != "run_command":
            continue
        args = call.get("args")
        cmd_line = args.get("CommandLine") if isinstance(args, dict) else None
        if isinstance(cmd_line, str) and _CONFIRM_CMD_RE.search(cmd_line):
            return True
    return False


def scan_destination_handshake(
    transcript_path: Path,
    *,
    expected_handoff_id: str | None = None,
) -> dict[str, Any] | None:
    """Scan PLANNER_RESPONSE markers and confirm tool JSON outputs, ignoring user/system steps."""
    target = Path(transcript_path)
    steps = _iter_transcript_steps(target)
    if not steps:
        return None

    needed_full_indices = {
        s["step_index"]
        for s in steps
        if type(s.get("step_index")) is int
        and isinstance(s.get("truncated_fields"), list)
        and "content" in s["truncated_fields"]
    }
    confirm_pending_in_turn = False
    full_contents: dict[int, str] | None = None
    detected: dict[str, Any] | None = None
    deterministic_failure: dict[str, Any] | None = None

    for step in steps:
        step_type = step.get("type")
        upper_type = step_type.strip().upper() if isinstance(step_type, str) else ""

        if upper_type in {"USER_INPUT", "SYSTEM_MESSAGE"}:
            if upper_type == "USER_INPUT":
                confirm_pending_in_turn = False
            continue

        if upper_type == "PLANNER_RESPONSE":
            raw_calls = step.get("tool_calls")
            calls = (
                [c for c in raw_calls if isinstance(c, dict)]
                if isinstance(raw_calls, list)
                else []
            )
            if _has_confirm_tool_call(calls):
                confirm_pending_in_turn = True
            # Skip premature text-marker scanning when the same planner step is still invoking tools.
            if calls:
                continue
            content, full_contents = _resolve_step_content(
                step, target, full_contents, needed_full_indices
            )
            if isinstance(content, str) and content:
                for line in _strip_fenced_blocks(content).splitlines():
                    match = _MARKER_LINE_RE.match(line)
                    if match:
                        marker = match.group(1)
                        marker_status = _MARKER_TO_STATUS[marker]
                        # Never let untrusted prose override a deterministic confirm failure.
                        if (
                            deterministic_failure is not None
                            and marker_status == "verified"
                        ):
                            continue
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

        if upper_type == "GENERIC" and confirm_pending_in_turn:
            content, full_contents = _resolve_step_content(
                step, target, full_contents, needed_full_indices
            )
            for obj in extract_tool_json_objects(content):
                if obj.get("command") != "confirm":
                    continue
                if expected_handoff_id is not None:
                    obj_hid = obj.get("handoff_id")
                    if not isinstance(obj_hid, str) or obj_hid.strip() != expected_handoff_id:
                        continue
                status = obj.get("status")
                if isinstance(status, str) and status in HANDSHAKE_STATUSES:
                    perms_ok = bool(obj.get("permissions_verified", False)) and status == "verified"
                    entry = {
                        "status": status,
                        "marker": HANDSHAKE_STATUS_TO_MARKER[status],
                        "source": "confirm",
                        "permissions_verified": perms_ok,
                        "step_index": step.get("step_index"),
                    }
                    detected = entry
                    if status in {"regression", "needs-compatible-permissions"}:
                        deterministic_failure = entry
                    elif status == "verified":
                        deterministic_failure = None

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

    bounded_timeout = min(
        _validate_finite_float(timeout_sec, "timeout_sec", allow_zero=True),
        MAX_WAIT_SECONDS,
    )
    rpc_interval = max(
        _validate_finite_float(poll_interval, "poll_interval", allow_zero=False),
        0.05,
    )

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
                cached_scan = scan_destination_handshake(
                    dest_transcript,
                    expected_handoff_id=handoff_id,
                )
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
