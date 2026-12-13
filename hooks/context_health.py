#!/usr/bin/env python3
"""Fail-open passive incremental telemetry hook for context-handoff."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import sys
import time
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
    FAILED_STEP_STATUSES,
    IN_PROGRESS_STEP_STATUSES,
    _infer_installed_plugin_dir_name,
    format_utc_z,
    is_burst_headroom_hit,
    is_compaction_drop,
    is_explicit_compaction_step,
    is_usable_model_name,
    load_plugin_config,
    locked_update_json,
    parse_iso_utc,
    read_json_safe,
    resolve_context_window,
    resolve_handoff_retention_days,
    resolve_monitoring_thresholds,
    resolve_plugin_data_dir,
    resolve_quality_check_steps,
    resolve_quality_check_tokens,
    safe_unlink_lock,
    session_state_path,
    sha256_text,
    utc_now_iso,
)

SCHEMA_VERSION = 2
STALE_SESSION_DAYS = 30
L2_COMPACTION_THRESHOLD = 1
BURST_WINDOW_SIZE = 5
REMINDER_TURN_INTERVAL = 8
L2_HIGH_PRESSURE_TURN_INTERVAL = 3
L2_RATIO_JUMP_STEP = 0.05
MAX_SYSTEM_MESSAGE_CHARS = 900
MAX_TAIL_BYTES_PER_CALL = 4 * 1024 * 1024
MAX_LINE_BYTES = 512 * 1024
MAX_PRUNE_ENTRIES_PER_CALL = 50
MAX_PRUNE_SCAN_ENTRIES = 500
PRUNE_TIME_BUDGET_SEC = 0.25
HOOK_LOCK_TIMEOUT_SEC = 0.75

MAX_PENDING_TOOL_CALLS = 64
MAX_READ_HASHES = 128
MAX_COMPACTION_STEPS = 64
TOOL_OUTCOME_WINDOW = 12
READ_OUTCOME_WINDOW = 20
TRUNCATED_WINDOW = 15

# Objective pollution / attention-decay signal thresholds
SOFT_TRIM_MIN_TOKENS = 80_000
SOFT_TRIM_RATIO = 0.88
SOFT_TRIM_MIN_DROP = 15_000
SOFT_TRIM_LOSS_MIN = 2
LONG_TRAJ_STEPS = 100
LONG_TRAJ_MIN_TOKENS = 100_000
LONG_TRAJ_INVOCATION_NUM = 25
THRASH_CONSECUTIVE_FAILS = 4
THRASH_SAME_CALL_STREAK = 3
THRASH_WINDOW_MIN = 8
THRASH_FAIL_MIN = 4
THRASH_FAIL_RATIO = 0.50
REREAD_MIN_STEP_GAP = 2
REREAD_WINDOW_MIN = 8
REREAD_COUNT_MIN = 4
REREAD_RATIO = 0.25
POST_COMPACTION_REREADS_MIN = 2
NOISE_MIN_TOKENS = 120_000
NOISE_TRUNCATED_MIN = 3
NOISE_LARGE_OUTPUT_BYTES = 32_768
QC_MIN_TURN_COOLDOWN = 3
REWIND_CHURN_MIN = 2
REWIND_MIN_TOKENS = 100_000
PHASE_READ_CALLS_MIN = 25
PHASE_DELTA_TOKENS_MIN = 80_000
QC_STEPS_MIN_TOKENS = 60_000

_TOKEN_PRESSURE_REASONS = frozenset({
    "ratio_l1",
    "ratio_l2",
    "burst_headroom_l2",
    "compaction_loss",
    "l1_degradation_l2",
})

_READ_TOOLS = frozenset({
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "grep_search",
    "find_by_name",
    "list_dir",
    "read_resource",
    "list_resources",
})
_WRITE_TOOLS = frozenset({
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "apply_patch",
})
_PATH_ARG_KEYS = frozenset({
    "path",
    "file_path",
    "filepath",
    "targetfile",
    "target_file",
    "absolutepath",
    "absolute_path",
    "directorypath",
    "searchpath",
    "searchdirectory",
})
_STEP_TYPE_PEEK_RE = re.compile(r'"type"\s*:\s*"(PLANNER_RESPONSE|GENERIC|USER_INPUT|SYSTEM_MESSAGE|CHECKPOINT)"')
_REAL_TOOL_TRUNCATION_RE = re.compile(
    r"(?:The tool's output was truncated|<truncated \d+ of \d+ bytes)",
    re.IGNORECASE,
)
_FAILED_EXIT_RE = re.compile(r"Command exited with code [1-9]\d*")
_OK_EXIT_RE = re.compile(r"Command exited with code 0\b")
_FAILED_PREFIX_RE = re.compile(
    r"^(?:Error:|Traceback \(most recent call last\):|Encountered error in tool execution:)",
    re.MULTILINE,
)


def _non_neg_int(value: Any) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return None


def _is_subagent_session(payload: dict[str, Any]) -> bool:
    """Return True when hook payload or environment identifies a child subagent session."""
    for key in ("parentConversationId", "parent_conversation_id"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return True
    for key in ("isSubagent", "is_subagent", "subagent"):
        if payload.get(key) is True:
            return True
    if os.environ.get("ANTIGRAVITY_PARENT_CONVERSATION_ID", "").strip():
        return True
    if os.environ.get("ANTIGRAVITY_IS_SUBAGENT", "").strip().lower() in {"1", "true", "yes"}:
        return True
    return False


def _resolve_tail_target(transcript_path: Path) -> Path:
    """Prefer compact sibling transcript.jsonl over transcript_full.jsonl when present."""
    if transcript_path.name == "transcript_full.jsonl":
        compact_sibling = transcript_path.parent / "transcript.jsonl"
        if compact_sibling.is_file():
            return compact_sibling
    return transcript_path


def _branch_reset_defaults() -> dict[str, Any]:
    """Single source of truth for per-branch derived telemetry fields reset on rewind/truncation."""
    return {
        "last_context_tokens": None,
        "last_step_model": None,
        "last_step_in_progress": False,
        "last_output_tokens": 0,
        "pending_bytes": 0,
        "pending_explicit_compaction": False,
        "pending_tool_calls": [],
        "recent_deltas": [],
        "recent_max_delta": 0,
        "effective_burst_delta": 0,
        "last_level": 0,
        "max_notified_level": 0,
        "ratio_l1_notified": False,
        "notified_this_turn": False,
        "turns_since_qc": 0,
        "last_notified_ratio": None,
        "quality_check_emitted": False,
        "emitted_qc_reasons": [],
        "turns_since_notice": 0,
        "soft_trims": 0,
        "recent_tool_outcomes": [],
        "consecutive_tool_failures": 0,
        "last_call_sig": "",
        "same_call_retry_streak": 0,
        "recent_read_outcomes": [],
        "recent_truncated": [],
        "exploration_read_calls": 0,
        "exploration_delta_tokens": 0,
        "prev_step_was_read": False,
        "phase_transition_detected": False,
        "auto_signals": [],
    }


def _default_state(now_iso: str) -> dict[str, Any]:
    state: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "transcript_name": None,
        "transcript_dev": None,
        "transcript_ino": None,
        "transcript_mtime_ns": None,
        "head_sample_hash": "",
        "tail_sample_hash": "",
        "last_usage_offset": None,
        "last_usage_len": 0,
        "last_usage_hash": "",
        "byte_offset": 0,
        "last_step_index": None,
        "cache_field_missing": False,
        "seen_cache_field": False,
        "compactions": 0,
        "compaction_steps": [],
        "last_notified_compactions": 0,
        "skip_to_newline": False,
        "last_user_input_hash": "",
        "model": None,
        "context_window": None,
        "window_source": "unknown",
        "context_ratio": None,
        "last_trigger_reason": None,
        "planner_steps": 0,
        "tool_calls_total": 0,
        "rewind_count": 0,
        "read_hashes": {},
        "post_compaction_rereads": 0,
        "updated_at": now_iso,
    }
    state.update(_branch_reset_defaults())
    return state


def _norm_bin_list(raw: Any, limit: int) -> list[int]:
    if not isinstance(raw, list):
        return []
    return [1 if item == 1 else 0 for item in raw[-limit:] if item in (0, 1)]


def _normalize_state(raw: Any, now_iso: str) -> tuple[dict[str, Any], bool]:
    if not isinstance(raw, dict) or raw.get("schema_version") not in (1, SCHEMA_VERSION):
        return _default_state(now_iso), False

    raw_model = raw.get("model")
    model = raw_model.strip() if is_usable_model_name(raw_model) else None

    raw_step_model = raw.get("last_step_model")
    last_step_model = raw_step_model.strip() if is_usable_model_name(raw_step_model) else None

    raw_tx_name = raw.get("transcript_name")
    transcript_name = (
        raw_tx_name.strip() if isinstance(raw_tx_name, str) and raw_tx_name.strip() else None
    )

    raw_comp_steps = raw.get("compaction_steps")
    compaction_steps: list[int] = []
    if isinstance(raw_comp_steps, list):
        for item in raw_comp_steps[-MAX_COMPACTION_STEPS:]:
            val = _non_neg_int(item)
            if val is not None:
                compaction_steps.append(val)
    compactions_val = _non_neg_int(raw.get("compactions")) or 0
    if compaction_steps and compactions_val < len(compaction_steps):
        compactions_val = len(compaction_steps)

    raw_notified_ratio = raw.get("last_notified_ratio")
    last_notified_ratio = (
        float(raw_notified_ratio)
        if isinstance(raw_notified_ratio, (int, float))
        and not isinstance(raw_notified_ratio, bool)
        and math.isfinite(float(raw_notified_ratio))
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

    raw_qc_reasons = raw.get("emitted_qc_reasons")
    emitted_qc_reasons = (
        [str(x) for x in raw_qc_reasons if isinstance(x, str) and x][:32]
        if isinstance(raw_qc_reasons, list)
        else (["quality_check_tokens"] if raw.get("quality_check_emitted") is True else [])
    )

    raw_pending = raw.get("pending_tool_calls")
    pending_tool_calls: list[list[Any]] = []
    if isinstance(raw_pending, list):
        for item in raw_pending[-MAX_PENDING_TOOL_CALLS:]:
            if (
                isinstance(item, list)
                and len(item) == 4
                and isinstance(item[0], str)
                and isinstance(item[1], str)
                and isinstance(item[2], bool)
                and isinstance(item[3], bool)
            ):
                pending_tool_calls.append(item)

    raw_reads = raw.get("read_hashes")
    read_hashes: dict[str, list[Any]] = {}
    if isinstance(raw_reads, dict):
        for k, v in list(raw_reads.items())[-MAX_READ_HASHES:]:
            if (
                isinstance(k, str)
                and isinstance(v, list)
                and len(v) == 3
                and type(v[0]) is int
                and isinstance(v[1], str)
                and type(v[2]) is int
            ):
                read_hashes[k] = v

    raw_auto = raw.get("auto_signals")
    auto_signals = (
        sorted({s for s in raw_auto if isinstance(s, str) and s})
        if isinstance(raw_auto, list)
        else []
    )

    raw_sig = raw.get("last_call_sig")
    last_call_sig = raw_sig if isinstance(raw_sig, str) else ""

    raw_head_hash = raw.get("head_sample_hash")
    head_sample_hash = raw_head_hash if isinstance(raw_head_hash, str) else ""

    raw_tail_hash = raw.get("tail_sample_hash")
    tail_sample_hash = raw_tail_hash if isinstance(raw_tail_hash, str) else ""

    raw_usage_hash = raw.get("last_usage_hash")
    last_usage_hash = raw_usage_hash if isinstance(raw_usage_hash, str) else ""

    raw_max_level = _non_neg_int(raw.get("max_notified_level"))
    max_notified_level = max(raw_max_level if raw_max_level in (0, 1, 2) else 0, last_level)
    ratio_l1_notified = (
        raw.get("ratio_l1_notified") is True
        or raw.get("last_trigger_reason") in {"ratio_l1", "ratio_l2", "l1_degradation_l2"}
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "transcript_name": transcript_name,
        "transcript_dev": _non_neg_int(raw.get("transcript_dev")),
        "transcript_ino": _non_neg_int(raw.get("transcript_ino")),
        "transcript_mtime_ns": _non_neg_int(raw.get("transcript_mtime_ns")),
        "head_sample_hash": head_sample_hash,
        "tail_sample_hash": tail_sample_hash,
        "last_usage_offset": _non_neg_int(raw.get("last_usage_offset")),
        "last_usage_len": _non_neg_int(raw.get("last_usage_len")) or 0,
        "last_usage_hash": last_usage_hash,
        "byte_offset": _non_neg_int(raw.get("byte_offset")) or 0,
        "last_step_index": _non_neg_int(raw.get("last_step_index")),
        "last_step_in_progress": raw.get("last_step_in_progress") is True,
        "last_context_tokens": _non_neg_int(raw.get("last_context_tokens")),
        "last_output_tokens": _non_neg_int(raw.get("last_output_tokens")) or 0,
        "pending_bytes": _non_neg_int(raw.get("pending_bytes")) or 0,
        "cache_field_missing": raw.get("cache_field_missing") is True,
        "seen_cache_field": raw.get("seen_cache_field") is True,
        "compactions": compactions_val,
        "compaction_steps": compaction_steps,
        "pending_explicit_compaction": raw.get("pending_explicit_compaction") is True,
        "last_notified_compactions": _non_neg_int(raw.get("last_notified_compactions")) or 0,
        "last_notified_ratio": last_notified_ratio,
        "recent_deltas": recent_deltas,
        "recent_max_delta": recent_max_delta,
        "effective_burst_delta": _non_neg_int(raw.get("effective_burst_delta")) or recent_max_delta,
        "skip_to_newline": raw.get("skip_to_newline") is True,
        "last_level": last_level,
        "max_notified_level": max_notified_level,
        "ratio_l1_notified": ratio_l1_notified,
        "notified_this_turn": raw.get("notified_this_turn") is True,
        "turns_since_qc": _non_neg_int(raw.get("turns_since_qc")) or 0,
        "quality_check_emitted": raw.get("quality_check_emitted") is True or bool(emitted_qc_reasons),
        "emitted_qc_reasons": emitted_qc_reasons,
        "turns_since_notice": _non_neg_int(raw.get("turns_since_notice")) or 0,
        "last_user_input_hash": last_hash,
        "model": model,
        "last_step_model": last_step_model,
        "context_window": None,
        "window_source": "unknown",
        "context_ratio": None,
        "last_trigger_reason": last_trigger_reason,
        "planner_steps": _non_neg_int(raw.get("planner_steps")) or 0,
        "tool_calls_total": _non_neg_int(raw.get("tool_calls_total")) or 0,
        "rewind_count": _non_neg_int(raw.get("rewind_count")) or 0,
        "soft_trims": _non_neg_int(raw.get("soft_trims")) or 0,
        "pending_tool_calls": pending_tool_calls,
        "recent_tool_outcomes": _norm_bin_list(raw.get("recent_tool_outcomes"), TOOL_OUTCOME_WINDOW),
        "consecutive_tool_failures": _non_neg_int(raw.get("consecutive_tool_failures")) or 0,
        "last_call_sig": last_call_sig,
        "same_call_retry_streak": _non_neg_int(raw.get("same_call_retry_streak")) or 0,
        "read_hashes": read_hashes,
        "recent_read_outcomes": _norm_bin_list(raw.get("recent_read_outcomes"), READ_OUTCOME_WINDOW),
        "post_compaction_rereads": _non_neg_int(raw.get("post_compaction_rereads")) or 0,
        "recent_truncated": _norm_bin_list(raw.get("recent_truncated"), TRUNCATED_WINDOW),
        "exploration_read_calls": _non_neg_int(raw.get("exploration_read_calls")) or 0,
        "exploration_delta_tokens": _non_neg_int(raw.get("exploration_delta_tokens")) or 0,
        "prev_step_was_read": raw.get("prev_step_was_read") is True,
        "phase_transition_detected": raw.get("phase_transition_detected") is True,
        "auto_signals": auto_signals,
        "updated_at": now_iso,
    }, True


_PRUNE_CURSOR_FILENAME = ".prune_cursor"
_PRUNABLE_HANDOFF_STATES = frozenset({"ARCHIVED", "BLOCKED", "PREPARED"})


def _safe_managed_subdir(parent_dir: Path, subdir_name: str | None = None) -> Path | None:
    """Return resolved path for a managed directory only if it is NOT a symlink."""
    try:
        target = (parent_dir / subdir_name) if subdir_name is not None else parent_dir
        if target.is_symlink() or not target.is_dir():
            return None
        resolved_target = target.resolve()
        if subdir_name is not None:
            resolved_parent = parent_dir.resolve()
            if resolved_target.parent != resolved_parent:
                return None
        return resolved_target
    except OSError:
        return None


def _list_sorted_dir_entries(managed_dir: Path) -> list[os.DirEntry[str]]:
    """Collect regular non-symlink directory entries sorted deterministically by name."""
    entries: list[os.DirEntry[str]] = []
    with os.scandir(managed_dir) as it:
        for dir_entry in it:
            if dir_entry.name == _PRUNE_CURSOR_FILENAME:
                continue
            try:
                if dir_entry.is_file(follow_symlinks=False):
                    entries.append(dir_entry)
            except OSError:
                continue
    entries.sort(key=lambda e: e.name)
    return entries


def _read_prune_cursor(managed_dir: Path) -> str:
    cursor_path = managed_dir / _PRUNE_CURSOR_FILENAME
    try:
        if cursor_path.is_symlink() or not cursor_path.is_file():
            return ""
        raw = cursor_path.read_text(encoding="utf-8")[:256].strip()
        return raw if raw and "/" not in raw and "\\" not in raw else ""
    except OSError:
        return ""


def _write_prune_cursor(managed_dir: Path, cursor_name: str | None) -> None:
    cursor_path = managed_dir / _PRUNE_CURSOR_FILENAME
    try:
        if cursor_path.is_symlink():
            return
        if not cursor_name:
            cursor_path.unlink(missing_ok=True)
            return
        cursor_path.write_text(cursor_name + "\n", encoding="utf-8")
    except OSError:
        pass


def _rotate_entries_from_cursor(
    entries: list[os.DirEntry[str]],
    cursor: str,
) -> list[os.DirEntry[str]]:
    if not cursor or not entries:
        return entries
    for idx, entry in enumerate(entries):
        if entry.name > cursor:
            return entries[idx:] + entries[:idx]
    return entries


def _parse_entry_updated_dt(
    data: dict[str, Any],
    mtime_dt: datetime,
    *,
    keys: tuple[str, ...] = ("updated_at",),
) -> datetime:
    for ts_key in keys:
        raw_ts = data.get(ts_key)
        if isinstance(raw_ts, str) and raw_ts.strip():
            try:
                return parse_iso_utc(raw_ts)
            except ValueError:
                continue
    return mtime_dt


def _is_plugin_session_dict(data: dict[str, Any]) -> bool:
    return isinstance(data, dict) and ("schema_version" in data or "updated_at" in data)


def _is_plugin_handoff_packet_file(path: Path) -> bool:
    """Return True only if path is a non-symlink file starting with our packet header."""
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with open(path, "rb") as handle:
            head = handle.read(1024).decode("utf-8", errors="ignore")
    except OSError:
        return False
    lines = [ln.strip() for ln in head.splitlines() if ln.strip()]
    if not lines or lines[0] != "# Context Handoff Packet":
        return False
    return any(ln.startswith("- Handoff ID:") for ln in lines[1:12])


def _prune_stale_sessions(sessions_dir: Path, keep_path: Path, now_dt: datetime) -> None:
    managed_sessions = _safe_managed_subdir(sessions_dir)
    if managed_sessions is None:
        return
    try:
        keep_resolved = keep_path.resolve()
        keep_lock_resolved = (keep_path.parent / f"{keep_path.name}.lock").resolve()
        cutoff = now_dt - timedelta(days=STALE_SESSION_DAYS)
        deadline = time.monotonic() + PRUNE_TIME_BUDGET_SEC
        sorted_entries = _list_sorted_dir_entries(managed_sessions)
    except OSError:
        return

    cursor = _read_prune_cursor(managed_sessions)
    ordered = _rotate_entries_from_cursor(sorted_entries, cursor)

    scanned = 0
    pruned = 0
    truncated = False
    last_scanned_name: str | None = None
    for dir_entry in ordered:
        if (
            pruned >= MAX_PRUNE_ENTRIES_PER_CALL
            or scanned >= MAX_PRUNE_SCAN_ENTRIES
            or time.monotonic() >= deadline
        ):
            truncated = True
            break
        try:
            entry = Path(dir_entry.path)
            resolved = entry.resolve()
            if resolved in {keep_resolved, keep_lock_resolved}:
                last_scanned_name = dir_entry.name
                continue
            scanned += 1
            last_scanned_name = dir_entry.name
            if entry.suffix == ".json":
                st = dir_entry.stat(follow_symlinks=False)
                mtime_dt = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                data = read_json_safe(entry, default={})
                if not _is_plugin_session_dict(data):
                    continue
                updated_dt = _parse_entry_updated_dt(data, mtime_dt)
                if updated_dt < cutoff:
                    lock_path = entry.parent / f"{entry.name}.lock"

                    def _session_still_stale(target: Path = entry) -> bool:
                        if target.is_symlink() or not target.is_file():
                            return False
                        cur_mtime = datetime.fromtimestamp(
                            target.stat().st_mtime, tz=timezone.utc
                        )
                        cur_data = read_json_safe(target, default={})
                        if not _is_plugin_session_dict(cur_data):
                            return False
                        return _parse_entry_updated_dt(cur_data, cur_mtime) < cutoff

                    if safe_unlink_lock(
                        lock_path,
                        unlink_target=entry,
                        should_unlink=_session_still_stale,
                    ):
                        pruned += 1
            elif entry.name.endswith(".json.lock"):
                paired_json = entry.with_name(entry.name[: -len(".lock")])
                if paired_json.exists():
                    continue
                mtime_dt = datetime.fromtimestamp(
                    dir_entry.stat(follow_symlinks=False).st_mtime, tz=timezone.utc
                )
                if mtime_dt < cutoff and safe_unlink_lock(
                    entry,
                    should_unlink=lambda p=paired_json: not p.exists(),
                ):
                    pruned += 1
            elif entry.suffix == ".tmp":
                mtime_dt = datetime.fromtimestamp(
                    dir_entry.stat(follow_symlinks=False).st_mtime, tz=timezone.utc
                )
                if mtime_dt < cutoff:
                    entry.unlink(missing_ok=True)
                    pruned += 1
        except OSError:
            continue

    _write_prune_cursor(managed_sessions, last_scanned_name if truncated else None)


def _resolve_managed_backup_path(backups_dir: Path | None, raw_path: Any) -> Path | None:
    """Return resolved path only when it is a regular non-symlink file inside backups_dir."""
    if backups_dir is None or not isinstance(raw_path, str) or not raw_path.strip():
        return None
    try:
        candidate = Path(raw_path.strip()).expanduser()
        if candidate.is_symlink():
            return None
        resolved = candidate.resolve()
        if resolved.parent != backups_dir or not resolved.is_file():
            return None
        return resolved
    except OSError:
        return None


def _is_prunable_handoff_record(
    target: Path,
    cutoff: datetime,
    *,
    expected_backup_raw: Any | None = None,
    check_backup_unchanged: bool = False,
) -> bool:
    if target.is_symlink() or not target.is_file():
        return False
    mtime_dt = datetime.fromtimestamp(target.stat().st_mtime, tz=timezone.utc)
    data = read_json_safe(target, default={})
    if not isinstance(data, dict) or not data:
        return False
    lifecycle = data.get("lifecycle_state")
    if not isinstance(lifecycle, str) or lifecycle not in _PRUNABLE_HANDOFF_STATES:
        return False
    if data.get("dispatch_lease") or data.get("archival_lease"):
        return False
    if check_backup_unchanged and data.get("backup_packet_path") != expected_backup_raw:
        return False
    updated_dt = _parse_entry_updated_dt(
        data, mtime_dt, keys=("updated_at", "created_at")
    )
    return updated_dt < cutoff


def _is_managed_tmp_file(name: str) -> bool:
    """Return True only for dot-prefixed atomic temp files created by this plugin."""
    return name.startswith(".") and name.endswith(".tmp") and len(name) > len("..tmp")


_UNSET: Any = object()


def _prune_stale_handoffs(
    data_dir: Path,
    now_dt: datetime,
    retention_days: int | None,
    *,
    max_scan_entries: int | None = _UNSET,
    time_budget_sec: float | None = None,
) -> dict[str, Any]:
    """Fail-open, bounded pruning of expired terminal/abandoned handoffs and orphan backups."""
    summary: dict[str, Any] = {
        "pruned": 0,
        "handoffs_complete": True,
        "backups_skipped_reason": None,
    }
    if retention_days is None or retention_days <= 0:
        return summary
    scan_limit: int | None = MAX_PRUNE_SCAN_ENTRIES if max_scan_entries is _UNSET else max_scan_entries
    budget_sec = PRUNE_TIME_BUDGET_SEC if time_budget_sec is None else max(0.001, float(time_budget_sec))
    try:
        cutoff = now_dt - timedelta(days=retention_days)
        deadline = time.monotonic() + budget_sec
    except OSError:
        return summary

    handoffs_dir = _safe_managed_subdir(data_dir, "handoffs")
    backups_dir = _safe_managed_subdir(data_dir, "backups")
    # If handoffs exists as a symlink, abort completely so we never touch backups blindly.
    try:
        if (data_dir / "handoffs").is_symlink():
            summary["handoffs_complete"] = False
            summary["backups_skipped_reason"] = "symlink_handoffs_dir"
            return summary
    except OSError:
        summary["handoffs_complete"] = False
        summary["backups_skipped_reason"] = "io_error"
        return summary

    pruned = 0
    handoffs_complete = True
    protected_backups: set[Path] = set()
    backup_ref_counts: dict[Path, int] = {}
    candidate_records: list[tuple[Path, Any, Path | None]] = []

    # Pass 1: inspect handoff .json files using a dedicated budget (never starved by .json.lock
    # files or backups/) and rotate via .prune_cursor across calls.
    # Backup deletion (both paired and orphan) is ONLY permitted when ALL .json files were scanned.
    if handoffs_dir is not None:
        try:
            sorted_entries = _list_sorted_dir_entries(handoffs_dir)
        except OSError:
            summary["handoffs_complete"] = False
            summary["backups_skipped_reason"] = "io_error"
            return summary
        json_entries = [e for e in sorted_entries if e.name.endswith(".json")]
        other_handoff_entries = [e for e in sorted_entries if not e.name.endswith(".json")]

        handoff_cursor = _read_prune_cursor(handoffs_dir)
        ordered_json = _rotate_entries_from_cursor(json_entries, handoff_cursor)
        json_scanned = 0
        json_truncated = False
        last_json_name: str | None = None

        for dir_entry in ordered_json:
            if (scan_limit is not None and json_scanned >= scan_limit) or time.monotonic() >= deadline:
                json_truncated = True
                handoffs_complete = False
                break
            try:
                entry = Path(dir_entry.path)
                json_scanned += 1
                last_json_name = dir_entry.name
                data = read_json_safe(entry, default={})
                raw_bp = data.get("backup_packet_path") if isinstance(data, dict) else None
                managed_bp = _resolve_managed_backup_path(backups_dir, raw_bp)
                if managed_bp is not None:
                    backup_ref_counts[managed_bp] = backup_ref_counts.get(managed_bp, 0) + 1
                if _is_prunable_handoff_record(entry, cutoff):
                    candidate_records.append((entry, raw_bp, managed_bp))
                elif managed_bp is not None:
                    protected_backups.add(managed_bp)
            except OSError:
                handoffs_complete = False
                continue

        _write_prune_cursor(handoffs_dir, last_json_name if json_truncated else None)

        # Pass 2: delete eligible handoff states after re-verifying under lock;
        # only unlink the explicitly owned backup when Pass 1 completed with full reference visibility.
        for entry, raw_bp, managed_bp in candidate_records:
            if pruned >= MAX_PRUNE_ENTRIES_PER_CALL or time.monotonic() >= deadline:
                break
            try:
                lock_path = entry.parent / f"{entry.name}.lock"

                def _handoff_still_prunable(
                    target: Path = entry,
                    exp_bp: Any = raw_bp,
                ) -> bool:
                    return _is_prunable_handoff_record(
                        target,
                        cutoff,
                        expected_backup_raw=exp_bp,
                        check_backup_unchanged=True,
                    )

                if safe_unlink_lock(
                    lock_path,
                    unlink_target=entry,
                    should_unlink=_handoff_still_prunable,
                ):
                    pruned += 1
                    if managed_bp is not None:
                        rem = backup_ref_counts.get(managed_bp, 1) - 1
                        backup_ref_counts[managed_bp] = rem
                        if (
                            handoffs_complete
                            and rem <= 0
                            and managed_bp not in protected_backups
                            and backups_dir is not None
                        ):
                            try:
                                if (
                                    not managed_bp.is_symlink()
                                    and managed_bp.resolve().parent == backups_dir
                                ):
                                    managed_bp.unlink(missing_ok=True)
                            except OSError:
                                pass
                elif managed_bp is not None:
                    protected_backups.add(managed_bp)
            except OSError:
                if managed_bp is not None:
                    protected_backups.add(managed_bp)
                continue

        # Clean up orphan locks and stale managed dot-prefixed tmp files inside handoffs_dir
        other_scanned = 0
        for dir_entry in other_handoff_entries:
            if (
                pruned >= MAX_PRUNE_ENTRIES_PER_CALL
                or (scan_limit is not None and other_scanned >= scan_limit)
                or time.monotonic() >= deadline
            ):
                break
            try:
                other_scanned += 1
                entry = Path(dir_entry.path)
                if entry.name.endswith(".json.lock"):
                    paired_json = entry.with_name(entry.name[: -len(".lock")])
                    if paired_json.exists():
                        continue
                    mtime_dt = datetime.fromtimestamp(
                        dir_entry.stat(follow_symlinks=False).st_mtime,
                        tz=timezone.utc,
                    )
                    if mtime_dt < cutoff and safe_unlink_lock(
                        entry,
                        should_unlink=lambda p=paired_json: not p.exists(),
                    ):
                        pruned += 1
                elif _is_managed_tmp_file(entry.name):
                    mtime_dt = datetime.fromtimestamp(
                        dir_entry.stat(follow_symlinks=False).st_mtime,
                        tz=timezone.utc,
                    )
                    if mtime_dt < cutoff:
                        entry.unlink(missing_ok=True)
                        pruned += 1
            except OSError:
                continue

    # Pass 3: prune stale orphan plugin backups and managed temp files inside backups_dir
    # using a dedicated scan budget. Only runs when handoffs/ was fully scanned with complete
    # reference visibility and backups/ is a real non-symlink dir.
    if handoffs_complete and backups_dir is not None:
        try:
            sorted_backups = _list_sorted_dir_entries(backups_dir)
        except OSError:
            summary["pruned"] = pruned
            summary["handoffs_complete"] = handoffs_complete
            summary["backups_skipped_reason"] = "io_error"
            return summary
        cursor = _read_prune_cursor(backups_dir)
        ordered_backups = _rotate_entries_from_cursor(sorted_backups, cursor)
        backups_scanned = 0
        backups_truncated = False
        last_backup_name: str | None = None

        for dir_entry in ordered_backups:
            if (
                pruned >= MAX_PRUNE_ENTRIES_PER_CALL
                or (scan_limit is not None and backups_scanned >= scan_limit)
                or time.monotonic() >= deadline
            ):
                backups_truncated = True
                break
            try:
                backups_scanned += 1
                last_backup_name = dir_entry.name
                if dir_entry.is_symlink():
                    continue
                entry = Path(dir_entry.path)
                resolved_entry = entry.resolve()
                if resolved_entry.parent != backups_dir:
                    continue
                if resolved_entry in protected_backups:
                    continue
                mtime_dt = datetime.fromtimestamp(
                    dir_entry.stat(follow_symlinks=False).st_mtime,
                    tz=timezone.utc,
                )
                if mtime_dt >= cutoff:
                    continue
                if entry.suffix == ".md":
                    if handoffs_dir is not None and (handoffs_dir / f"{entry.stem}.json").exists():
                        continue
                    if not _is_plugin_handoff_packet_file(entry):
                        continue
                    entry.unlink(missing_ok=True)
                    pruned += 1
                elif _is_managed_tmp_file(entry.name):
                    entry.unlink(missing_ok=True)
                    pruned += 1
            except OSError:
                continue

        _write_prune_cursor(backups_dir, last_backup_name if backups_truncated else None)
    elif not handoffs_complete:
        summary["backups_skipped_reason"] = "incomplete_handoffs_scan"

    summary["pruned"] = pruned
    summary["handoffs_complete"] = handoffs_complete
    return summary


def _is_artifact_path(
    raw_path: str,
    artifact_dir: str | None = None,
    conv_id: str | None = None,
) -> bool:
    """Return True if raw_path points inside Antigravity's per-conversation artifact directory."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return False
    norm = raw_path.strip().replace("\\", "/")
    if "/.gemini/antigravity/brain/" in norm:
        return True
    if conv_id and f"/brain/{conv_id}/" in norm:
        return True
    if isinstance(artifact_dir, str) and artifact_dir.strip():
        art_norm = artifact_dir.strip().replace("\\", "/").rstrip("/")
        if norm == art_norm or norm.startswith(art_norm + "/"):
            return True
        try:
            if Path(raw_path.strip()).expanduser().resolve().is_relative_to(
                Path(artifact_dir.strip()).expanduser().resolve()
            ):
                return True
        except OSError:
            pass
    return False


