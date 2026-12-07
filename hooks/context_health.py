#!/usr/bin/env python3
"""Fail-open passive incremental telemetry hook for context-handoff."""

from __future__ import annotations

import json
import os
import shlex
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = (
    Path(__file__).resolve().parent.parent / "skills" / "context-handoff" / "scripts"
)
_CLI_PATH = _SCRIPTS_DIR / "handoff_cli.py"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from handoff_core import (  # noqa: E402
    fcntl,
    is_burst_headroom_hit,
    is_compaction_drop,
    is_explicit_compaction_step,
    load_plugin_config,
    locked_update_json,
    parse_iso_utc,
    read_json_safe,
    resolve_context_window,
    resolve_monitoring_thresholds,
    resolve_plugin_data_dir,
    resolve_quality_check_tokens,
    session_state_path,
    sha256_text,
    utc_now_iso,
)

SCHEMA_VERSION = 1
STALE_SESSION_DAYS = 30
L2_COMPACTION_THRESHOLD = 1
BURST_WINDOW_SIZE = 5
REMINDER_TURN_INTERVAL = 8
L2_HIGH_PRESSURE_TURN_INTERVAL = 3
L2_RATIO_JUMP_STEP = 0.05
MAX_SYSTEM_MESSAGE_CHARS = 900
MAX_TAIL_BYTES_PER_CALL = 4 * 1024 * 1024
MAX_PRUNE_ENTRIES_PER_CALL = 50
HOOK_LOCK_TIMEOUT_SEC = 0.25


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
        "last_output_tokens": 0,
        "pending_bytes": 0,
        "cache_field_missing": False,
        "compactions": 0,
        "pending_explicit_compaction": False,
        "last_notified_compactions": 0,
        "last_notified_ratio": None,
        "recent_deltas": [],
        "recent_max_delta": 0,
        "last_level": 0,
        "quality_check_emitted": False,
        "turns_since_notice": 0,
        "last_user_input_hash": "",
        "model": None,
        "context_window": None,
        "window_source": "unknown",
        "context_ratio": None,
        "last_trigger_reason": None,
        "updated_at": now_iso,
    }


def _normalize_state(raw: Any, now_iso: str) -> tuple[dict[str, Any], bool]:
    if not isinstance(raw, dict) or raw.get("schema_version") != SCHEMA_VERSION:
        return _default_state(now_iso), False

    raw_model = raw.get("model")
    model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None

    raw_notified_ratio = raw.get("last_notified_ratio")
    last_notified_ratio = (
        float(raw_notified_ratio)
        if isinstance(raw_notified_ratio, (int, float))
        and not isinstance(raw_notified_ratio, bool)
        else None
    )

    raw_level = raw.get("last_level")
    last_level = raw_level if type(raw_level) is int and raw_level in (0, 1, 2) else 0

    raw_hash = raw.get("last_user_input_hash")
    last_hash = raw_hash if isinstance(raw_hash, str) else ""

    raw_deltas = raw.get("recent_deltas")
    recent_deltas: list[int] = []
    if isinstance(raw_deltas, list):
        for item in raw_deltas[-BURST_WINDOW_SIZE:]:
            val = _non_neg_int(item)
            if val is not None and val > 0:
                recent_deltas.append(val)
    recent_max_delta = (
        max(recent_deltas)
        if recent_deltas
        else (_non_neg_int(raw.get("recent_max_delta")) or 0)
    )

    raw_reason = raw.get("last_trigger_reason")
    last_trigger_reason = (
        raw_reason.strip()
        if isinstance(raw_reason, str) and raw_reason.strip()
        else None
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "byte_offset": _non_neg_int(raw.get("byte_offset")) or 0,
        "last_step_index": _non_neg_int(raw.get("last_step_index")),
        "last_context_tokens": _non_neg_int(raw.get("last_context_tokens")),
        "last_output_tokens": _non_neg_int(raw.get("last_output_tokens")) or 0,
        "pending_bytes": _non_neg_int(raw.get("pending_bytes")) or 0,
        "cache_field_missing": raw.get("cache_field_missing") is True,
        "compactions": _non_neg_int(raw.get("compactions")) or 0,
        "pending_explicit_compaction": raw.get("pending_explicit_compaction") is True,
        "last_notified_compactions": _non_neg_int(raw.get("last_notified_compactions")) or 0,
        "last_notified_ratio": last_notified_ratio,
        "recent_deltas": recent_deltas,
        "recent_max_delta": recent_max_delta,
        "last_level": last_level,
        "quality_check_emitted": raw.get("quality_check_emitted") is True,
        "turns_since_notice": _non_neg_int(raw.get("turns_since_notice")) or 0,
        "last_user_input_hash": last_hash,
        "model": model,
        "context_window": None,
        "window_source": "unknown",
        "context_ratio": None,
        "last_trigger_reason": last_trigger_reason,
        "updated_at": now_iso,
    }, True


