"""Fail-closed Antigravity transcript token, occupancy, and compaction ledger."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from handoff_core import (  # noqa: E402
    ACCOUNTING_BASIS,
    FAILED_STEP_STATUSES,
    IN_PROGRESS_STEP_STATUSES,
    format_utc_z,
    is_compaction_drop,
    is_explicit_compaction_step,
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

SAVINGS_STATUS = "unproven: no equivalent accepted-work control"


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
        if not isinstance(conversation_id, str):
            raise ValueError(f"conversation_id must be a string: {conversation_id!r}")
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
        self.last_step_in_progress: bool = False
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
        self.rewind_count: int = 0
        self.pending_explicit_compaction: bool = False
        self.tool_calls: int = 0
        self.model: str | None = None
        self.last_token_model: str | None = None

    def observe_step(self, step: dict[str, Any]) -> None:
        """Validate and fold one Antigravity transcript step into the ledger."""
        if not isinstance(step, dict):
            raise ValueError("Transcript step must be a JSON object")

        step_type = step.get("type")
        if step_type is not None and not isinstance(step_type, str):
            raise ValueError(f"Invalid step type: {step_type!r}")
        upper_type = step_type.strip().upper() if isinstance(step_type, str) else ""
        explicit_compaction = is_explicit_compaction_step(step)

        step_status = step.get("status")
        upper_status = step_status.strip().upper() if isinstance(step_status, str) else ""
        is_in_progress = upper_status in IN_PROGRESS_STEP_STATUSES

        if "step_index" in step:
            step_index = _validate_non_negative_int(step["step_index"], "step_index")
            if self.last_step_index is not None:
                if step_index < self.last_step_index:
                    if upper_type != "USER_INPUT":
                        raise ValueError(
                            f"non-monotonic step index: {step_index} < {self.last_step_index}"
                        )
                    # Antigravity Revert/Rewind appends a new USER_INPUT at an earlier step_index.
                    # Reset latest_context_tokens so the rewound branch's smaller occupancy is not
                    # misclassified as a lossy compaction drop.
                    self.pending_explicit_compaction = False
                    self.latest_context_tokens = None
                    self.last_token_model = None
                    self.rewind_count += 1
                elif step_index == self.last_step_index:
                    if self.last_step_in_progress and not is_in_progress:
                        # Allow an in-progress step (RUNNING/PENDING) to settle into a terminal state.
                        pass
                    elif upper_type == "PLANNER_RESPONSE" or explicit_compaction:
                        raise ValueError(
                            f"duplicate token/compaction step index: {step_index}"
                        )
                    else:
                        return
            self.last_step_index = step_index
            self.last_step_in_progress = is_in_progress

        self.steps_observed += 1

        if explicit_compaction:
            self.compactions += 1
            self.pending_explicit_compaction = True

        if upper_type != "PLANNER_RESPONSE":
            return

        if is_in_progress:
            return

        uncached = _validate_optional_counter(step.get("input_tokens"), "input_tokens")
        cached = _validate_optional_counter(
            step.get("cache_read_tokens"), "cache_read_tokens"
        )
        output = _validate_optional_counter(step.get("output_tokens"), "output_tokens")

        is_failed_zero_or_empty = (
            upper_status in FAILED_STEP_STATUSES
            and (uncached is None or uncached == 0)
            and (cached is None or cached == 0)
            and (output is None or output == 0)
        )
        if is_failed_zero_or_empty:
            return

        self.planner_steps += 1

        model = step.get("model")
        cur_model = model.strip() if isinstance(model, str) and model.strip() else None
        if cur_model is not None:
            self.model = cur_model

        raw_tool_calls = step.get("tool_calls")
        if raw_tool_calls is not None:
            if not isinstance(raw_tool_calls, list):
                raise ValueError("PLANNER_RESPONSE tool_calls must be a list")
            for item in raw_tool_calls:
                if not isinstance(item, dict):
                    raise ValueError("Each tool_call entry must be a JSON object")
            self.tool_calls += len(raw_tool_calls)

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
            context_tokens = uncached + cached + (output or 0)
            if self.pending_explicit_compaction:
                # Explicit CHECKPOINT/COMPACT step already recorded this compaction.
                self.pending_explicit_compaction = False
            elif is_compaction_drop(
                self.latest_context_tokens,
                context_tokens,
                prev_model=self.last_token_model,
                cur_model=cur_model,
            ):
                self.compactions += 1
            self.latest_context_tokens = context_tokens
            if cur_model is not None:
                self.last_token_model = cur_model
            if (
                self.peak_context_tokens is None
                or context_tokens > self.peak_context_tokens
            ):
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
            "rewind_count": self.rewind_count,
            "tool_calls": self.tool_calls,
            "model": self.model,
            "planner_steps": self.planner_steps,
            "steps_observed": self.steps_observed,
            "last_step_index": self.last_step_index,
            "savings_percent": None,
            "savings_status": SAVINGS_STATUS,
        }


def snapshot(
    path: str | Path,
    conversation_id: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    """Build a fail-closed telemetry snapshot of an Antigravity transcript."""
    resolved, conv_id = resolve_transcript_path(path, conversation_id)

    cutoff_dt = parse_iso_utc(until) if until is not None else None
    cutoff_str = format_utc_z(cutoff_dt) if cutoff_dt is not None else None

    ledger = AntigravityTranscriptLedger()
    past_cutoff = False
    tail_last_step_index: int | None = None
    tail_last_in_progress = False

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

            step_type = step.get("type")
            if step_type is not None and not isinstance(step_type, str):
                raise ValueError(f"Invalid step type: {step_type!r}")
            upper_type = step_type.strip().upper() if isinstance(step_type, str) else ""

            ts_raw = (
                step.get("timestamp")
                if step.get("timestamp") is not None
                else step.get("created_at")
            )
            step_dt = None
            if ts_raw is not None:
                if not isinstance(ts_raw, str):
                    raise ValueError(f"Invalid timestamp at line {lineno}: {ts_raw!r}")
                step_dt = parse_iso_utc(ts_raw)

            step_status_raw = step.get("status")
            tail_in_progress = (
                isinstance(step_status_raw, str)
                and step_status_raw.strip().upper() in IN_PROGRESS_STEP_STATUSES
            )
            if "step_index" in step:
                idx = _validate_non_negative_int(step["step_index"], "step_index")
                if tail_last_step_index is not None:
                    if idx < tail_last_step_index:
                        if upper_type != "USER_INPUT":
                            raise ValueError(
                                f"non-monotonic step index: {idx} < {tail_last_step_index}"
                            )
                    elif idx == tail_last_step_index:
                        if tail_last_in_progress and not tail_in_progress:
                            pass
                        elif upper_type == "PLANNER_RESPONSE" or is_explicit_compaction_step(step):
                            raise ValueError(
                                f"duplicate token/compaction step index: {idx}"
                            )
                        else:
                            if cutoff_dt is not None and step_dt is not None and step_dt > cutoff_dt:
                                past_cutoff = True
                            continue
                tail_last_step_index = idx
                tail_last_in_progress = tail_in_progress

            if cutoff_dt is not None and step_dt is not None and step_dt > cutoff_dt:
                past_cutoff = True
                continue
            if past_cutoff:
                continue

            ledger.observe_step(step)

    result = ledger.finalize()
    result.update(
        {
            "conversation_id": conv_id,
            "transcript_path": str(resolved),
            "cutoff": cutoff_str,
            "generated_at": utc_now_iso(),
        }
    )
    return result


def aggregate_usage(paths: list[str | Path]) -> tuple[dict[str, Any], int]:
    """Aggregate usage across distinct transcripts, failing closed on errors or mixed bases."""
    errors: list[dict[str, str]] = []
    sessions: list[dict[str, Any]] = []
    seen_paths: set[Path] = set()
    seen_conv_ids: set[str] = set()
    expected_basis: str | None = None
    mixed_basis_seen = False

    if not paths:
        errors.append(
            {"path": "", "error": "At least one transcript path is required"}
        )

    for raw_path in paths:
        try:
            resolved_candidate = Path(raw_path).expanduser().resolve()
        except (OSError, ValueError) as exc:
            errors.append({"path": str(raw_path), "error": str(exc)})
            continue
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
                mixed_basis_seen = True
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
                    "transcript_path": snap.get(
                        "transcript_path", str(resolved_candidate)
                    ),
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
            "accounting_basis": (
                None
                if mixed_basis_seen or len({s["accounting_basis"] for s in sessions}) > 1
                else expected_basis
            ),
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
        totals[field] = (
            None if any(v is None for v in values) else sum(values)  # type: ignore[arg-type]
        )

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