def _fingerprint_tool_call(
    call: dict[str, Any],
    *,
    artifact_dir: str | None = None,
    conv_id: str | None = None,
) -> tuple[str, str, bool, bool]:
    """Return privacy-safe (sig_hash_12, path_hash_12, is_read, is_write) for a tool call."""
    raw_name = call.get("name")
    name = raw_name.strip().lower() if isinstance(raw_name, str) else ""
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    try:
        canonical = json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        canonical = str(sorted(args.keys()))
    sig_hash = sha256_text(f"{name}:{canonical}")[:12]

    path_hash = ""
    raw_target_path = ""
    for key, val in args.items():
        if isinstance(key, str) and key.lower() in _PATH_ARG_KEYS and isinstance(val, str) and val.strip():
            raw_target_path = val.strip()
            path_hash = sha256_text(raw_target_path)[:12]
            break

    is_artifact = bool(raw_target_path and _is_artifact_path(raw_target_path, artifact_dir, conv_id))
    return (
        sig_hash,
        path_hash,
        (name in _READ_TOOLS) and not is_artifact,
        (name in _WRITE_TOOLS) and not is_artifact,
    )


def _is_failed_generic_step(step: dict[str, Any], *, is_read: bool = False) -> bool:
    status = step.get("status")
    if isinstance(status, str) and status.strip().upper() in FAILED_STEP_STATUSES:
        return True
    if is_read:
        return False
    content = step.get("content")
    if isinstance(content, str) and content:
        head = content[:1024]
        if _FAILED_EXIT_RE.search(head):
            return True
        if _OK_EXIT_RE.search(head):
            return False
        if _FAILED_PREFIX_RE.search(head[:400]):
            return True
    return False