def _safe_unlink_lock(lock_path: Path) -> None:
    if not lock_path.exists():
        return
    if fcntl is None:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        return
    try:
        with open(lock_path, "r+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                lock_path.unlink(missing_ok=True)
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    except (BlockingIOError, OSError):
        pass


def _prune_stale_sessions(sessions_dir: Path, keep_path: Path, now_dt: datetime) -> None:
    try:
        if not sessions_dir.is_dir():
            return
        keep_resolved = keep_path.resolve()
        keep_lock_resolved = (keep_path.parent / f"{keep_path.name}.lock").resolve()
        cutoff = now_dt - timedelta(days=STALE_SESSION_DAYS)
        entries = list(sessions_dir.iterdir())
    except OSError:
        return

    scanned = 0
    for entry in entries:
        if scanned >= MAX_PRUNE_ENTRIES_PER_CALL:
            break
        try:
            if not entry.is_file():
                continue
            resolved = entry.resolve()
            if resolved in {keep_resolved, keep_lock_resolved}:
                continue
            if entry.suffix == ".json":
                scanned += 1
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
                    _safe_unlink_lock(entry.parent / f"{entry.name}.lock")
            elif entry.name.endswith(".json.lock") or entry.suffix == ".tmp":
                mtime_dt = datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc)
                if mtime_dt < cutoff:
                    if entry.name.endswith(".json.lock"):
                        _safe_unlink_lock(entry)
                    else:
                        entry.unlink(missing_ok=True)
        except OSError:
            continue


