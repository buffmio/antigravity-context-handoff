#!/usr/bin/env python3
"""Fail-open passive incremental telemetry hook for context-handoff."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "context-handoff" / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from handoff_core import (  # noqa: E402
    locked_update_json,
    lookup_context_window,
    parse_iso_utc,
    read_json_safe,
    resolve_plugin_data_dir,
    session_state_path,
    sha256_text,
    utc_now_iso,
)
from handoff_evidence import (  # noqa: E402
    COMPACTION_DROP_RATIO,
    COMPACTION_MIN_PREV_TOKENS,
    is_explicit_compaction_step,
)

SCHEMA_VERSION = 1
STALE_SESSION_DAYS = 30
L1_RATIO_THRESHOLD = 0.85
L2_RATIO_THRESHOLD = 0.95
L1_COMPACTION_THRESHOLD = 1
L2_COMPACTION_THRESHOLD = 3
REMINDER_TURN_INTERVAL = 8
MAX_SYSTEM_MESSAGE_CHARS = 900


def _non_neg_int(value: Any) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return None


def _default_state(now_iso: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "byte_offset": 0,
        "last_step_index": None,
        "last_context_tokens": None,
        "peak_context_tokens": None,
        "compactions": 0,
        "pending_explicit_compaction": False,
        "last_level": 0,
        "turns_since_notice": 0,
        "last_user_input_hash": "",
        "model": None,
        "context_window": None,
        "context_ratio": None,
        "updated_at": now_iso,
    }


def _normalize_state(raw: Any, now_iso: str) -> tuple[dict[str, Any], bool]:
    if not isinstance(raw, dict) or raw.get("schema_version") != SCHEMA_VERSION:
        return _default_state(now_iso), False

    raw_model = raw.get("model")
    model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None

    raw_window = _non_neg_int(raw.get("context_window"))
    context_window = raw_window if raw_window is not None and raw_window > 0 else None

    raw_ratio = raw.get("context_ratio")
    context_ratio = (
        float(raw_ratio)
        if isinstance(raw_ratio, (int, float)) and not isinstance(raw_ratio, bool)
        else None
    )

    raw_level = raw.get("last_level")
    last_level = raw_level if type(raw_level) is int and raw_level in (0, 1, 2) else 0

    raw_hash = raw.get("last_user_input_hash")
    last_hash = raw_hash if isinstance(raw_hash, str) else ""

    return {
        "schema_version": SCHEMA_VERSION,
        "byte_offset": _non_neg_int(raw.get("byte_offset")) or 0,
        "last_step_index": _non_neg_int(raw.get("last_step_index")),
        "last_context_tokens": _non_neg_int(raw.get("last_context_tokens")),
        "peak_context_tokens": _non_neg_int(raw.get("peak_context_tokens")),
        "compactions": _non_neg_int(raw.get("compactions")) or 0,
        "pending_explicit_compaction": raw.get("pending_explicit_compaction") is True,
        "last_level": last_level,
        "turns_since_notice": _non_neg_int(raw.get("turns_since_notice")) or 0,
        "last_user_input_hash": last_hash,
        "model": model,
        "context_window": context_window,
        "context_ratio": context_ratio,
        "updated_at": now_iso,
    }, True


def _prune_stale_sessions(sessions_dir: Path, keep_path: Path, now_dt: datetime) -> None:
    try:
        if not sessions_dir.is_dir():
            return
        keep_resolved = keep_path.resolve()
        cutoff = now_dt - timedelta(days=STALE_SESSION_DAYS)
        entries = list(sessions_dir.iterdir())
    except OSError:
        return

    for entry in entries:
        try:
            if not entry.is_file() or entry.suffix != ".json":
                continue
            if entry.resolve() == keep_resolved:
                continue
            data = read_json_safe(entry, default={})
            raw_ts = data.get("updated_at")
            updated_dt: datetime | None = None
            if isinstance(raw_ts, str) and raw_ts.strip():
                try:
                    updated_dt = parse_iso_utc(raw_ts)
                except ValueError:
                    updated_dt = None
            if updated_dt is None:
                updated_dt = datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc)
            if updated_dt < cutoff:
                entry.unlink(missing_ok=True)
                (entry.parent / f"{entry.name}.lock").unlink(missing_ok=True)
        except OSError:
            continue


def _tail_transcript(transcript_path: Path, state: dict[str, Any]) -> None:
    try:
        if not transcript_path.is_file():
            return
        with open(transcript_path, "rb") as handle:
            file_size = os.fstat(handle.fileno()).st_size
            byte_offset = state["byte_offset"]
            if file_size < byte_offset:
                byte_offset = 0
                state["byte_offset"] = 0
                state["last_step_index"] = None
                state["pending_explicit_compaction"] = False
            if file_size == byte_offset:
                return
            handle.seek(byte_offset)
            chunk = handle.read()
    except OSError:
        return

    if not chunk:
        return

    last_nl = chunk.rfind(b"\n")
    if last_nl == -1:
        # Incomplete trailing line without a newline: leave byte_offset unchanged.
        return

    complete_bytes = chunk[: last_nl + 1]
    state["byte_offset"] = byte_offset + last_nl + 1

    text = complete_bytes.decode("utf-8", errors="replace")
    for raw_line in text.split("\n"):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            step = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(step, dict):
            continue

        if "step_index" in step:
            idx = _non_neg_int(step["step_index"])
            if idx is None:
                continue
            last_idx = state["last_step_index"]
            if last_idx is not None and idx <= last_idx:
                continue
            state["last_step_index"] = idx

        step_type = step.get("type")
        upper_type = step_type.strip().upper() if isinstance(step_type, str) else ""
        if is_explicit_compaction_step(step):
            state["compactions"] += 1
            state["pending_explicit_compaction"] = True

        if upper_type != "PLANNER_RESPONSE":
            continue

        step_model = step.get("model")
        if isinstance(step_model, str) and step_model.strip():
            state["model"] = step_model.strip()

        inp = _non_neg_int(step.get("input_tokens"))
        cached = _non_neg_int(step.get("cache_read_tokens"))
        if inp is None or cached is None:
            continue

        ctx_tokens = inp + cached
        prev_tokens = state["last_context_tokens"]
        if state.get("pending_explicit_compaction"):
            state["pending_explicit_compaction"] = False
        elif (
            prev_tokens is not None
            and prev_tokens >= COMPACTION_MIN_PREV_TOKENS
            and ctx_tokens <= int(prev_tokens * COMPACTION_DROP_RATIO)
        ):
            state["compactions"] += 1

        state["last_context_tokens"] = ctx_tokens
        peak = state["peak_context_tokens"]
        if peak is None or ctx_tokens > peak:
            state["peak_context_tokens"] = ctx_tokens


def _compute_level(compactions: int, ratio: float | None) -> int:
    if compactions >= L2_COMPACTION_THRESHOLD or (
        ratio is not None and ratio >= L2_RATIO_THRESHOLD
    ):
        return 2
    if compactions >= L1_COMPACTION_THRESHOLD or (
        ratio is not None and ratio >= L1_RATIO_THRESHOLD
    ):
        return 1
    return 0


def _build_notification(level: int, state: dict[str, Any]) -> dict[str, Any]:
    tokens = state["last_context_tokens"]
    window = state["context_window"]
    ratio = state["context_ratio"]
    compactions = state["compactions"]

    tokens_str = str(tokens) if tokens is not None else "unknown"
    window_str = str(window) if window is not None else "unknown"
    ratio_str = f"{ratio * 100:.1f}%" if ratio is not None else "unknown"

    if level >= 2:
        guidance = (
            "CRITICAL context saturation or repeated compactions. "
            "Stop adding non-essential work and execute a verified context handoff "
            "immediately via context-handoff (handoff_cli.py assess)."
        )
    else:
        guidance = (
            "Approaching context limit or post-compaction drift risk. "
            "Plan a clean context handoff at the next safe boundary via "
            "context-handoff (handoff_cli.py assess)."
        )

    sys_text = (
        f"CONTEXT HANDOFF HEALTH CHECK [L{level}]: "
        f"context_tokens={tokens_str}, context_window={window_str}, "
        f"ratio={ratio_str}, compactions={compactions}. {guidance}"
    )
    if len(sys_text) > MAX_SYSTEM_MESSAGE_CHARS:
        sys_text = sys_text[: MAX_SYSTEM_MESSAGE_CHARS - 3] + "..."

    msg_obj: dict[str, Any] = {"systemMessage": sys_text}
    if level >= 2:
        msg_obj["metadata"] = {
            "user_markdown": (
                f"Context health critical (L2: {ratio_str} window, "
                f"{compactions} compactions) — consider handing off to a fresh conversation."
            )
        }
    return {"injectSteps": [{"systemMessage": msg_obj}]}


def _refresh_window_and_ratio(state: dict[str, Any], data_dir: Path) -> float | None:
    """Update state's context_window and context_ratio from model and observed tokens."""
    ctx_window = lookup_context_window(state["model"], data_dir=data_dir)
    state["context_window"] = ctx_window
    ctx_tokens = state["last_context_tokens"]
    ctx_ratio = (
        (ctx_tokens / ctx_window)
        if (ctx_tokens is not None and ctx_window is not None and ctx_window > 0)
        else None
    )
    state["context_ratio"] = ctx_ratio
    return ctx_ratio