def _record_compaction(state: dict[str, Any], step_idx_val: int | None) -> None:
    steps = list(state.get("compaction_steps") or [])
    cur_compactions = _non_neg_int(state.get("compactions")) or 0
    base = max(0, cur_compactions - len(steps))
    step_no = (
        step_idx_val
        if step_idx_val is not None
        else (_non_neg_int(state.get("planner_steps")) or 0)
    )
    steps.append(step_no)
    if len(steps) > MAX_COMPACTION_STEPS:
        overflow = len(steps) - MAX_COMPACTION_STEPS
        base += overflow
        steps = steps[-MAX_COMPACTION_STEPS:]
    state["compaction_steps"] = steps
    state["compactions"] = base + len(steps)


def _reset_derived_scan_state(state: dict[str, Any]) -> None:
    state.update(_branch_reset_defaults())
    state["byte_offset"] = 0
    state["last_step_index"] = None
    state["cache_field_missing"] = False
    state["seen_cache_field"] = False
    state["compactions"] = 0
    state["compaction_steps"] = []
    state["last_notified_compactions"] = 0
    state["skip_to_newline"] = False
    state["last_trigger_reason"] = None
    state["planner_steps"] = 0
    state["tool_calls_total"] = 0
    state["rewind_count"] = 0
    state["read_hashes"] = {}
    state["post_compaction_rereads"] = 0
    state["transcript_dev"] = None
    state["transcript_ino"] = None
    state["transcript_mtime_ns"] = None
    state["head_sample_hash"] = ""
    state["tail_sample_hash"] = ""
    state["last_usage_offset"] = None
    state["last_usage_len"] = 0
    state["last_usage_hash"] = ""