def _tail_transcript(transcript_path: Path, state: dict[str, Any]) -> None:
    raw_lines: list[bytes] = []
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
                state["last_context_tokens"] = None
                state["last_output_tokens"] = 0
                state["pending_bytes"] = 0
                state["cache_field_missing"] = False
                state["compactions"] = 0
                state["pending_explicit_compaction"] = False
                state["recent_deltas"] = []
                state["recent_max_delta"] = 0
            if file_size == byte_offset:
                return
            handle.seek(byte_offset)
            consumed = 0
            while consumed < MAX_TAIL_BYTES_PER_CALL:
                raw_line = handle.readline()
                if not raw_line:
                    break
                if not raw_line.endswith(b"\n"):
                    # Incomplete trailing line; stop before consuming it.
                    break
                raw_lines.append(raw_line)
                consumed += len(raw_line)
            if not raw_lines:
                return
            state["byte_offset"] = byte_offset + consumed
    except OSError:
        return

    for raw_line_bytes in raw_lines:
        stripped = raw_line_bytes.decode("utf-8", errors="replace").strip()
        if not stripped:
            continue
        try:
            step = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(step, dict):
            continue

        step_type = step.get("type")
        upper_type = step_type.strip().upper() if isinstance(step_type, str) else ""

        if "step_index" in step:
            idx = _non_neg_int(step["step_index"])
            if idx is None:
                continue
            last_idx = state["last_step_index"]
            if last_idx is not None:
                if idx < last_idx:
                    if upper_type != "USER_INPUT":
                        continue
                    # Antigravity Revert/Rewind appends USER_INPUT at an earlier step_index.
                    state["last_step_index"] = idx
                    state["pending_explicit_compaction"] = False
                    state["last_context_tokens"] = None
                    state["last_output_tokens"] = 0
                    state["pending_bytes"] = 0
                elif idx == last_idx:
                    continue
                else:
                    state["last_step_index"] = idx
            else:
                state["last_step_index"] = idx

        if is_explicit_compaction_step(step):
            state["compactions"] += 1
            state["pending_explicit_compaction"] = True

        if upper_type != "PLANNER_RESPONSE":
            state["pending_bytes"] = _non_neg_int(state.get("pending_bytes")) or 0
            state["pending_bytes"] += len(raw_line_bytes)
            continue

        state["pending_bytes"] = 0
        out_tok = _non_neg_int(step.get("output_tokens"))
        state["last_output_tokens"] = out_tok or 0

        step_model = step.get("model")
        if isinstance(step_model, str) and step_model.strip():
            state["model"] = step_model.strip()

        inp = _non_neg_int(step.get("input_tokens"))
        cached = _non_neg_int(step.get("cache_read_tokens"))
        if inp is None:
            state["pending_explicit_compaction"] = False
            continue
        if cached is None:
            cached = 0
            state["cache_field_missing"] = True

        ctx_tokens = inp + cached
        prev_tokens = state["last_context_tokens"]
        compacted_this_step = False
        if state.get("pending_explicit_compaction"):
            state["pending_explicit_compaction"] = False
            compacted_this_step = True
        elif is_compaction_drop(prev_tokens, ctx_tokens):
            state["compactions"] += 1
            compacted_this_step = True

        if compacted_this_step:
            state["recent_deltas"] = []
            state["recent_max_delta"] = 0
        elif prev_tokens is not None and ctx_tokens > prev_tokens:
            delta = ctx_tokens - prev_tokens
            deltas = list(state.get("recent_deltas") or [])
            deltas.append(delta)
            if len(deltas) > BURST_WINDOW_SIZE:
                deltas = deltas[-BURST_WINDOW_SIZE:]
            state["recent_deltas"] = deltas
            state["recent_max_delta"] = max(deltas)

        state["last_context_tokens"] = ctx_tokens


def _effective_burst_delta(state: dict[str, Any], last_user_input: Any = None) -> int:
    pending_bytes = _non_neg_int(state.get("pending_bytes")) or 0
    if isinstance(last_user_input, str) and last_user_input:
        pending_bytes += len(last_user_input.encode("utf-8", errors="replace"))
    pending_est = pending_bytes // 4
    out_tok = _non_neg_int(state.get("last_output_tokens")) or 0
    return max(state["recent_max_delta"], out_tok + pending_est)


def _compute_level_and_reason(
    state: dict[str, Any],
    thresholds: dict[str, float],
    *,
    effective_delta: int | None = None,
) -> tuple[int, str | None]:
    compactions = state["compactions"]
    ratio = state["context_ratio"]
    tokens = state["last_context_tokens"]
    window = state["context_window"]
    burst_delta = state["recent_max_delta"] if effective_delta is None else effective_delta

    l1_ratio = thresholds["l1_ratio"]
    l2_ratio = thresholds["l2_ratio"]
    burst_l2_ratio = thresholds["burst_l2_ratio"]

    if compactions >= L2_COMPACTION_THRESHOLD:
        return 2, "compaction_loss"
    if ratio is not None and ratio >= l2_ratio:
        return 2, "ratio_l2"
    if is_burst_headroom_hit(tokens, window, burst_delta, burst_l2_ratio):
        return 2, "burst_headroom_l2"
    if ratio is not None and ratio >= l1_ratio:
        return 1, "ratio_l1"
    return 0, None


def _assess_command(conv_id: str, data_dir: Path | None = None) -> str:
    cmd = (
        f"python3 {shlex.quote(str(_CLI_PATH))} assess "
        f"--from-state --conversation-id {shlex.quote(conv_id)}"
    )
    if data_dir is not None:
        cmd += f" --data-dir {shlex.quote(str(data_dir))}"
    return cmd