def _handle_session_start(payload: dict[str, Any], conv_id: str) -> dict[str, Any]:
    data_dir = resolve_plugin_data_dir()
    state_path = session_state_path(data_dir, conv_id)
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat().replace("+00:00", "Z")
    model_name = payload.get("modelName")

    def _init_state(current: dict[str, Any]) -> dict[str, Any]:
        state, _ = _normalize_state(current, now_iso)
        if state["model"] is None and isinstance(model_name, str) and model_name.strip():
            state["model"] = model_name.strip()
        _refresh_window_and_ratio(state, data_dir)
        return state

    locked_update_json(state_path, _init_state)
    _prune_stale_sessions(state_path.parent, state_path, now_dt)
    return {}


def _handle_pre_invocation(payload: dict[str, Any], conv_id: str) -> dict[str, Any]:
    data_dir = resolve_plugin_data_dir()
    state_path = session_state_path(data_dir, conv_id)
    now_iso = utc_now_iso()

    transcript_raw = payload.get("transcriptPath")
    model_name = payload.get("modelName")
    invocation_num = _non_neg_int(payload.get("invocationNum"))
    last_user_input = payload.get("lastUserInput")
    input_hash = (
        sha256_text(last_user_input)
        if isinstance(last_user_input, str) and last_user_input
        else ""
    )

    response_holder: list[dict[str, Any]] = [{}]

    def _update_state(current: dict[str, Any]) -> dict[str, Any]:
        state, has_existing_state = _normalize_state(current, now_iso)
        prev_hash = state["last_user_input_hash"]
        is_new_turn = has_existing_state and (
            invocation_num == 1
            or (bool(input_hash) and input_hash != prev_hash)
        )

        if isinstance(model_name, str) and model_name.strip():
            state["model"] = model_name.strip()

        if isinstance(transcript_raw, str) and transcript_raw.strip():
            _tail_transcript(Path(transcript_raw).expanduser(), state)

        ctx_ratio = _refresh_window_and_ratio(state, data_dir)

        level = _compute_level(state["compactions"], ctx_ratio)
        prev_level = state["last_level"]
        should_notify = False

        if level > prev_level:
            should_notify = True
            state["last_level"] = level
            state["turns_since_notice"] = 0
        elif level >= 1:
            state["last_level"] = level
            if is_new_turn:
                state["turns_since_notice"] += 1
                if state["turns_since_notice"] >= REMINDER_TURN_INTERVAL:
                    should_notify = True
                    state["turns_since_notice"] = 0
        else:
            state["last_level"] = 0
            state["turns_since_notice"] = 0

        if input_hash:
            state["last_user_input_hash"] = input_hash
        state["updated_at"] = now_iso

        if should_notify:
            response_holder[0] = _build_notification(level, state)
        else:
            response_holder[0] = {}
        return state

    locked_update_json(state_path, _update_state)
    return response_holder[0]


def process_hook_payload(raw_stdin: str) -> dict[str, Any]:
    """Process one Antigravity hook stdin payload in strict Fail-Open mode."""
    try:
        payload = json.loads(raw_stdin)
    except (json.JSONDecodeError, ValueError, TypeError):
        return {}

    if not isinstance(payload, dict):
        return {}

    event_name = payload.get("hookEventName")
    raw_conv_id = payload.get("conversationId")
    if not isinstance(raw_conv_id, str) or not raw_conv_id.strip():
        return {}
    conv_id = raw_conv_id.strip()

    try:
        if event_name == "SessionStart":
            return _handle_session_start(payload, conv_id)
        if event_name == "PreInvocation":
            return _handle_pre_invocation(payload, conv_id)
    except (OSError, ValueError, TypeError):
        return {}

    return {}


def main() -> int:
    try:
        raw_stdin = sys.stdin.read()
        result = process_hook_payload(raw_stdin)
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    except Exception:
        try:
            sys.stdout.write("{}\n")
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