def _apply_rewind(state: dict[str, Any], idx: int) -> None:
    """Roll back derived branch telemetry when Antigravity appends a rewound USER_INPUT."""
    prev_last_idx = _non_neg_int(state.get("last_step_index"))
    old_steps = _non_neg_int(state.get("planner_steps")) or 0
    old_comp_steps = list(state.get("compaction_steps") or [])
    comp_base = max(0, (_non_neg_int(state.get("compactions")) or 0) - len(old_comp_steps))
    kept_comp_steps = [s for s in old_comp_steps if s < idx]
    new_compactions = comp_base + len(kept_comp_steps)

    state.update(_branch_reset_defaults())
    state["last_step_index"] = idx
    if prev_last_idx is not None and prev_last_idx > 0 and idx < prev_last_idx and old_steps > 0:
        scaled_steps = max(0, round(old_steps * idx / prev_last_idx))
        state["planner_steps"] = min(old_steps, idx, scaled_steps)
    else:
        state["planner_steps"] = min(old_steps, idx)
    state["rewind_count"] = (_non_neg_int(state.get("rewind_count")) or 0) + 1
    state["compaction_steps"] = kept_comp_steps
    state["compactions"] = new_compactions
    state["last_notified_compactions"] = min(
        _non_neg_int(state.get("last_notified_compactions")) or 0,
        new_compactions,
    )
    if new_compactions == 0:
        state["post_compaction_rereads"] = 0
    state["read_hashes"] = {
        k: v for k, v in (state.get("read_hashes") or {}).items() if v[0] < idx
    }


