#!/usr/bin/env python3
"""Antigravity transcript evidence extraction and fail-closed usage ledger."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from handoff_core import (  # noqa: E402
    ACCOUNTING_BASIS,
    GOAL_STATUSES,
    extract_json_objects,
    parse_iso_utc,
    utc_now_iso,
)

USAGE_FIELDS: tuple[str, ...] = (
    "input_tokens",
    "cached_input_tokens",
    "uncached_input_tokens",
    "output_tokens",
    "total_tokens",
)

SAFE_RECEIPT_KEYS: tuple[str, ...] = (
    "command",
    "decision",
    "lifecycle_state",
    "handoff_id",
    "valid",
    "archived_confirmed",
    "goal_status",
    "status",
    "proceed",
)

COMPACTION_MIN_PREV_TOKENS = 50_000
COMPACTION_DROP_RATIO = 0.65
SAVINGS_STATUS = "unproven: no equivalent accepted-work control"
_FAILED_STEP_STATUSES = frozenset({"CANCELLED", "CANCELED", "FAILED", "ERROR"})


def is_explicit_compaction_step(step: dict[str, Any]) -> bool:
    """Return True if a transcript step represents a completed explicit compaction/checkpoint."""
    step_type = step.get("type")
    if not isinstance(step_type, str):
        return False
    upper_type = step_type.strip().upper()
    if not (
        upper_type == "CHECKPOINT"
        or "COMPACT" in upper_type
        or "SUMMARIZ" in upper_type
    ):
        return False
    status = step.get("status")
    if isinstance(status, str) and status.strip().upper() in _FAILED_STEP_STATUSES:
        return False
    return True

_TRACKED_CMD_RE = re.compile(
    r"(?:handoff_cli\.py|handoff_evidence\.py|ConversationService)\b"
)
_VERIFIED_HANDSHAKE_STATES = frozenset(
    {
        "HANDSHAKE_VERIFIED",
        "SOURCE_ARCHIVE_READY",
        "SOURCE_ARCHIVED_CONFIRMED",
    }
)


def _validate_optional_counter(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f"Invalid non-negative integer counter {name}: {value!r}")
    return value


def _validate_non_negative_int(value: Any, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"Invalid non-negative integer {name}: {value!r}")
    return value


def _validate_usage_dict(usage: Any) -> dict[str, int | None]:
    if not isinstance(usage, dict):
        raise ValueError("usage must be a JSON object")
    validated = {
        field: _validate_optional_counter(usage.get(field), field)
        for field in USAGE_FIELDS
    }
    inp = validated["input_tokens"]
    cached = validated["cached_input_tokens"]
    uncached = validated["uncached_input_tokens"]
    out = validated["output_tokens"]
    total = validated["total_tokens"]

    if cached is not None and inp is not None and cached > inp:
        raise ValueError(
            f"cached_input_tokens ({cached}) exceeds input_tokens ({inp})"
        )
    if uncached is not None and inp is not None and uncached > inp:
        raise ValueError(
            f"uncached_input_tokens ({uncached}) exceeds input_tokens ({inp})"
        )
    if (
        uncached is not None
        and cached is not None
        and inp is not None
        and uncached + cached != inp
    ):
        raise ValueError(
            f"uncached_input_tokens ({uncached}) + cached_input_tokens ({cached}) != input_tokens ({inp})"
        )
    if inp is not None and out is not None and total is not None and inp + out != total:
        raise ValueError(
            f"input_tokens ({inp}) + output_tokens ({out}) != total_tokens ({total})"
        )
    return validated


def _format_utc_z(dt: Any) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def resolve_transcript_path(
    path: str | Path,
    conversation_id: str | None = None,
) -> tuple[Path, str]:
    """Resolve a transcript path and strictly verify or infer its conversation_id."""
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_file():
        raise ValueError(f"Transcript file does not exist: {resolved}")

    inferred_id: str | None = None
    parts = resolved.parts
    if (
        len(parts) >= 5
        and parts[-2] == "logs"
        and parts[-3] == ".system_generated"
        and parts[-5] == "brain"
        and parts[-4]
    ):
        inferred_id = parts[-4]

    explicit_id: str | None = None
    if conversation_id is not None:
        explicit_id = conversation_id.strip()
        if not explicit_id:
            raise ValueError("conversation_id must not be empty")

    if inferred_id is not None:
        if explicit_id is not None and explicit_id != inferred_id:
            raise ValueError(
                f"Explicit conversation_id {explicit_id!r} disagrees with inferred {inferred_id!r}"
            )
        return resolved, inferred_id

    if explicit_id is None:
        raise ValueError(
            "conversation_id is required when transcript is outside brain/<id>/.system_generated/logs/"
        )
    return resolved, explicit_id


class AntigravityTranscriptLedger:
    """Fail-closed token, context occupancy, and compaction ledger for Antigravity transcripts."""

    def __init__(self) -> None:
        self.last_step_index: int | None = None
        self.steps_observed: int = 0
        self.planner_steps: int = 0
        self.uncached_sum: int = 0
        self.cached_sum: int = 0
        self.output_sum: int = 0
        self.missing_input: bool = False
        self.missing_cache: bool = False
        self.missing_output: bool = False
        self.latest_context_tokens: int | None = None
        self.peak_context_tokens: int | None = None
        self.compactions: int = 0
        self.pending_explicit_compaction: bool = False
        self.tool_calls: int = 0
        self.model: str | None = None

    def observe_step(self, step: dict[str, Any]) -> None:
        """Validate and fold one Antigravity transcript step into the ledger."""
        if not isinstance(step, dict):
            raise ValueError("Transcript step must be a JSON object")

        if "step_index" in step:
            step_index = _validate_non_negative_int(step["step_index"], "step_index")
            if self.last_step_index is not None and step_index <= self.last_step_index:
                raise ValueError(
                    f"non-monotonic step index: {step_index} <= {self.last_step_index}"
                )
            self.last_step_index = step_index

        step_type = step.get("type")
        if step_type is not None and not isinstance(step_type, str):
            raise ValueError(f"Invalid step type: {step_type!r}")
        upper_type = step_type.strip().upper() if isinstance(step_type, str) else ""

        self.steps_observed += 1

        if is_explicit_compaction_step(step):
            self.compactions += 1
            self.pending_explicit_compaction = True

        if upper_type != "PLANNER_RESPONSE":
            return

        self.planner_steps += 1

        model = step.get("model")
        if isinstance(model, str) and model.strip():
            self.model = model.strip()

        raw_tool_calls = step.get("tool_calls")
        if raw_tool_calls is not None:
            if not isinstance(raw_tool_calls, list):
                raise ValueError("PLANNER_RESPONSE tool_calls must be a list")
            for item in raw_tool_calls:
                if not isinstance(item, dict):
                    raise ValueError("Each tool_call entry must be a JSON object")
            self.tool_calls += len(raw_tool_calls)

        uncached = _validate_optional_counter(step.get("input_tokens"), "input_tokens")
        cached = _validate_optional_counter(step.get("cache_read_tokens"), "cache_read_tokens")
        output = _validate_optional_counter(step.get("output_tokens"), "output_tokens")

        if uncached is None:
            self.missing_input = True
        else:
            self.uncached_sum += uncached

        if cached is None:
            self.missing_cache = True
        else:
            self.cached_sum += cached

        if output is None:
            self.missing_output = True
        else:
            self.output_sum += output

        if uncached is not None and cached is not None:
            context_tokens = uncached + cached
            if self.pending_explicit_compaction:
                # Explicit CHECKPOINT/COMPACT step already recorded this compaction.
                self.pending_explicit_compaction = False
            elif (
                self.latest_context_tokens is not None
                and self.latest_context_tokens >= COMPACTION_MIN_PREV_TOKENS
                and context_tokens <= int(self.latest_context_tokens * COMPACTION_DROP_RATIO)
            ):
                self.compactions += 1
            self.latest_context_tokens = context_tokens
            if self.peak_context_tokens is None or context_tokens > self.peak_context_tokens:
                self.peak_context_tokens = context_tokens
        else:
            self.latest_context_tokens = None

    def finalize(self) -> dict[str, Any]:
        """Return validated cumulative usage, occupancy, and compaction totals."""
        uncached: int | None = None if self.missing_input else self.uncached_sum
        cached: int | None = None if self.missing_cache else self.cached_sum
        inp: int | None = (
            None if (uncached is None or cached is None) else uncached + cached
        )
        output: int | None = None if self.missing_output else self.output_sum
        total: int | None = (
            None if (inp is None or output is None) else inp + output
        )

        usage = _validate_usage_dict(
            {
                "input_tokens": inp,
                "cached_input_tokens": cached,
                "uncached_input_tokens": uncached,
                "output_tokens": output,
                "total_tokens": total,
            }
        )
        return {
            "accounting_basis": ACCOUNTING_BASIS,
            "usage": usage,
            "latest_context_tokens": self.latest_context_tokens,
            "peak_context_tokens": self.peak_context_tokens,
            "compactions": self.compactions,
            "tool_calls": self.tool_calls,
            "model": self.model,
            "planner_steps": self.planner_steps,
            "steps_observed": self.steps_observed,
            "last_step_index": self.last_step_index,
            "savings_percent": None,
            "savings_status": SAVINGS_STATUS,
        }


def _load_full_contents(transcript_path: Path) -> dict[int, str]:
    full_path = transcript_path.parent / "transcript_full.jsonl"
    if not full_path.is_file():
        return {}
    mapping: dict[int, str] = {}
    with open(full_path, "r", encoding="utf-8") as handle:
        for lineno, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Malformed JSONL in {full_path.name} at line {lineno}: {exc}"
                ) from exc
            if not isinstance(obj, dict):
                raise ValueError(
                    f"Transcript line {lineno} in {full_path.name} must be a JSON object"
                )
            idx = obj.get("step_index")
            content = obj.get("content")
            if type(idx) is int and idx >= 0 and isinstance(content, str):
                mapping[idx] = content
    return mapping


def _extract_receipt_objects(content: Any) -> list[dict[str, Any]]:
    if not isinstance(content, str) or not content.strip():
        return []
    objs = list(extract_json_objects(content))
    if not objs and "Command output:" in content:
        after_header = content.split("Command output:", 1)[1]
        objs = list(extract_json_objects(after_header))
    return objs


def _sanitize_receipt(obj: dict[str, Any]) -> dict[str, Any]:
    receipt: dict[str, Any] = {}
    for key in SAFE_RECEIPT_KEYS:
        if key not in obj:
            continue
        val = obj[key]
        if val is None or isinstance(val, (str, bool, int, float)):
            receipt[key] = val
    return receipt


def snapshot(
    path: str | Path,
    conversation_id: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    """Build a fail-closed telemetry and sanitized tool-receipt snapshot of a transcript."""
    resolved, conv_id = resolve_transcript_path(path, conversation_id)

    cutoff_dt = parse_iso_utc(until) if until is not None else None
    cutoff_str = _format_utc_z(cutoff_dt) if cutoff_dt is not None else None

    ledger = AntigravityTranscriptLedger()
    pending_tool_calls: list[dict[str, Any]] = []
    full_contents: dict[int, str] | None = None
    handoff_events: list[dict[str, Any]] = []
    goal_evidence: dict[str, Any] | None = None

    past_cutoff = False
    tail_last_step_index: int | None = None

    with open(resolved, "r", encoding="utf-8") as handle:
        for lineno, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                step = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Malformed or truncated JSONL at line {lineno}: {exc}"
                ) from exc
            if not isinstance(step, dict):
                raise ValueError(
                    f"Transcript line {lineno} must be a JSON object"
                )

            if "step_index" in step:
                idx = _validate_non_negative_int(step["step_index"], "step_index")
                if tail_last_step_index is not None and idx <= tail_last_step_index:
                    raise ValueError(
                        f"non-monotonic step index: {idx} <= {tail_last_step_index}"
                    )
                tail_last_step_index = idx

            ts_raw = (
                step.get("timestamp")
                if step.get("timestamp") is not None
                else step.get("created_at")
            )
            if ts_raw is not None:
                if not isinstance(ts_raw, str):
                    raise ValueError(f"Invalid timestamp at line {lineno}: {ts_raw!r}")
                step_dt = parse_iso_utc(ts_raw)
                if cutoff_dt is not None and step_dt > cutoff_dt:
                    past_cutoff = True
                    continue
            elif past_cutoff:
                continue

            ledger.observe_step(step)

            step_type = step.get("type")
            upper_type = step_type.strip().upper() if isinstance(step_type, str) else ""

            if upper_type == "PLANNER_RESPONSE":
                raw_calls = step.get("tool_calls")
                pending_tool_calls = (
                    list(raw_calls) if isinstance(raw_calls, list) else []
                )
            elif upper_type == "GENERIC" and pending_tool_calls:
                call = pending_tool_calls.pop(0)
                if call.get("name") != "run_command":
                    continue
                args = call.get("args")
                cmd_line = args.get("CommandLine") if isinstance(args, dict) else None
                if not isinstance(cmd_line, str) or not _TRACKED_CMD_RE.search(cmd_line):
                    continue

                content = step.get("content")
                truncated_fields = step.get("truncated_fields")
                if isinstance(truncated_fields, list) and "content" in truncated_fields:
                    if full_contents is None:
                        full_contents = _load_full_contents(resolved)
                    step_idx = step.get("step_index")
                    if type(step_idx) is int and step_idx in full_contents:
                        content = full_contents[step_idx]

                seen_in_step: list[dict[str, Any]] = []
                for obj in _extract_receipt_objects(content):
                    sanitized = _sanitize_receipt(obj)
                    if sanitized and sanitized not in seen_in_step:
                        seen_in_step.append(sanitized)
                        handoff_events.append(sanitized)
                    raw_goal = obj.get("goal_status")
                    if isinstance(raw_goal, str) and raw_goal in GOAL_STATUSES:
                        goal_evidence = {
                            "goal_status": raw_goal,
                            "source_step": step.get("step_index"),
                        }

    result = ledger.finalize()
    result.update(
        {
            "conversation_id": conv_id,
            "transcript_path": str(resolved),
            "cutoff": cutoff_str,
            "generated_at": utc_now_iso(),
            "handoff_events": handoff_events,
            "goal_evidence": goal_evidence,
        }
    )
    return result


def interval(start: dict[str, Any], end: dict[str, Any]) -> dict[str, Any]:
    """Compute fail-closed non-negative usage deltas between two cutoff snapshots."""
    if not isinstance(start, dict) or not isinstance(end, dict):
        raise ValueError("Both start and end snapshots must be JSON objects")

    start_basis = start.get("accounting_basis")
    end_basis = end.get("accounting_basis")
    if not isinstance(start_basis, str) or not start_basis.strip():
        raise ValueError("start snapshot missing accounting_basis")
    if start_basis != end_basis:
        raise ValueError(
            f"Mismatched accounting_basis: {start_basis!r} != {end_basis!r}"
        )

    start_conv = start.get("conversation_id")
    end_conv = end.get("conversation_id")
    if not isinstance(start_conv, str) or not start_conv.strip():
        raise ValueError("start snapshot missing conversation_id")
    if start_conv != end_conv:
        raise ValueError(
            f"Mismatched conversation_id: {start_conv!r} != {end_conv!r}"
        )

    start_cutoff = start.get("cutoff")
    end_cutoff = end.get("cutoff")
    if start_cutoff is None or end_cutoff is None:
        raise ValueError("Both start and end snapshots must include non-null cutoff")
    if not isinstance(start_cutoff, str) or not isinstance(end_cutoff, str):
        raise ValueError("Snapshot cutoff values must be ISO-8601 strings")

    start_dt = parse_iso_utc(start_cutoff)
    end_dt = parse_iso_utc(end_cutoff)
    if end_dt < start_dt:
        raise ValueError(
            f"Reversed interval: end cutoff {end_cutoff} precedes start cutoff {start_cutoff}"
        )

    start_usage = _validate_usage_dict(start.get("usage"))
    end_usage = _validate_usage_dict(end.get("usage"))

    delta_usage: dict[str, int | None] = {}
    for field in USAGE_FIELDS:
        s_val = start_usage[field]
        e_val = end_usage[field]
        if s_val is None or e_val is None:
            delta_usage[field] = None
        else:
            diff = e_val - s_val
            if diff < 0:
                raise ValueError(
                    f"Negative usage delta for {field}: end ({e_val}) < start ({s_val})"
                )
            delta_usage[field] = diff

    delta_usage = _validate_usage_dict(delta_usage)

    compactions_start = _validate_non_negative_int(start.get("compactions", 0), "start.compactions")
    compactions_end = _validate_non_negative_int(end.get("compactions", 0), "end.compactions")
    if compactions_end < compactions_start:
        raise ValueError("Negative compactions delta")

    tools_start = _validate_non_negative_int(start.get("tool_calls", 0), "start.tool_calls")
    tools_end = _validate_non_negative_int(end.get("tool_calls", 0), "end.tool_calls")
    if tools_end < tools_start:
        raise ValueError("Negative tool_calls delta")

    return {
        "conversation_id": start_conv,
        "accounting_basis": start_basis,
        "start_cutoff": _format_utc_z(start_dt),
        "end_cutoff": _format_utc_z(end_dt),
        "generated_at": utc_now_iso(),
        "usage": delta_usage,
        "compactions": compactions_end - compactions_start,
        "tool_calls": tools_end - tools_start,
        "savings_percent": None,
        "savings_status": SAVINGS_STATUS,
    }


def aggregate_usage(paths: list[str | Path]) -> tuple[dict[str, Any], int]:
    """Aggregate usage across distinct transcripts, failing closed on errors or mixed bases."""
    errors: list[dict[str, str]] = []
    sessions: list[dict[str, Any]] = []
    seen_paths: set[Path] = set()
    seen_conv_ids: set[str] = set()
    expected_basis: str | None = None

    if not paths:
        errors.append({"path": "", "error": "At least one transcript path is required"})

    for raw_path in paths:
        resolved_candidate = Path(raw_path).expanduser().resolve()
        if resolved_candidate in seen_paths:
            errors.append(
                {
                    "path": str(resolved_candidate),
                    "error": f"Duplicate transcript path: {resolved_candidate}",
                }
            )
            continue
        seen_paths.add(resolved_candidate)

        try:
            snap = snapshot(resolved_candidate)
            basis = snap.get("accounting_basis")
            if not isinstance(basis, str) or not basis.strip():
                raise ValueError("Snapshot missing accounting_basis")
            if expected_basis is None:
                expected_basis = basis
            elif basis != expected_basis:
                raise ValueError(
                    f"Mixed accounting_basis: {basis!r} != {expected_basis!r}"
                )

            conv_id = snap.get("conversation_id")
            if not isinstance(conv_id, str) or not conv_id.strip():
                raise ValueError("Snapshot missing conversation_id")
            if conv_id in seen_conv_ids:
                raise ValueError(f"Duplicate conversation_id: {conv_id}")
            seen_conv_ids.add(conv_id)

            usage = _validate_usage_dict(snap.get("usage"))
            compactions = _validate_non_negative_int(
                snap.get("compactions", 0), "compactions"
            )
            tool_calls = _validate_non_negative_int(
                snap.get("tool_calls", 0), "tool_calls"
            )
            sessions.append(
                {
                    "conversation_id": conv_id,
                    "transcript_path": snap.get("transcript_path", str(resolved_candidate)),
                    "accounting_basis": basis,
                    "usage": usage,
                    "latest_context_tokens": snap.get("latest_context_tokens"),
                    "peak_context_tokens": snap.get("peak_context_tokens"),
                    "compactions": compactions,
                    "tool_calls": tool_calls,
                    "model": snap.get("model"),
                }
            )
        except (OSError, ValueError) as exc:
            errors.append({"path": str(resolved_candidate), "error": str(exc)})

    if errors:
        payload = {
            "valid": False,
            "accounting_basis": expected_basis if len({s["accounting_basis"] for s in sessions}) <= 1 else None,
            "session_count": len(sessions),
            "usage": {field: None for field in USAGE_FIELDS},
            "compactions": None,
            "tool_calls": None,
            "sessions": sessions,
            "errors": errors,
            "generated_at": utc_now_iso(),
            "savings_percent": None,
            "savings_status": SAVINGS_STATUS,
        }
        return payload, 1

    totals: dict[str, int | None] = {}
    for field in USAGE_FIELDS:
        values = [s["usage"][field] for s in sessions]
        totals[field] = None if any(v is None for v in values) else sum(values)  # type: ignore[arg-type]

    validated_totals = _validate_usage_dict(totals)
    payload = {
        "valid": True,
        "accounting_basis": expected_basis,
        "session_count": len(sessions),
        "usage": validated_totals,
        "compactions": sum(s["compactions"] for s in sessions),
        "tool_calls": sum(s["tool_calls"] for s in sessions),
        "sessions": sessions,
        "errors": [],
        "generated_at": utc_now_iso(),
        "savings_percent": None,
        "savings_status": SAVINGS_STATUS,
    }
    return payload, 0


def _has_verified_handshake(events: list[dict[str, Any]]) -> bool:
    for ev in events:
        if ev.get("lifecycle_state") in _VERIFIED_HANDSHAKE_STATES:
            return True
        if ev.get("decision") == "HANDSHAKE_VERIFIED":
            return True
        if ev.get("command") == "report-handshake" and ev.get("status") == "verified":
            return True
    return False


def _write_verified_json(output_path: Path, data: dict[str, Any]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    output_path.write_text(rendered, encoding="utf-8")
    readback = json.loads(output_path.read_text(encoding="utf-8"))
    if readback != data:
        raise ValueError(f"UTF-8 output readback mismatch for {output_path}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="handoff_evidence.py",
        description="Fail-closed Antigravity transcript ledger and evidence snapshot/interval CLI.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    snap_p = sub.add_parser("snapshot", help="Take a fail-closed evidence snapshot.")
    snap_p.add_argument("transcript", help="Path to transcript.jsonl")
    snap_p.add_argument("--conversation-id", default=None, help="Explicit conversation ID")
    snap_p.add_argument("--until", default=None, help="ISO-8601 cutoff timestamp")
    snap_p.add_argument("--output", default=None, help="Output JSON file path")
    snap_p.add_argument(
        "--require-goal-status",
        choices=GOAL_STATUSES,
        default=None,
        help="Fail unless verified goal_evidence matches this status",
    )
    snap_p.add_argument(
        "--require-goal-none",
        action="store_true",
        help="Alias for --require-goal-status none",
    )
    snap_p.add_argument(
        "--require-handshake-verified",
        action="store_true",
        help="Fail unless a verified handshake receipt is present",
    )

    int_p = sub.add_parser("interval", help="Compute usage delta between two cutoff snapshots.")
    int_p.add_argument("start", help="Path to start snapshot JSON")
    int_p.add_argument("end", help="Path to end snapshot JSON")
    int_p.add_argument("--output", default=None, help="Output JSON file path")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.subcommand == "snapshot":
            required_goal = args.require_goal_status
            if args.require_goal_none:
                if required_goal is not None and required_goal != "none":
                    raise ValueError(
                        f"Conflicting flags: --require-goal-none and --require-goal-status {required_goal}"
                    )
                required_goal = "none"

            data = snapshot(
                args.transcript,
                conversation_id=args.conversation_id,
                until=args.until,
            )

            if required_goal is not None:
                ge = data.get("goal_evidence")
                observed = ge.get("goal_status") if isinstance(ge, dict) else None
                if observed != required_goal:
                    raise ValueError(
                        f"Required goal_status={required_goal!r}, observed={observed!r}"
                    )

            if args.require_handshake_verified and not _has_verified_handshake(
                data.get("handoff_events", [])
            ):
                raise ValueError("Required verified handshake receipt not found")

        elif args.subcommand == "interval":
            start_obj = json.loads(Path(args.start).read_text(encoding="utf-8"))
            end_obj = json.loads(Path(args.end).read_text(encoding="utf-8"))
            data = interval(start_obj, end_obj)
        else:
            raise ValueError(f"Unsupported subcommand: {args.subcommand}")

        if args.output:
            _write_verified_json(Path(args.output), data)

        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