def _format_system_message(
    header: str,
    state: dict[str, Any],
    guidance: str,
    *,
    include_delta_compactions: bool = False,
) -> dict[str, Any]:
    tokens = state["last_context_tokens"]
    window = state["context_window"]
    ratio = state["context_ratio"]
    model = state.get("model")

    tokens_str = str(tokens) if tokens is not None else "unknown"
    window_str = str(window) if window is not None else "unknown"
    ratio_str = f"{ratio * 100:.1f}%" if ratio is not None else "unknown"

    metrics_parts = [
        f"context_tokens={tokens_str}",
        f"context_window={window_str}",
        f"ratio={ratio_str}",
    ]
    if isinstance(model, str) and model.strip():
        metrics_parts.append(f"model={model.strip()}")
    if include_delta_compactions:
        metrics_parts.append(f"recent_max_delta={state['recent_max_delta']}")
        metrics_parts.append(f"compactions={state['compactions']}")
    metrics = ", ".join(metrics_parts)

    sys_text = f"{header}: {metrics}. {guidance}"
    if len(sys_text) > MAX_SYSTEM_MESSAGE_CHARS:
        sys_text = sys_text[: MAX_SYSTEM_MESSAGE_CHARS - 3] + "..."

    # Emit plain systemMessage without nested `metadata` to avoid silent drop by Antigravity hook parser.
    return {"injectSteps": [{"systemMessage": {"systemMessage": sys_text}}]}