def _peek_oversized_type(head_bytes: bytes, tail_bytes: bytes) -> str:
    head_text = head_bytes[:2048].decode("utf-8", errors="replace")
    match = _STEP_TYPE_PEEK_RE.search(head_text)
    if match:
        return match.group(1).strip().upper()
    if tail_bytes:
        tail_text = tail_bytes[-2048:].decode("utf-8", errors="replace")
        match = _STEP_TYPE_PEEK_RE.search(tail_text)
        if match:
            return match.group(1).strip().upper()
    return ""


def _read_transcript_entries(
    transcript_path: Path,
    state: dict[str, Any],
) -> tuple[list[bytes | tuple[str, int, str]], bool]:
    """Incrementally read bounded new JSONL lines from transcript_path."""
    raw_entries: list[bytes | tuple[str, int, str]] = []
    hit_byte_cap = False
    try:
        if not transcript_path.is_file():
            return [], True
        prev_name = state.get("transcript_name")
        if prev_name is not None and prev_name != transcript_path.name:
            _reset_derived_scan_state(state)
        state["transcript_name"] = transcript_path.name

        with open(transcript_path, "rb") as handle:
            fstat = os.fstat(handle.fileno())
            file_size = fstat.st_size
            cur_dev = int(fstat.st_dev)
            cur_ino = int(fstat.st_ino)
            cur_mtime_ns = int(fstat.st_mtime_ns)
            byte_offset = state["byte_offset"]
            prev_dev = state.get("transcript_dev")
            prev_ino = state.get("transcript_ino")
            prev_mtime_ns = state.get("transcript_mtime_ns")
            prev_head_hash = state.get("head_sample_hash") or ""
            prev_tail_hash = state.get("tail_sample_hash") or ""
            prev_usage_offset = _non_neg_int(state.get("last_usage_offset"))
            prev_usage_len = _non_neg_int(state.get("last_usage_len")) or 0
            prev_usage_hash = state.get("last_usage_hash") or ""

            replaced_or_rewritten = False
            if file_size < byte_offset:
                replaced_or_rewritten = True
            elif byte_offset > 0:
                if (
                    prev_dev is not None
                    and prev_ino is not None
                    and (cur_dev != prev_dev or cur_ino != prev_ino)
                ):
                    replaced_or_rewritten = True
                elif (
                    file_size == byte_offset
                    and prev_mtime_ns is not None
                    and cur_mtime_ns != prev_mtime_ns
                ):
                    replaced_or_rewritten = True
                else:
                    if prev_head_hash:
                        handle.seek(0)
                        cur_head_hash = hashlib.sha256(
                            handle.read(min(256, byte_offset))
                        ).hexdigest()[:16]
                        if cur_head_hash != prev_head_hash:
                            replaced_or_rewritten = True
                    if not replaced_or_rewritten and prev_tail_hash:
                        sample_start = max(0, byte_offset - 256)
                        handle.seek(sample_start)
                        sample_bytes = handle.read(byte_offset - sample_start)
                        cur_tail_hash = hashlib.sha256(sample_bytes).hexdigest()[:16]
                        if cur_tail_hash != prev_tail_hash:
                            replaced_or_rewritten = True
                    if (
                        not replaced_or_rewritten
                        and prev_usage_hash
                        and prev_usage_offset is not None
                        and prev_usage_len > 0
                        and (prev_usage_offset + prev_usage_len) <= byte_offset
                    ):
                        handle.seek(prev_usage_offset)
                        cur_usage_hash = hashlib.sha256(
                            handle.read(prev_usage_len)
                        ).hexdigest()[:16]
                        if cur_usage_hash != prev_usage_hash:
                            replaced_or_rewritten = True

            if replaced_or_rewritten:
                byte_offset = 0
                _reset_derived_scan_state(state)
                state["transcript_name"] = transcript_path.name

            state["transcript_dev"] = cur_dev
            state["transcript_ino"] = cur_ino
            state["transcript_mtime_ns"] = cur_mtime_ns

            if file_size == byte_offset:
                return [], not bool(state.get("skip_to_newline"))
            handle.seek(byte_offset)
            consumed = 0
            if state.get("skip_to_newline"):
                while consumed < MAX_TAIL_BYTES_PER_CALL:
                    chunk = handle.readline(min(MAX_LINE_BYTES, MAX_TAIL_BYTES_PER_CALL - consumed))
                    if not chunk:
                        break
                    consumed += len(chunk)
                    if chunk.endswith(b"\n"):
                        state["skip_to_newline"] = False
                        break
                if state.get("skip_to_newline"):
                    new_offset = byte_offset + consumed
                    state["byte_offset"] = new_offset
                    if new_offset > 0:
                        handle.seek(0)
                        state["head_sample_hash"] = hashlib.sha256(
                            handle.read(min(256, new_offset))
                        ).hexdigest()[:16]
                        s_start = max(0, new_offset - 256)
                        handle.seek(s_start)
                        state["tail_sample_hash"] = hashlib.sha256(
                            handle.read(new_offset - s_start)
                        ).hexdigest()[:16]
                    return [], False
            while consumed < MAX_TAIL_BYTES_PER_CALL:
                raw_line = handle.readline(MAX_LINE_BYTES + 1)
                if not raw_line:
                    break
                if len(raw_line) > MAX_LINE_BYTES:
                    head_sample = raw_line[:2048]
                    tail_sample = raw_line[-2048:]
                    discarded = len(raw_line)
                    found_newline = raw_line.endswith(b"\n")
                    while not found_newline and (consumed + discarded) < MAX_TAIL_BYTES_PER_CALL:
                        chunk = handle.readline(MAX_LINE_BYTES)
                        if not chunk:
                            break
                        discarded += len(chunk)
                        tail_sample = chunk[-2048:]
                        if chunk.endswith(b"\n"):
                            found_newline = True
                            break
                    peek_type = _peek_oversized_type(head_sample, tail_sample)
                    if not found_newline:
                        if (consumed + discarded) >= MAX_TAIL_BYTES_PER_CALL:
                            consumed += discarded
                            state["skip_to_newline"] = True
                            hit_byte_cap = True
                            raw_entries.append(("oversized", discarded, peek_type))
                        break
                    consumed += discarded
                    raw_entries.append(("oversized", discarded, peek_type))
                    continue
                if not raw_line.endswith(b"\n"):
                    break
                line_offset = byte_offset + consumed
                if b'"input_tokens"' in raw_line:
                    u_len = min(len(raw_line), 4096)
                    state["last_usage_offset"] = line_offset
                    state["last_usage_len"] = u_len
                    state["last_usage_hash"] = hashlib.sha256(raw_line[:u_len]).hexdigest()[:16]
                raw_entries.append(raw_line)
                consumed += len(raw_line)
            if consumed >= MAX_TAIL_BYTES_PER_CALL and (byte_offset + consumed) < file_size:
                hit_byte_cap = True
            if consumed == 0:
                return [], not hit_byte_cap
            new_offset = byte_offset + consumed
            state["byte_offset"] = new_offset
            if new_offset > 0:
                handle.seek(0)
                state["head_sample_hash"] = hashlib.sha256(
                    handle.read(min(256, new_offset))
                ).hexdigest()[:16]
                s_start = max(0, new_offset - 256)
                handle.seek(s_start)
                state["tail_sample_hash"] = hashlib.sha256(
                    handle.read(new_offset - s_start)
                ).hexdigest()[:16]
            return raw_entries, not hit_byte_cap
    except OSError:
        return [], True


def _fold_oversized_entry(state: dict[str, Any], discarded_bytes: int, peek_type: str) -> None:
    if peek_type == "PLANNER_RESPONSE":
        state["pending_bytes"] = 0
        state["pending_tool_calls"] = []
        state["prev_step_was_read"] = False
        return
    state["pending_bytes"] = (_non_neg_int(state.get("pending_bytes")) or 0) + discarded_bytes
    rec_trunc = list(state.get("recent_truncated") or [])
    rec_trunc.append(1)
    state["recent_truncated"] = rec_trunc[-TRUNCATED_WINDOW:]
    if peek_type in {"GENERIC", ""}:
        pending_q = list(state.get("pending_tool_calls") or [])
        if pending_q:
            pending_q.pop(0)
            state["pending_tool_calls"] = pending_q
            outcomes = list(state.get("recent_tool_outcomes") or [])
            outcomes.append(0)
            state["recent_tool_outcomes"] = outcomes[-TOOL_OUTCOME_WINDOW:]
            state["consecutive_tool_failures"] = 0
            state["same_call_retry_streak"] = 0
            state["last_call_sig"] = ""


