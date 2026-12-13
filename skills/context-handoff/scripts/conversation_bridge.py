#!/usr/bin/env python3
"""ConversationService HTTP+JSON client, visibility verifier, and observer-only handshake watcher."""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import re
import shlex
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
    strip_fenced_blocks,
    validate_identifier,
)
from handoff_state import extract_persisted_handshake  # noqa: E402

MAX_WAIT_SECONDS = 60.0
_LOCAL_CHECK_SLICE_SECONDS = 0.05
_IDLE_FLUSH_GRACE_SECONDS = 0.35

_ALLOWED_METHODS = frozenset(
    {
        "CreateConversation",
        "ListConversations",
        "GetConversation",
        "UpdateConversation",
    }
)
_MARKER_TO_STATUS: dict[str, str] = {
    marker: status for status, marker in HANDSHAKE_STATUS_TO_MARKER.items()
}
# Disallow 4+ leading spaces (CommonMark indented code blocks).
_MARKER_LINE_RE = re.compile(
    r"^[ ]{0,3}(HANDOFF VERIFIED|HANDOFF REGRESSION|HANDOFF NEEDS COMPATIBLE PERMISSIONS)[ \t]*$"
)
_REAL_CONFIRM_CMD_RE = re.compile(
    r"""(?i)(?:^|[;&|]\s*)(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*"""
    r"""(?:[^\s"'`]*python[0-9.]*\s+(?:-[A-Za-z0-9]+\s+)*)?"""
    r"""["']?(?:[^\s"'`]*[/\\])?handoff_cli\.py["']?\s+"""
    r"""(?:--[a-z-]+\s+\S+\s+)*confirm(?:\s|$)"""
)
_HELP_FLAG_RE = re.compile(r"(?:^|\s)(?:-h|--help)(?:\s|$)")
_FAILED_EXIT_RE = re.compile(r"Command exited with code [1-9]\d*")
_MAX_HTTP_RESPONSE_BYTES = 16 * 1024 * 1024


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, f"Redirects are disallowed ({msg})", headers, fp)


def _strip_fenced_blocks(text: str) -> str:
    return strip_fenced_blocks(text)


def _is_loopback_host(host: str) -> bool:
    cleaned = host.strip().lower().rstrip(".")
    if not cleaned:
        return False
    if cleaned == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(cleaned)
        if ip.is_loopback:
            return True
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            return ip.ipv4_mapped.is_loopback
        return False
    except ValueError:
        return False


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

    def __init__(self, message: str, *, uncertain: bool = False) -> None:
        super().__init__(message)
        self.uncertain = bool(uncertain)