def _build_notification(
    level: int,
    reason: str | None,
    state: dict[str, Any],
    conv_id: str,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    window_source = state.get("window_source") or "unknown"
    reason_str = reason or "unknown"
    assess_cmd = _assess_command(conv_id, data_dir)

    if level >= 2 and reason == "compaction_loss":
        guidance = (
            "Lossy compaction occurred; earlier raw details may be lost. "
            "ACTION: Warn the user in their reply language, verify on-disk state, mark unverified "
            f"recollections as UNVERIFIED, run `{assess_cmd}`, and offer a handoff now."
        )
    elif level >= 2:
        guidance = (
            "Approaching lossy compaction cliff. "
            "ACTION: Warn the user in their reply language with current usage, finish only the "
            f"minimal safe step, run `{assess_cmd}`, and ask whether to hand off now "
            "(or proceed if standing authorization exists)."
        )
    else:
        guidance = (
            "Approaching pre-compaction handoff zone. "
            "ACTION: Answer normally, then add one concise sentence noting context usage and "
            "offering a lossless context-handoff at the next safe boundary."
        )

    header = (
        f"CONTEXT HANDOFF HEALTH CHECK [L{level}] "
        f"(reason={reason_str}, window_source={window_source})"
    )
    return _format_system_message(
        header,
        state,
        guidance,
        include_delta_compactions=True,
    )


def _build_quality_check_notification(
    state: dict[str, Any],
    qc_tokens: int,
    conv_id: str,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    window_source = state.get("window_source") or "unknown"
    assess_cmd = _assess_command(conv_id, data_dir)
    guidance = (
        "Long context quality self-check (one-shot). "
        "ACTION: Silently check for stale exploration noise, phase transition, or drift "
        "(repeating failures, forgetting constraints, conflating VERIFIED/UNVERIFIED). "
        "If clean, stay silent. Otherwise run "
        f"`{assess_cmd} --degradation-signals <n>` and offer a clean context-handoff."
    )
    header = (
        "CONTEXT HANDOFF QUALITY CHECK "
        f"(reason=quality_check_tokens, threshold={qc_tokens}, window_source={window_source})"
    )
    return _format_system_message(header, state, guidance)


def _refresh_window_and_ratio(
    state: dict[str, Any],
    cfg: dict[str, Any],
) -> float | None:
    """Update state's context_window, window_source, and context_ratio."""
    ctx_window, window_source = resolve_context_window(state["model"], cfg=cfg)
    state["context_window"] = ctx_window
    state["window_source"] = window_source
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
    cfg = load_plugin_config(data_dir)
    state_path = session_state_path(data_dir, conv_id)
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat().replace("+00:00", "Z")
    model_name = payload.get("modelName")

    def _init_state(current: dict[str, Any]) -> dict[str, Any]:
        state, _ = _normalize_state(current, now_iso)
        if state["model"] is None and isinstance(model_name, str) and model_name.strip():
            state["model"] = model_name.strip()
        _refresh_window_and_ratio(state, cfg)
        return state

    locked_update_json(state_path, _init_state, timeout_sec=HOOK_LOCK_TIMEOUT_SEC)
    _prune_stale_sessions(state_path.parent, state_path, now_dt)
    return {}


def _handle_pre_invocation(payload: dict[str, Any], conv_id: str) -> dict[str, Any]:
    data_dir = resolve_plugin_data_dir()
    cfg = load_plugin_config(data_dir)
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
        # Antigravity PreInvocation invocationNum is 0-indexed (0 = first call of a user turn).
        is_new_turn = has_existing_state and (
            invocation_num == 0
            or (bool(input_hash) and input_hash != prev_hash)
        )

        if isinstance(model_name, str) and model_name.strip():
            state["model"] = model_name.strip()

        if isinstance(transcript_raw, str) and transcript_raw.strip():
            _tail_transcript(Path(transcript_raw).expanduser(), state)

        _refresh_window_and_ratio(state, cfg)
        thresholds = resolve_monitoring_thresholds(cfg=cfg)
        eff_delta = _effective_burst_delta(state, last_user_input)

        level, reason = _compute_level_and_reason(
            state, thresholds, effective_delta=eff_delta
        )
        prev_level = state["last_level"]
        should_notify = False
        should_quality_check = False
        qc_threshold: int | None = None

        if level > prev_level:
            should_notify = True
            state["last_level"] = level
            state["quality_check_emitted"] = True
            state["turns_since_notice"] = 0
        elif level >= 2:
            state["last_level"] = 2
            state["quality_check_emitted"] = True
            ratio = state["context_ratio"]
            last_notified_ratio = state["last_notified_ratio"]
            high_pressure_l2 = (
                reason in {"ratio_l2", "burst_headroom_l2"}
                or (ratio is not None and ratio >= thresholds["l2_ratio"])
                or is_burst_headroom_hit(
                    state["last_context_tokens"],
                    state["context_window"],
                    eff_delta,
                    thresholds["burst_l2_ratio"],
                )
            )
            ratio_jumped = bool(
                high_pressure_l2
                and ratio is not None
                and last_notified_ratio is not None
                and (ratio - last_notified_ratio) >= L2_RATIO_JUMP_STEP - 1e-9
            )
            turn_interval = (
                L2_HIGH_PRESSURE_TURN_INTERVAL
                if high_pressure_l2
                else REMINDER_TURN_INTERVAL
            )
            if state["compactions"] > state["last_notified_compactions"] or ratio_jumped:
                should_notify = True
                state["turns_since_notice"] = 0
            elif is_new_turn:
                state["turns_since_notice"] += 1
                if state["turns_since_notice"] >= turn_interval:
                    should_notify = True
                    state["turns_since_notice"] = 0
        elif level == 1:
            state["last_level"] = 1
            state["quality_check_emitted"] = True
        else:
            state["last_level"] = 0
            state["turns_since_notice"] = 0
            if not state["quality_check_emitted"]:
                qc_threshold = resolve_quality_check_tokens(cfg=cfg)
                cur_tokens = state["last_context_tokens"]
                if (
                    qc_threshold is not None
                    and cur_tokens is not None
                    and cur_tokens >= qc_threshold
                ):
                    should_quality_check = True
                    state["quality_check_emitted"] = True
                    reason = "quality_check_tokens"

        state["last_trigger_reason"] = reason
        if should_notify and level >= 2:
            state["last_notified_compactions"] = state["compactions"]
            state["last_notified_ratio"] = state["context_ratio"]

        if input_hash:
            state["last_user_input_hash"] = input_hash
        state["updated_at"] = now_iso

        if should_notify:
            response_holder[0] = _build_notification(level, reason, state, conv_id, data_dir)
        elif should_quality_check and qc_threshold is not None:
            response_holder[0] = _build_quality_check_notification(
                state, qc_threshold, conv_id, data_dir
            )
        else:
            response_holder[0] = {}
        return state

    locked_update_json(state_path, _update_state, timeout_sec=HOOK_LOCK_TIMEOUT_SEC)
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