def _fold_generic_step(state: dict[str, Any], step: dict[str, Any], raw_len: int) -> None:
    step_status = step.get("status")
    upper_status = step_status.strip().upper() if isinstance(step_status, str) else ""
    if upper_status in IN_PROGRESS_STEP_STATUSES:
        return

    state["pending_bytes"] = (_non_neg_int(state.get("pending_bytes")) or 0) + raw_len
    content_raw = step.get("content")
    is_trunc = bool(
        raw_len >= NOISE_LARGE_OUTPUT_BYTES
        or (
            isinstance(content_raw, str)
            and (
                len(content_raw) >= NOISE_LARGE_OUTPUT_BYTES
                or _REAL_TOOL_TRUNCATION_RE.search(content_raw[:2048])
            )
        )
    )
    rec_trunc = list(state.get("recent_truncated") or [])
    rec_trunc.append(1 if is_trunc else 0)
    state["recent_truncated"] = rec_trunc[-TRUNCATED_WINDOW:]

    pending_q = list(state.get("pending_tool_calls") or [])
    if not pending_q:
        return
    sig_hash, _path_hash, is_read, _is_write = pending_q.pop(0)
    state["pending_tool_calls"] = pending_q
    failed = _is_failed_generic_step(step, is_read=is_read)
    outcomes = list(state.get("recent_tool_outcomes") or [])
    outcomes.append(1 if failed else 0)
    state["recent_tool_outcomes"] = outcomes[-TOOL_OUTCOME_WINDOW:]
    if failed:
        state["consecutive_tool_failures"] = (
            (_non_neg_int(state.get("consecutive_tool_failures")) or 0) + 1
        )
        if sig_hash == state.get("last_call_sig"):
            state["same_call_retry_streak"] = (
                (_non_neg_int(state.get("same_call_retry_streak")) or 0) + 1
            )
        else:
            state["last_call_sig"] = sig_hash
            state["same_call_retry_streak"] = 1
    else:
        state["consecutive_tool_failures"] = 0
        state["same_call_retry_streak"] = 0
        state["last_call_sig"] = ""


def _fold_planner_step(
    state: dict[str, Any],
    step: dict[str, Any],
    step_idx_val: int | None,
    *,
    artifact_dir: str | None = None,
    conv_id: str | None = None,
) -> None:
    step_status = step.get("status")
    upper_status = step_status.strip().upper() if isinstance(step_status, str) else ""
    if upper_status in IN_PROGRESS_STEP_STATUSES:
        return

    state["pending_bytes"] = 0
    state["pending_tool_calls"] = []
    out_tok = _non_neg_int(step.get("output_tokens"))
    out_val = out_tok or 0
    state["last_output_tokens"] = out_val

    step_failed = upper_status in FAILED_STEP_STATUSES
    if not step_failed:
        state["planner_steps"] = (_non_neg_int(state.get("planner_steps")) or 0) + 1

    raw_step_model = step.get("model")
    cur_step_model = raw_step_model.strip() if is_usable_model_name(raw_step_model) else None
    if cur_step_model is not None:
        state["model"] = cur_step_model

    prev_step_model = state.get("last_step_model")
    same_step_model = (
        prev_step_model is None
        or cur_step_model is None
        or prev_step_model == cur_step_model
    )
    if not same_step_model:
        state["seen_cache_field"] = False

    inp = _non_neg_int(step.get("input_tokens"))
    cached = _non_neg_int(step.get("cache_read_tokens"))
    failed_zero_or_empty = (
        step_failed
        and (inp is None or inp == 0)
        and (cached is None or cached == 0)
        and (out_tok is None or out_tok == 0)
    )
    should_update_tokens = inp is not None and not failed_zero_or_empty
    prev_tokens = state["last_context_tokens"]
    if should_update_tokens:
        if cached is not None:
            state["seen_cache_field"] = True
        else:
            state["cache_field_missing"] = True
            if state.get("seen_cache_field"):
                # Avoid false compaction drops on transient missing cache field,
                # but still update when uncached input + output alone grew or explicit compaction fired.
                if (
                    prev_tokens is not None
                    and (inp + out_val) < prev_tokens
                    and not state.get("pending_explicit_compaction")
                ):
                    should_update_tokens = False
                else:
                    cached = 0
            else:
                cached = 0

    if should_update_tokens and inp is not None and cached is not None:
        ctx_tokens = inp + cached + out_val
        compacted_this_step = False
        if state.get("pending_explicit_compaction"):
            state["pending_explicit_compaction"] = False
            compacted_this_step = True
        elif is_compaction_drop(
            prev_tokens,
            ctx_tokens,
            prev_model=prev_step_model,
            cur_model=cur_step_model,
        ):
            _record_compaction(state, step_idx_val)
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
            if state.get("prev_step_was_read"):
                state["exploration_delta_tokens"] = (
                    (_non_neg_int(state.get("exploration_delta_tokens")) or 0) + delta
                )
        elif (
            prev_tokens is not None
            and prev_tokens >= SOFT_TRIM_MIN_TOKENS
            and same_step_model
            and ctx_tokens <= int(prev_tokens * SOFT_TRIM_RATIO)
            and (prev_tokens - ctx_tokens) > SOFT_TRIM_MIN_DROP
        ):
            state["soft_trims"] = (_non_neg_int(state.get("soft_trims")) or 0) + 1

        state["last_context_tokens"] = ctx_tokens
        if cur_step_model is not None:
            state["last_step_model"] = cur_step_model

    if step_failed:
        return

    raw_calls = step.get("tool_calls")
    step_had_read = False
    step_had_write = False
    if isinstance(raw_calls, list) and raw_calls:
        effective_idx = (
            step_idx_val if step_idx_val is not None else (state["planner_steps"] * 2)
        )
        pending_q: list[list[Any]] = []
        read_map = dict(state.get("read_hashes") or {})
        read_outcomes = list(state.get("recent_read_outcomes") or [])
        for entry in raw_calls:
            if not isinstance(entry, dict):
                continue
            state["tool_calls_total"] = (_non_neg_int(state.get("tool_calls_total")) or 0) + 1
            sig_hash, path_hash, is_read, is_write = _fingerprint_tool_call(
                entry, artifact_dir=artifact_dir, conv_id=conv_id
            )
            pending_q.append([sig_hash, path_hash, is_read, is_write])
            if is_write:
                step_had_write = True
                if sig_hash != state.get("last_call_sig"):
                    state["same_call_retry_streak"] = 0
                    state["last_call_sig"] = ""
                if path_hash:
                    read_map = {k: v for k, v in read_map.items() if v[1] != path_hash}
                if (
                    (state.get("exploration_read_calls") or 0) >= PHASE_READ_CALLS_MIN
                    or (state.get("exploration_delta_tokens") or 0) >= PHASE_DELTA_TOKENS_MIN
                ):
                    state["phase_transition_detected"] = True
                state["exploration_read_calls"] = 0
                state["exploration_delta_tokens"] = 0
            elif is_read:
                step_had_read = True
                state["exploration_read_calls"] = (
                    (_non_neg_int(state.get("exploration_read_calls")) or 0) + 1
                )
                prev_rec = read_map.get(sig_hash)
                if prev_rec is not None:
                    prev_step_no, _ph, prev_comp = prev_rec
                    post_comp = state["compactions"] > prev_comp
                    is_redundant = (effective_idx - prev_step_no) >= REREAD_MIN_STEP_GAP or post_comp
                    read_outcomes.append(1 if is_redundant else 0)
                    if post_comp:
                        state["post_compaction_rereads"] = (
                            (_non_neg_int(state.get("post_compaction_rereads")) or 0) + 1
                        )
                    read_map.pop(sig_hash, None)
                else:
                    read_outcomes.append(0)
                read_map[sig_hash] = [effective_idx, path_hash, state["compactions"]]
                while len(read_map) > MAX_READ_HASHES:
                    read_map.pop(next(iter(read_map)))
        state["pending_tool_calls"] = pending_q[-MAX_PENDING_TOOL_CALLS:]
        state["read_hashes"] = read_map
        state["recent_read_outcomes"] = read_outcomes[-READ_OUTCOME_WINDOW:]
    state["prev_step_was_read"] = step_had_read and not step_had_write


def _tail_transcript(
    transcript_path: Path,
    state: dict[str, Any],
    *,
    artifact_dir: str | None = None,
    conv_id: str | None = None,
) -> tuple[bool, bool]:
    target = _resolve_tail_target(transcript_path)
    raw_entries, caught_up = _read_transcript_entries(target, state)
    saw_user_input = False

    for raw_entry in raw_entries:
        if isinstance(raw_entry, tuple):
            _fold_oversized_entry(state, raw_entry[1], raw_entry[2])
            continue

        stripped = raw_entry.decode("utf-8", errors="replace").strip()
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
        step_status = step.get("status")
        is_in_progress = (
            isinstance(step_status, str)
            and step_status.strip().upper() in IN_PROGRESS_STEP_STATUSES
        )

        step_idx_val: int | None = None
        if "step_index" in step:
            idx = _non_neg_int(step["step_index"])
            if idx is None:
                continue
            step_idx_val = idx
            last_idx = state["last_step_index"]
            if last_idx is not None:
                if idx < last_idx:
                    if upper_type != "USER_INPUT":
                        continue
                    _apply_rewind(state, idx)
                elif idx == last_idx:
                    if not (state.get("last_step_in_progress") and not is_in_progress):
                        continue
                else:
                    state["last_step_index"] = idx
            else:
                state["last_step_index"] = idx
            state["last_step_in_progress"] = is_in_progress

        if is_explicit_compaction_step(step):
            _record_compaction(state, step_idx_val)
            state["pending_explicit_compaction"] = True

        if upper_type == "USER_INPUT":
            saw_user_input = True
            state["pending_tool_calls"] = []
            state["pending_bytes"] = (_non_neg_int(state.get("pending_bytes")) or 0) + len(raw_entry)
        elif upper_type == "GENERIC":
            _fold_generic_step(state, step, len(raw_entry))
        elif upper_type == "PLANNER_RESPONSE":
            _fold_planner_step(
                state,
                step,
                step_idx_val,
                artifact_dir=artifact_dir,
                conv_id=conv_id,
            )
        else:
            state["pending_bytes"] = (_non_neg_int(state.get("pending_bytes")) or 0) + len(raw_entry)

    return caught_up, saw_user_input