class PermissionDeniedError(ConversationServiceError):
    """Raised when ConversationService denies access (HTTP 401/403 / permission_denied)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, uncertain=False)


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
        self.last_list_truncated: bool = False

    def _call(
        self,
        method: str,
        payload: dict[str, Any],
        *,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        if method not in _ALLOWED_METHODS:
            raise ConversationServiceError(
                f"Disallowed ConversationService method: {method!r}"
            )
        if not self.base_url:
            raise ConversationServiceError("ANTIGRAVITY_LS_ADDRESS is not configured")

        url = f"{self.base_url}/product.v1.ConversationService/{method}"
        parsed_url = urllib.parse.urlparse(url)
        host = parsed_url.hostname or ""
        is_loopback = _is_loopback_host(host)
        if self.csrf_token and not is_loopback and parsed_url.scheme != "https":
            raise ConversationServiceError(
                f"Refusing to send CSRF token over plaintext HTTP to non-loopback host {host!r}"
            )

        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": self.csrf_token,
        }
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")

        handlers: list[Any] = [_NoRedirectHandler()]
        if is_loopback:
            # Never forward loopback LS requests or x-antigravity-csrf-token to external proxies.
            handlers.insert(0, urllib.request.ProxyHandler({}))
        opener = urllib.request.build_opener(*handlers)
        if timeout_sec is not None:
            timeout_val = float(timeout_sec)
            if not math.isfinite(timeout_val) or timeout_val <= 0:
                raise ConversationServiceError(
                    f"{method} skipped: remaining timeout budget exhausted",
                    uncertain=False,
                )
            effective_timeout = min(self.timeout, timeout_val)
        else:
            effective_timeout = self.timeout

        read_deadline = time.monotonic() + effective_timeout
        try:
            with opener.open(req, timeout=effective_timeout) as resp:
                raw_sock = getattr(getattr(resp, "fp", None), "raw", None)
                sock = getattr(raw_sock, "_sock", None)
                chunks: list[bytes] = []
                total_read = 0
                read_limit = _MAX_HTTP_RESPONSE_BYTES + 1
                while total_read < read_limit:
                    rem_budget = read_deadline - time.monotonic()
                    if rem_budget <= 0:
                        raise TimeoutError("overall RPC response deadline exceeded")
                    if sock is not None:
                        try:
                            sock.settimeout(max(0.001, rem_budget))
                        except OSError:
                            pass
                    read_size = min(65_536, read_limit - total_read)
                    if hasattr(resp, "read1"):
                        chunk = resp.read1(read_size)
                    else:
                        chunk = resp.read(read_size)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total_read += len(chunk)
                if total_read > _MAX_HTTP_RESPONSE_BYTES:
                    raise ConversationServiceError(
                        f"{method} response exceeded {_MAX_HTTP_RESPONSE_BYTES} byte limit",
                        uncertain=True,
                    )
                raw_resp = b"".join(chunks).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(65_536).decode("utf-8", errors="replace")
            except OSError:
                detail = str(exc)
            finally:
                exc.close()
            if exc.code in {401, 403} or _is_permission_denied_text(detail):
                raise PermissionDeniedError(
                    f"{method} permission denied (HTTP {exc.code}): {detail}"
                ) from exc
            raise ConversationServiceError(
                f"{method} failed with HTTP {exc.code}: {detail}",
                uncertain=(exc.code >= 500),
            ) from exc
        except urllib.error.URLError as exc:
            reason = str(exc.reason)
            if _is_permission_denied_text(reason):
                raise PermissionDeniedError(f"{method} permission denied: {reason}") from exc
            is_refused = isinstance(exc.reason, ConnectionRefusedError)
            raise ConversationServiceError(
                f"{method} connection error: {reason}",
                uncertain=(not is_refused),
            ) from exc
        except (OSError, TimeoutError, http.client.HTTPException, ValueError) as exc:
            raise ConversationServiceError(
                f"{method} transport error: {exc}",
                uncertain=True,
            ) from exc

        try:
            parsed = json.loads(raw_resp) if raw_resp.strip() else {}
        except json.JSONDecodeError as exc:
            raise ConversationServiceError(
                f"{method} returned invalid JSON: {exc}",
                uncertain=True,
            ) from exc

        if not isinstance(parsed, dict):
            raise ConversationServiceError(
                f"{method} returned non-object JSON response",
                uncertain=True,
            )

        code = str(parsed.get("code", "")).strip().lower()
        msg = str(parsed.get("message", ""))
        if code in {"permission_denied", "unauthenticated"} or _is_permission_denied_text(msg):
            raise PermissionDeniedError(f"{method} permission denied: {msg or code}")
        if code and code != "ok":
            raise ConversationServiceError(
                f"{method} returned error code {code!r}: {msg}",
                uncertain=False,
            )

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
            raise ConversationServiceError(
                "CreateConversation returned invalid conversation",
                uncertain=True,
            )
        return conv

    def _list_conversations_paged(
        self,
        *,
        project_id: str | None = None,
        include_archived: bool = False,
        tags: list[str] | None = None,
        page_size: int = 50,
        max_pages: int = 10,
    ) -> tuple[list[dict[str, Any]], bool]:
        results: list[dict[str, Any]] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        truncated = False
        pages = max(1, int(max_pages))

        for page_idx in range(pages):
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
            if page_idx == pages - 1:
                truncated = True
                break
            page_token = next_token

        return results, truncated

    def list_conversations(
        self,
        *,
        project_id: str | None = None,
        include_archived: bool = False,
        tags: list[str] | None = None,
        page_size: int = 50,
        max_pages: int = 10,
    ) -> list[dict[str, Any]]:
        """List conversations across up to max_pages pages."""
        results, truncated = self._list_conversations_paged(
            project_id=project_id,
            include_archived=include_archived,
            tags=tags,
            page_size=page_size,
            max_pages=max_pages,
        )
        self.last_list_truncated = truncated
        return results

    def get_conversation(
        self,
        conversation_id: str,
        *,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        """Fetch a single conversation by ID."""
        clean_id = validate_identifier(conversation_id, "conversation_id")
        resp = self._call(
            "GetConversation",
            {"conversationId": clean_id},
            timeout_sec=timeout_sec,
        )
        conv = resp.get("conversation", resp)
        if not isinstance(conv, dict):
            raise ConversationServiceError("GetConversation returned invalid conversation")
        return conv

    def archive_conversation(
        self,
        conversation_id: str,
        *,
        preserve_annotations: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Archive a conversation via UpdateConversation without deleting it."""
        clean_id = validate_identifier(conversation_id, "conversation_id")
        annotations: dict[str, Any] = {}
        if isinstance(preserve_annotations, dict):
            for key in ("title", "pinned", "starred", "tags", "conversationGroupId"):
                if key in preserve_annotations:
                    annotations[key] = preserve_annotations[key]
        annotations["archived"] = True
        resp = self._call(
            "UpdateConversation",
            {
                "conversationId": clean_id,
                "annotations": annotations,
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
    wait_budget = min(
        _validate_finite_float(wait_transcript_sec, "wait_transcript_sec", allow_zero=True),
        MAX_WAIT_SECONDS,
    )
    deadline = time.monotonic() + wait_budget
    max_attempts = 3 if wait_budget >= 0.3 else 1

    listed_found = False
    list_truncated = False
    list_err: str | None = None
    for attempt in range(max_attempts):
        list_err = None
        try:
            listed_items = client.list_conversations(
                project_id=expected_project_id,
                include_archived=False,
            )
            list_truncated = bool(getattr(client, "last_list_truncated", False))
        except PermissionDeniedError:
            raise
        except ConversationServiceError as exc:
            list_err = f"visibility_rpc_error: list_conversations_failed: {exc}"
            break
        else:
            listed_found = any(item.get("id") == dest_id for item in listed_items)
            if listed_found:
                break
        if attempt + 1 < max_attempts:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            time.sleep(min(0.15 * (attempt + 1), rem))

    blockers: list[str] = []
    if list_err is not None:
        blockers.append(list_err)
    elif not listed_found:
        if list_truncated:
            blockers.append(
                "destination_not_in_list: ListConversations pagination truncated before destination was found"
            )
        else:
            blockers.append("destination_not_in_list: not found in ListConversations")

    actual_title: Any = None
    pinned = False
    archived = False
    actual_project_id: Any = None
    conv: dict[str, Any] | None = None
    get_err: str | None = None

    for attempt in range(max_attempts):
        get_err = None
        try:
            conv = client.get_conversation(dest_id)
            break
        except PermissionDeniedError:
            raise
        except ConversationServiceError as exc:
            get_err = f"get_conversation_failed: {exc}"
            if "not_found" not in get_err.lower() and "http 404" not in get_err.lower():
                break
        if attempt + 1 < max_attempts:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            time.sleep(min(0.15 * (attempt + 1), rem))

    if conv is None:
        blockers.append(get_err or "get_conversation_failed: empty response")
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
    """Stream valid JSON object steps from transcript_path, skipping incomplete trailing lines."""
    if not transcript_path.is_file():
        return []
    steps: list[dict[str, Any]] = []
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    steps.append(obj)
    except OSError:
        return []
    return steps


_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_PYTHON_BIN_RE = re.compile(r"^python[0-9.]*$", re.IGNORECASE)
_CLI_VAR_REF_RE = re.compile(r"^\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)$")
_CONFIRM_VALUE_FLAGS = frozenset({
    "--handoff-id",
    "--cwd",
    "--workspace-root",
    "--track-repo",
    "--data-dir",
    "--app-data-dir",
    "--ls-address",
    "--csrf-token",
    "--status",
    "--reason",
})


def _segment_is_real_confirm(tokens: list[str]) -> bool:
    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return False

    first_base = Path(tokens[idx].replace("\\", "/")).name
    cli_idx = idx
    via_python = False
    if _PYTHON_BIN_RE.match(first_base):
        via_python = True
        idx += 1
        while idx < len(tokens) and tokens[idx].startswith("-") and tokens[idx] not in {"-h", "--help"}:
            if tokens[idx] in {"-c", "-m"}:
                return False
            idx += 1
        if idx >= len(tokens):
            return False
        cli_idx = idx

    cli_tok = tokens[cli_idx]
    cli_base = Path(cli_tok.replace("\\", "/")).name.lower()
    is_handoff_cli = cli_base == "handoff_cli.py"
    is_var_cli = via_python and bool(_CLI_VAR_REF_RE.match(cli_tok))
    if not (is_handoff_cli or is_var_cli):
        return False

    scan = cli_idx + 1
    found_confirm = False
    has_handoff_id_flag = False
    while scan < len(tokens):
        tok = tokens[scan]
        if tok in {"-h", "--help"}:
            return False
        if not found_confirm:
            if tok == "confirm":
                found_confirm = True
                scan += 1
                continue
            if tok in _CONFIRM_VALUE_FLAGS:
                scan += 2
                continue
            if tok.startswith("--"):
                scan += 1
                continue
            return False
        else:
            if tok == "--handoff-id" or tok.startswith("--handoff-id="):
                has_handoff_id_flag = True
            if tok in _CONFIRM_VALUE_FLAGS:
                scan += 2
                continue
            scan += 1

    if not found_confirm:
        return False
    if is_var_cli and not has_handoff_id_flag:
        return False
    return True


def _is_real_confirm_call(call: dict[str, Any]) -> bool:
    if call.get("name") != "run_command":
        return False
    args = call.get("args")
    cmd_line = args.get("CommandLine") if isinstance(args, dict) else None
    if not isinstance(cmd_line, str) or not cmd_line.strip():
        return False
    try:
        lexer = shlex.shlex(cmd_line, posix=True, punctuation_chars=";&|()")
        lexer.whitespace_split = True
        all_tokens = list(lexer)
    except ValueError:
        if _HELP_FLAG_RE.search(cmd_line):
            return False
        return bool(_REAL_CONFIRM_CMD_RE.search(cmd_line))

    segments: list[list[str]] = []
    cur: list[str] = []
    for tok in all_tokens:
        if tok in {";", "&&", "||", "|", "&", "(", ")"}:
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append(cur)
    return any(_segment_is_real_confirm(seg) for seg in segments)


def scan_destination_handshake(
    transcript_path: Path,
    *,
    expected_handoff_id: str | None = None,
) -> dict[str, Any] | None:
    """Scan PLANNER_RESPONSE markers and strictly paired confirm tool JSON outputs."""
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
    confirm_slots: list[bool] = []
    full_contents: dict[int, str] | None = None
    detected: dict[str, Any] | None = None
    last_confirm: dict[str, Any] | None = None

    for step in steps:
        step_type = step.get("type")
        upper_type = step_type.strip().upper() if isinstance(step_type, str) else ""

        if upper_type in {"USER_INPUT", "SYSTEM_MESSAGE"}:
            if upper_type == "USER_INPUT":
                confirm_slots.clear()
            continue

        if upper_type == "PLANNER_RESPONSE":
            raw_calls = step.get("tool_calls")
            calls = (
                [c for c in raw_calls if isinstance(c, dict)]
                if isinstance(raw_calls, list)
                else []
            )
            if calls:
                confirm_slots = [_is_real_confirm_call(c) for c in calls]
                continue
            confirm_slots.clear()
            content, full_contents = _resolve_step_content(
                step, target, full_contents, needed_full_indices
            )
            if isinstance(content, str) and content:
                for line in _strip_fenced_blocks(content).splitlines():
                    match = _MARKER_LINE_RE.match(line)
                    if match:
                        marker = match.group(1)
                        marker_status = _MARKER_TO_STATUS[marker]
                        # Never let untrusted prose contradict the latest deterministic confirm status.
                        if (
                            last_confirm is not None
                            and marker_status != last_confirm["status"]
                        ):
                            continue
                        if (
                            last_confirm is not None
                            and marker_status == last_confirm["status"]
                        ):
                            detected = {
                                "status": marker_status,
                                "marker": marker,
                                "source": "planner_response",
                                "permissions_verified": bool(
                                    last_confirm.get("permissions_verified", False)
                                    and marker_status == "verified"
                                ),
                                "mismatches": last_confirm.get("mismatches"),
                                "reason": last_confirm.get("reason"),
                                "step_index": step.get("step_index"),
                            }
                        else:
                            detected = {
                                "status": marker_status,
                                "marker": marker,
                                "source": "planner_response",
                                "permissions_verified": False,
                                "step_index": step.get("step_index"),
                            }
            continue

        if upper_type == "GENERIC":
            is_confirm_slot = confirm_slots.pop(0) if confirm_slots else False
            if not is_confirm_slot:
                continue
            content, full_contents = _resolve_step_content(
                step, target, full_contents, needed_full_indices
            )
            if not isinstance(content, str) or not content.strip():
                continue
            cmd_failed = bool(_FAILED_EXIT_RE.search(content[:400]))
            payload_text = (
                content.split("Command output:", 1)[1]
                if "Command output:" in content
                else content
            )
            for obj in extract_tool_json_objects(payload_text):
                if obj.get("command") != "confirm":
                    continue
                if expected_handoff_id is not None:
                    obj_hid = obj.get("handoff_id")
                    if not isinstance(obj_hid, str) or obj_hid.strip() != expected_handoff_id:
                        continue
                status = obj.get("status")
                if isinstance(status, str) and status in HANDSHAKE_STATUSES:
                    if status == "verified" and cmd_failed:
                        continue
                    perms_ok = (obj.get("permissions_verified") is True) and status == "verified"
                    raw_mm = obj.get("mismatches")
                    mismatches = (
                        [str(m) for m in raw_mm] if isinstance(raw_mm, list) else None
                    )
                    raw_reason = obj.get("reason")
                    reason = (
                        raw_reason.strip()
                        if isinstance(raw_reason, str) and raw_reason.strip()
                        else None
                    )
                    entry = {
                        "status": status,
                        "marker": HANDSHAKE_STATUS_TO_MARKER[status],
                        "source": "confirm",
                        "permissions_verified": perms_ok,
                        "mismatches": mismatches,
                        "reason": reason,
                        "step_index": step.get("step_index"),
                    }
                    detected = entry
                    last_confirm = entry

    return detected


def _transcript_has_planner_response(transcript_path: Path) -> bool:
    for step in _iter_transcript_steps(transcript_path):
        step_type = step.get("type")
        if isinstance(step_type, str) and step_type.strip().upper() == "PLANNER_RESPONSE":
            return True
    return False


def _file_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _transcript_signature(transcript_path: Path) -> tuple[int, int, int, int] | None:
    tx_sig = _file_sig(transcript_path)
    if tx_sig is None:
        return None
    full_sig = _file_sig(transcript_path.parent / "transcript_full.jsonl") or (0, 0)
    return (tx_sig[0], tx_sig[1], full_sig[0], full_sig[1])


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
    last_state_sig: tuple[int, int] | None = None
    cached_persisted: dict[str, Any] | None = None
    last_transcript_sig: tuple[int, int, int, int] | None = None
    cached_scan: dict[str, Any] | None = None
    saw_running = False
    last_rpc_error: str | None = None

    def _make_result(
        status: str,
        source: str,
        permissions_verified: bool,
        *,
        mismatches: list[str] | None = None,
        reason: str | None = None,
        rpc_error: str | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "handoff_id": handoff_id,
            "destination_id": dest_id,
            "status": status,
            "source": source,
            "permissions_verified": bool(permissions_verified),
            "elapsed_sec": round(time.monotonic() - start, 3),
        }
        if mismatches is not None:
            out["mismatches"] = mismatches
        if reason is not None:
            out["reason"] = reason
        if rpc_error is not None:
            out["last_rpc_error"] = rpc_error
        return out

    def _check_local_handshake() -> dict[str, Any] | None:
        nonlocal last_state_sig, cached_persisted, last_transcript_sig, cached_scan
        s_sig = _file_sig(state_path)
        if s_sig != last_state_sig:
            last_state_sig = s_sig
            state = read_json_safe(state_path, default={}) if s_sig is not None else {}
            dest_obj = state.get("destination") if isinstance(state.get("destination"), dict) else {}
            persisted_dest_id = (
                dest_obj.get("id").strip()
                if isinstance(dest_obj.get("id"), str) and dest_obj.get("id").strip()
                else None
            )
            if persisted_dest_id is not None and persisted_dest_id != dest_id:
                cached_persisted = None
            else:
                cached_persisted = extract_persisted_handshake(state)
        if cached_persisted is not None:
            return {
                "status": str(cached_persisted["status"]),
                "source": str(cached_persisted["source"]),
                "permissions_verified": cached_persisted.get("permissions_verified") is True,
            }

        sig = _transcript_signature(dest_transcript)
        if sig is not None:
            if sig != last_transcript_sig:
                last_transcript_sig = sig
                cached_scan = scan_destination_handshake(
                    dest_transcript,
                    expected_handoff_id=handoff_id,
                )
            if cached_scan is not None:
                return cached_scan
        return None

    while True:
        found = _check_local_handshake()
        if found is not None:
            return _make_result(
                str(found["status"]),
                str(found["source"]),
                found.get("permissions_verified") is True,
                mismatches=found.get("mismatches"),
                reason=found.get("reason"),
            )

        now = time.monotonic()
        remaining_before_rpc = deadline - now
        if remaining_before_rpc <= 0:
            break
        if (
            client is not None
            and (now - last_rpc_check) >= rpc_interval
            and remaining_before_rpc >= 0.005
        ):
            last_rpc_check = now
            try:
                if isinstance(client, ConversationClient):
                    conv = client.get_conversation(dest_id, timeout_sec=remaining_before_rpc)
                else:
                    conv = client.get_conversation(dest_id)
                last_rpc_error = None
            except PermissionDeniedError:
                raise
            except ConversationServiceError as exc:
                last_rpc_error = str(exc)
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
                    # Brief flush grace window so asynchronous transcript writes can settle.
                    grace_rem = min(_IDLE_FLUSH_GRACE_SECONDS, max(0.0, deadline - time.monotonic()))
                    if grace_rem > 0:
                        time.sleep(grace_rem)
                    found_after_idle = _check_local_handshake()
                    if found_after_idle is not None:
                        return _make_result(
                            str(found_after_idle["status"]),
                            str(found_after_idle["source"]),
                            found_after_idle.get("permissions_verified") is True,
                            mismatches=found_after_idle.get("mismatches"),
                            reason=found_after_idle.get("reason"),
                        )
                    return _make_result("handshake-missing", "run_state_idle", False)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_LOCAL_CHECK_SLICE_SECONDS, rpc_interval, remaining))

    return _make_result("timeout", "timeout", False, rpc_error=last_rpc_error)