def _recompute_auto_signals(
    state: dict[str, Any],
    invocation_num: int | None,
) -> list[str]:
    """Compute deduplicated objective pollution and attention-decay signals."""
    signals: set[str] = set()
    tokens = state.get("last_context_tokens") or 0
    planner_steps = state.get("planner_steps") or 0

    if (planner_steps >= LONG_TRAJ_STEPS and tokens >= LONG_TRAJ_MIN_TOKENS) or (
        invocation_num is not None and invocation_num >= LONG_TRAJ_INVOCATION_NUM
    ):
        signals.add("long_trajectory")

    tool_outcomes = state.get("recent_tool_outcomes") or []
    tool_fails = sum(tool_outcomes)
    if (
        (state.get("consecutive_tool_failures") or 0) >= THRASH_CONSECUTIVE_FAILS
        or (state.get("same_call_retry_streak") or 0) >= THRASH_SAME_CALL_STREAK
        or (
            len(tool_outcomes) >= THRASH_WINDOW_MIN
            and tool_fails >= THRASH_FAIL_MIN
            and (tool_fails / len(tool_outcomes)) >= THRASH_FAIL_RATIO
        )
    ):
        signals.add("tool_thrashing")

    read_outcomes = state.get("recent_read_outcomes") or []
    rereads = sum(read_outcomes)
    if (
        (
            len(read_outcomes) >= REREAD_WINDOW_MIN
            and rereads >= REREAD_COUNT_MIN
            and (rereads / len(read_outcomes)) >= REREAD_RATIO
        )
        or (state.get("post_compaction_rereads") or 0) >= POST_COMPACTION_REREADS_MIN
    ):
        signals.add("redundant_reads")

    if tokens >= NOISE_MIN_TOKENS and sum(state.get("recent_truncated") or []) >= NOISE_TRUNCATED_MIN:
        signals.add("output_noise_pressure")

    if (state.get("rewind_count") or 0) >= REWIND_CHURN_MIN and tokens >= REWIND_MIN_TOKENS:
        signals.add("rewind_churn")

    if (state.get("soft_trims") or 0) >= SOFT_TRIM_LOSS_MIN:
        signals.add("soft_trim_loss")

    ordered = sorted(signals)
    state["auto_signals"] = ordered
    return ordered


def _effective_burst_delta(state: dict[str, Any], last_user_input: Any = None) -> int:
    pending_bytes = _non_neg_int(state.get("pending_bytes")) or 0
    if isinstance(last_user_input, str) and last_user_input:
        pending_bytes += len(last_user_input.encode("utf-8", errors="replace"))
    pending_est = pending_bytes // 4
    return max(state["recent_max_delta"], pending_est)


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
    auto_signals = state.get("auto_signals") or []

    l1_ratio = thresholds["l1_ratio"]
    l2_ratio = thresholds["l2_ratio"]
    burst_l2_ratio = thresholds["burst_l2_ratio"]

    if compactions >= L2_COMPACTION_THRESHOLD:
        return 2, "compaction_loss"
    if ratio is not None and ratio >= l2_ratio:
        return 2, "ratio_l2"
    if is_burst_headroom_hit(tokens, window, burst_delta, burst_l2_ratio):
        return 2, "burst_headroom_l2"
    if ratio is not None and ratio >= l1_ratio and len(auto_signals) >= 1:
        return 2, "l1_degradation_l2"
    if ratio is not None and ratio >= l1_ratio:
        return 1, "ratio_l1"
    if len(auto_signals) >= 2:
        return 1, "objective_degradation_l1"
    return 0, None


def _assess_command(conv_id: str, data_dir: Path | None = None) -> str:
    cmd = (
        f"python3 {shlex.quote(str(_CLI_PATH))} assess "
        f"--from-state --conversation-id {shlex.quote(conv_id)}"
    )
    if data_dir is not None:
        # Omit --data-dir only when matching the un-overridden standard plugin data dir.
        std_dir = (
            Path.home()
            / ".gemini"
            / "antigravity"
            / "plugin_data"
            / _infer_installed_plugin_dir_name()
        ).resolve()
        if data_dir.resolve() != std_dir:
            cmd += f" --data-dir {shlex.quote(str(data_dir))}"
    return cmd


def _format_system_message(
    header: str,
    state: dict[str, Any],
    guidance: str,
    *,
    include_delta_compactions: bool = False,
    essential_cmd: str | None = None,
) -> dict[str, Any]:
    tokens = state["last_context_tokens"]
    window = state["context_window"]
    ratio = state["context_ratio"]
    model = state.get("model")

    tokens_str = str(tokens) if tokens is not None else "unknown"
    window_str = str(window) if window is not None else "unknown"
    ratio_str = f"{ratio * 100:.1f}%" if ratio is not None else "unknown"

    def _build_metrics(*, compact_signals: bool = False, core_only: bool = False) -> str:
        parts = [
            f"context_tokens={tokens_str}",
            f"context_window={window_str}",
            f"ratio={ratio_str}",
        ]
        if not core_only:
            if isinstance(model, str) and model.strip():
                parts.append(f"model={model.strip()}")
            planner_steps = state.get("planner_steps") or 0
            if planner_steps > 0:
                parts.append(f"planner_steps={planner_steps}")
            auto_signals = state.get("auto_signals") or []
            if auto_signals:
                if compact_signals:
                    parts.append(f"auto_signals={len(auto_signals)}")
                else:
                    parts.append(f"auto_signals=[{','.join(auto_signals)}]")
        if include_delta_compactions:
            if not core_only:
                delta_shown = max(
                    _non_neg_int(state.get("recent_max_delta")) or 0,
                    _non_neg_int(state.get("effective_burst_delta")) or 0,
                )
                parts.append(f"recent_max_delta={delta_shown}")
            parts.append(f"compactions={state['compactions']}")
        return ", ".join(parts)

    sys_text = f"{header}: {_build_metrics()}. {guidance}"
    if len(sys_text) > MAX_SYSTEM_MESSAGE_CHARS:
        sys_text = f"{header}: {_build_metrics(compact_signals=True)}. {guidance}"
    if len(sys_text) > MAX_SYSTEM_MESSAGE_CHARS and essential_cmd:
        compact_guidance = (
            f"ACTION: Run `{essential_cmd}` and notify the user in plain natural language "
            "(no internal codes like L1/L2)."
        )
        bare_guidance = f"ACTION: Run `{essential_cmd}`."
        for candidate_guidance in (compact_guidance, bare_guidance):
            for core_only in (False, True):
                candidate = (
                    f"{header}: {_build_metrics(compact_signals=True, core_only=core_only)}. "
                    f"{candidate_guidance}"
                )
                if len(candidate) <= MAX_SYSTEM_MESSAGE_CHARS:
                    sys_text = candidate
                    break
            if len(sys_text) <= MAX_SYSTEM_MESSAGE_CHARS:
                break
        else:
            sys_text = (
                f"{header}: {_build_metrics(compact_signals=True, core_only=True)}. "
                f"{bare_guidance}"
            )
    if len(sys_text) > MAX_SYSTEM_MESSAGE_CHARS:
        sys_text = sys_text[: MAX_SYSTEM_MESSAGE_CHARS - 3] + "..."

    # Emit plain systemMessage without nested `metadata` to avoid silent drop by Antigravity hook parser.
    return {"injectSteps": [{"systemMessage": {"systemMessage": sys_text}}]}


_NO_INTERNAL_CODES_HINT = (
    "(never quote internal codes like L1/L2, signal names, or metric keys)"
)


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
    essential_cmd: str | None = None

    if level >= 2 and reason == "compaction_loss":
        essential_cmd = assess_cmd
        guidance = (
            "Lossy compaction occurred; earlier raw details may be lost. "
            "ACTION: Warn the user in plain natural language in their reply language "
            f"{_NO_INTERNAL_CODES_HINT}, verify on-disk state, mark unverified "
            f"recollections as UNVERIFIED, run `{assess_cmd}`, and offer a handoff now."
        )
    elif level >= 2:
        essential_cmd = assess_cmd
        guidance = (
            "Approaching lossy compaction cliff. "
            "ACTION: Warn the user in plain natural language in their reply language with current usage "
            f"{_NO_INTERNAL_CODES_HINT}, finish only the minimal safe step, run `{assess_cmd}`, "
            "and ask whether to hand off now (or proceed if standing authorization exists)."
        )
    elif level == 1 and reason == "objective_degradation_l1":
        essential_cmd = assess_cmd
        guidance = (
            "Multiple objective context-pollution or drift signals detected. "
            f"ACTION: Run `{assess_cmd}`, then briefly offer a clean context-handoff at the next safe boundary "
            f"in plain natural language in the user's reply language {_NO_INTERNAL_CODES_HINT}."
        )
    else:
        guidance = (
            "Approaching pre-compaction handoff zone. "
            "ACTION: Answer normally, then add one concise sentence in plain natural language "
            "in the user's reply language noting context usage and offering a lossless context-handoff "
            f"at the next safe boundary {_NO_INTERNAL_CODES_HINT}."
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
        essential_cmd=essential_cmd,
    )


def _build_quality_check_notification(
    state: dict[str, Any],
    qc_reason: str,
    qc_detail: str,
    conv_id: str,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    window_source = state.get("window_source") or "unknown"
    assess_cmd = _assess_command(conv_id, data_dir)
    qc_cmd = f"{assess_cmd} --degradation-signals <n>"
    if qc_reason == "quality_check_tokens":
        guidance = (
            "Long context quality self-check (one-shot). "
            "ACTION: Silently check for stale exploration noise, phase transition, or drift "
            "(repeating failures, forgetting constraints, conflating VERIFIED/UNVERIFIED). "
            "If clean, stay silent. Otherwise run "
            f"`{qc_cmd}` and offer a clean context-handoff in plain natural language "
            f"{_NO_INTERNAL_CODES_HINT}."
        )
    else:
        guidance = (
            "Objective context-health check triggered. "
            "ACTION: Inspect for pollution/drift; if clean, continue normally. Otherwise run "
            f"`{qc_cmd}` and offer a clean context-handoff in plain natural language "
            f"{_NO_INTERNAL_CODES_HINT}."
        )
    detail_part = f", {qc_detail}" if qc_detail else ""
    header = (
        "CONTEXT HANDOFF QUALITY CHECK "
        f"(reason={qc_reason}{detail_part}, window_source={window_source})"
    )
    return _format_system_message(header, state, guidance, essential_cmd=qc_cmd)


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


def _decide_notification(
    state: dict[str, Any],
    cfg: dict[str, Any],
    *,
    is_new_turn: bool,
    eff_delta: int,
    conv_id: str,
    data_dir: Path,
) -> dict[str, Any]:
    """Update alert throttle state and return the hook injection payload (or {})."""
    thresholds = resolve_monitoring_thresholds(cfg=cfg)
    level, reason = _compute_level_and_reason(state, thresholds, effective_delta=eff_delta)
    prev_level = state["last_level"]
    max_notified = max(_non_neg_int(state.get("max_notified_level")) or 0, prev_level)
    if is_new_turn:
        state["notified_this_turn"] = False
        state["turns_since_qc"] = (_non_neg_int(state.get("turns_since_qc")) or 0) + 1
    already_notified_turn = state.get("notified_this_turn") is True

    should_notify = False
    should_quality_check = False
    qc_reason = ""
    qc_detail = ""
    emitted_qc = list(state.get("emitted_qc_reasons") or [])
    qc_threshold = resolve_quality_check_tokens(cfg=cfg)
    cur_tokens = state["last_context_tokens"]
    mark_qc_tokens = reason in _TOKEN_PRESSURE_REASONS or (
        qc_threshold is not None and cur_tokens is not None and cur_tokens >= qc_threshold
    )

    if level > max_notified:
        should_notify = True
        state["last_level"] = level
        state["max_notified_level"] = level
        state["turns_since_notice"] = 0
    elif level >= 2:
        state["last_level"] = 2
        state["max_notified_level"] = max(max_notified, 2)
        ratio = state["context_ratio"]
        last_notified_ratio = state["last_notified_ratio"]
        high_pressure_l2 = (
            reason in {"ratio_l2", "burst_headroom_l2", "l1_degradation_l2"}
            or (ratio is not None and ratio >= thresholds["l2_ratio"])
            or is_burst_headroom_hit(
                state["last_context_tokens"],
                state["context_window"],
                eff_delta,
                thresholds["burst_l2_ratio"],
            )
            or (state["compactions"] >= 1 and (state.get("post_compaction_rereads") or 0) >= POST_COMPACTION_REREADS_MIN)
        )
        ratio_jumped = bool(
            high_pressure_l2
            and ratio is not None
            and last_notified_ratio is not None
            and (ratio - last_notified_ratio) >= L2_RATIO_JUMP_STEP - 1e-9
        )
        turn_interval = (
            L2_HIGH_PRESSURE_TURN_INTERVAL if high_pressure_l2 else REMINDER_TURN_INTERVAL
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
        state["max_notified_level"] = max(max_notified, 1)
        if (
            reason == "ratio_l1"
            and not state.get("ratio_l1_notified")
            and not already_notified_turn
        ):
            should_notify = True
            state["turns_since_notice"] = 0
    else:
        state["last_level"] = 0
        state["turns_since_notice"] = 0
        qc_cooldown_ok = (not emitted_qc) or (
            (_non_neg_int(state.get("turns_since_qc")) or 0) >= QC_MIN_TURN_COOLDOWN
        )
        if not already_notified_turn and qc_cooldown_ok:
            new_sig = next(
                (s for s in state["auto_signals"] if f"signal:{s}" not in emitted_qc),
                None,
            )
            if new_sig is not None:
                should_quality_check = True
                qc_reason = f"objective_signal:{new_sig}"
                qc_detail = f"signals={len(state['auto_signals'])}"
                emitted_qc.append(f"signal:{new_sig}")
                reason = qc_reason
            elif state.get("phase_transition_detected") and "phase_transition" not in emitted_qc:
                should_quality_check = True
                qc_reason = "stale_exploration_phase"
                qc_detail = "phase=read_to_write"
                emitted_qc.append("phase_transition")
                reason = qc_reason
            elif "quality_check_tokens" not in emitted_qc:
                if qc_threshold is not None and cur_tokens is not None and cur_tokens >= qc_threshold:
                    should_quality_check = True
                    qc_reason = "quality_check_tokens"
                    qc_detail = f"threshold={qc_threshold}"
                    emitted_qc.append("quality_check_tokens")
                    reason = qc_reason
            if not should_quality_check and "quality_check_steps" not in emitted_qc:
                qc_steps = resolve_quality_check_steps(cfg=cfg)
                if (
                    qc_steps is not None
                    and (state.get("planner_steps") or 0) >= qc_steps
                    and (cur_tokens or 0) >= QC_STEPS_MIN_TOKENS
                ):
                    should_quality_check = True
                    qc_reason = "quality_check_steps"
                    qc_detail = f"threshold_steps={qc_steps}"
                    emitted_qc.append("quality_check_steps")
                    reason = qc_reason

    if should_notify:
        state["notified_this_turn"] = True
        state["turns_since_qc"] = 0
        ratio_now = state["context_ratio"]
        if reason == "ratio_l1" or (ratio_now is not None and ratio_now >= thresholds["l1_ratio"]):
            state["ratio_l1_notified"] = True
        if mark_qc_tokens and "quality_check_tokens" not in emitted_qc:
            emitted_qc.append("quality_check_tokens")
        for sig in state.get("auto_signals") or []:
            tag = f"signal:{sig}"
            if tag not in emitted_qc:
                emitted_qc.append(tag)
        state["emitted_qc_reasons"] = emitted_qc[:32]
        if emitted_qc:
            state["quality_check_emitted"] = True
    elif should_quality_check:
        state["notified_this_turn"] = True
        state["turns_since_qc"] = 0
        state["emitted_qc_reasons"] = emitted_qc[:32]
        state["quality_check_emitted"] = True

    state["last_trigger_reason"] = reason
    if should_notify and level >= 2:
        state["last_notified_compactions"] = state["compactions"]
        state["last_notified_ratio"] = state["context_ratio"]

    if should_notify:
        return _build_notification(level, reason, state, conv_id, data_dir)
    if should_quality_check and qc_reason:
        return _build_quality_check_notification(state, qc_reason, qc_detail, conv_id, data_dir)
    return {}


def _handle_session_start(payload: dict[str, Any], conv_id: str) -> dict[str, Any]:
    data_dir = resolve_plugin_data_dir()
    cfg = load_plugin_config(data_dir)
    state_path = session_state_path(data_dir, conv_id)
    now_dt = datetime.now(timezone.utc)
    now_iso = format_utc_z(now_dt)
    model_name = payload.get("modelName")

    def _init_state(current: dict[str, Any]) -> dict[str, Any]:
        state, _ = _normalize_state(current, now_iso)
        if state["model"] is None and is_usable_model_name(model_name):
            state["model"] = model_name.strip()
        _refresh_window_and_ratio(state, cfg)
        return state

    locked_update_json(state_path, _init_state, timeout_sec=HOOK_LOCK_TIMEOUT_SEC)
    _prune_stale_sessions(state_path.parent, state_path, now_dt)
    _prune_stale_handoffs(data_dir, now_dt, resolve_handoff_retention_days(cfg=cfg))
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
            invocation_num == 0 or (bool(input_hash) and input_hash != prev_hash)
        )

        caught_up = True
        saw_user_input = False
        artifact_raw = payload.get("artifactDirectoryPath")
        artifact_dir = artifact_raw.strip() if isinstance(artifact_raw, str) and artifact_raw.strip() else None
        if isinstance(transcript_raw, str) and transcript_raw.strip():
            caught_up, saw_user_input = _tail_transcript(
                Path(transcript_raw).expanduser(),
                state,
                artifact_dir=artifact_dir,
                conv_id=conv_id,
            )

        if is_usable_model_name(model_name):
            state["model"] = model_name.strip()

        _refresh_window_and_ratio(state, cfg)
        _recompute_auto_signals(state, invocation_num)

        if not caught_up:
            state["updated_at"] = now_iso
            response_holder[0] = {}
            return state

        burst_user_input = (
            last_user_input
            if (is_new_turn or not has_existing_state) and not saw_user_input
            else None
        )
        eff_delta = _effective_burst_delta(state, burst_user_input)
        state["effective_burst_delta"] = eff_delta

        response_holder[0] = _decide_notification(
            state,
            cfg,
            is_new_turn=is_new_turn,
            eff_delta=eff_delta,
            conv_id=conv_id,
            data_dir=data_dir,
        )
        if input_hash:
            state["last_user_input_hash"] = input_hash
        state["updated_at"] = now_iso
        return state

    locked_update_json(state_path, _update_state, timeout_sec=HOOK_LOCK_TIMEOUT_SEC)
    return response_holder[0]


def process_hook_payload(raw_stdin: str) -> dict[str, Any]:
    """Process one Antigravity hook stdin payload in strict Fail-Open mode."""
    try:
        payload = json.loads(raw_stdin)
    except (json.JSONDecodeError, ValueError, TypeError):
        return {}

    if not isinstance(payload, dict) or _is_subagent_session(payload):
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
    except (OSError, ValueError, TypeError, RuntimeError):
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
