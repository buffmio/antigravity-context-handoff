"""Core constants, atomic JSON state primitives, and packet validation for context-handoff."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

ACCOUNTING_BASIS = "antigravity.transcript.planner_response.v1"

REQUIRED_SECTIONS: tuple[str, ...] = (
    "Goal & Acceptance Criteria",
    "Communication Preferences",
    "Constraints",
    "Workspace",
    "Verified",
    "Unverified & Open",
    "Discarded Approaches",
    "Next Action & Sentinel",
    "Handoff State",
)

GOAL_STATUSES: tuple[str, ...] = (
    "active",
    "paused",
    "complete",
    "blocked",
    "none",
    "unknown",
)

HANDSHAKE_STATUSES: tuple[str, ...] = (
    "verified",
    "regression",
    "needs-compatible-permissions",
    "goal-unverified",
)

HANDSHAKE_STATUS_TO_MARKER: dict[str, str] = {
    "verified": "HANDOFF VERIFIED",
    "regression": "HANDOFF REGRESSION",
    "needs-compatible-permissions": "HANDOFF NEEDS COMPATIBLE PERMISSIONS",
    "goal-unverified": "HANDOFF GOAL UNVERIFIED",
}

HANDSHAKE_STATUS_TO_LIFECYCLE: dict[str, str] = {
    "verified": "HANDSHAKE_VERIFIED",
    "regression": "HANDOFF_REGRESSION",
    "needs-compatible-permissions": "HANDOFF_NEEDS_COMPATIBLE_PERMISSIONS",
    "goal-unverified": "HANDOFF_GOAL_UNVERIFIED",
}

MODEL_CONTEXT_WINDOWS: tuple[tuple[str, int], ...] = (
    ("gemini-4-neon", 512_000),
    ("gemini-4-carbon", 512_000),
    ("gemini-4-hydrogen", 512_000),
    ("gemini-", 256_000),
    ("claude-", 256_000),
    ("gpt-5", 256_000),
    ("gpt-6", 256_000),
)

DEFAULT_L1_RATIO = 0.70
DEFAULT_L2_RATIO = 0.80
DEFAULT_BURST_L2_RATIO = 0.85
DEFAULT_QUALITY_CHECK_TOKENS = 200_000

_TOKEN_BUDGET_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([kKmM%]?)$")

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pem-private-key",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    ),
    (
        "openai-api-key",
        re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
    ),
    (
        "github-classic-token",
        re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    ),
    (
        "github-fine-grained-pat",
        re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    ),
    (
        "aws-access-key",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ),
    (
        "google-api-key",
        re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    ),
    (
        "slack-token",
        re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
    ),
    (
        "bearer-token",
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    ),
    (
        "jwt-token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    (
        "explicit-secret-assignment",
        re.compile(
            r"(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|private[_-]?token)"
            r"\s*[:=]\s*[\"']?[A-Za-z0-9._~+/=-]{16,}"
        ),
    ),
)

REQUIRED_SECTION_FIELDS: dict[str, tuple[str, ...]] = {
    "Communication Preferences": (
        "Reply language",
        "Locale or time zone",
    ),
    "Workspace": (
        "Path",
        "Kind",
        "Compatibility",
        "Repo",
        "Branch & HEAD",
        "Working state",
    ),
    "Handoff State": (
        "Goal status",
        "Source archival",
        "Trigger & usage",
        "Backup packet",
    ),
}

TEMPLATE = """# Context Handoff Packet

- Created: [FILL: UTC ISO-8601 timestamp]
- Handoff ID: [FILL: handoff ID]
- Chain ID: [FILL: chain ID]
- Source conversation: [FILL: source conversation ID]
- Source project: [FILL: source project ID]

## Goal & Acceptance Criteria
[FILL: concise goal statement and verifiable acceptance criteria]

## Communication Preferences
- Reply language: [FILL: exact reply language, e.g. English or 中文]
- Locale or time zone: [FILL: explicit locale or time zone, e.g. UTC]

## Constraints
[FILL: constraints, invariants, authorization scope, and boundaries]

## Workspace
- Path: [FILL: absolute workspace path]
- Kind: [FILL: primary git checkout | linked worktree | projectless]
- Compatibility: [FILL: compatible | needs-compatible-workspace | portable-projectless]
- Repo: [FILL: repository name or artifact identity]
- Branch & HEAD: [FILL: branch and HEAD commit, or equivalent identity]
- Working state: [FILL: clean/dirty summary and diff hash when applicable]

## Verified
- [FILL: VERIFIED — items verified with exact checks]

## Unverified & Open
- [FILL: UNVERIFIED — open or unverified items]

## Discarded Approaches
- [FILL: failed or discarded approaches]

## Next Action & Sentinel
- [FILL: concrete immediate next action and destination sentinel checks]

## Handoff State
- Goal status: [FILL: active|paused|complete|blocked|none|unknown]
- Source archival: [FILL: authorized | not-authorized | conditional; source remains intact until confirmed]
- Trigger & usage: [FILL: trigger reason and observed token/compaction usage]
- Backup packet: [FILL: backup packet path (source recovery only; destination must not open)]
"""

_PLACEHOLDER_RE = re.compile(r"\[(?:fill|todo|tbd)\b[^\]]*\]", re.IGNORECASE)
_VERIFIED_RE = re.compile(r"\bVERIFIED\b")
_UNVERIFIED_RE = re.compile(r"\bUNVERIFIED\b")
_UNVERIFIED_ITEM_LINE_RE = re.compile(
    r"(?m)^\s*(?:[-*+]\s+|\d+[.)]\s+)?(?:\*\*)?UNVERIFIED\b"
)
_HEADING_RE = re.compile(r"^##(?!#)\s+(.+?)\s*$")
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_GOAL_STATUS_RE = re.compile(
    r"(?mi)^[^\S\r\n]*-[^\S\r\n]*Goal status[^\S\r\n]*:[^\S\r\n]*(\S.*?)[^\S\r\n]*\r?$"
)

_THREAD_LOCKS: dict[Path, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _get_thread_lock(path: Path) -> threading.Lock:
    resolved = path.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[resolved] = lock
        return lock


def resolve_app_data_dir(override: str | Path | None = None) -> Path:
    """Resolve the Antigravity application data directory."""
    if override is not None:
        return Path(override).expanduser()
    env_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".gemini" / "antigravity"


def resolve_plugin_data_dir(override: str | Path | None = None) -> Path:
    """Resolve the plugin data directory following PLUGIN_DATA > ANTIGRAVITY_APP_DATA_DIR > default."""
    if override is not None:
        return Path(override).expanduser()
    env_plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if env_plugin_data:
        return Path(env_plugin_data).expanduser()
    return resolve_app_data_dir() / "plugin_data" / "context-handoff"


def sha256_text(value: str) -> str:
    """Return the lowercase hex SHA-256 digest of a UTF-8 string."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _validate_state_id(value: str, kind: str) -> str:
    clean = value.strip()
    if not clean or "/" in clean or "\\" in clean or clean in {".", ".."}:
        raise ValueError(f"Invalid {kind} identifier: {value!r}")
    return clean


def session_state_path(data_dir: Path, conversation_id: str) -> Path:
    """Return the hashed session state file path for a conversation ID."""
    clean_id = conversation_id.strip()
    if not clean_id:
        raise ValueError("conversation_id must not be empty")
    return Path(data_dir) / "sessions" / f"{sha256_text(clean_id)}.json"


def handoff_state_path(data_dir: Path, handoff_id: str) -> Path:
    """Return the persisted transaction state file path for a handoff ID."""
    clean_id = _validate_state_id(handoff_id, "handoff_id")
    return Path(data_dir) / "handoffs" / f"{clean_id}.json"


def read_json_safe(path: Path, default: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read a JSON object from disk, returning a copy of default if missing or invalid."""
    fallback = dict(default) if default is not None else {}
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return fallback
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return fallback
    if not isinstance(parsed, dict):
        return fallback
    return parsed


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write a JSON dictionary to path using a same-directory temp file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def locked_update_json(
    path: Path,
    updater: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Read-modify-write a JSON object under both thread and flock exclusion."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.parent / f"{target.name}.lock"
    thread_lock = _get_thread_lock(target)

    with thread_lock:
        with open(lock_path, "a+", encoding="utf-8") as lock_file:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                current = read_json_safe(target, default={})
                updated = updater(current)
                if not isinstance(updated, dict):
                    raise TypeError("updater must return a dict")
                atomic_write_json(target, updated)
                return updated
            finally:
                if fcntl is not None:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def parse_iso_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    raw = value.strip()
    if not raw:
        raise ValueError("Empty ISO-8601 timestamp")
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def utc_now_iso() -> str:
    """Return the current UTC timestamp as an ISO-8601 string with Z suffix."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _positive_int(value: Any) -> int | None:
    if type(value) is int and value > 0:
        return value
    return None


def _parse_token_budget(raw: str, base_window: int | None = None, *, allow_percent: bool = False) -> int | None:
    """Parse an integer, K/M shorthand, or optional percentage token budget."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    match = _TOKEN_BUDGET_RE.match(cleaned)
    if not match:
        return None
    num_str, unit = match.group(1), match.group(2).lower()
    if unit == "%":
        if not allow_percent or base_window is None or base_window <= 0:
            return None
        pct = float(num_str)
        if pct <= 0 or pct > 100:
            return None
        return max(1, int(round(base_window * (pct / 100.0))))
    if unit == "":
        if "." in num_str:
            return None
        tokens = int(num_str)
    elif unit == "k":
        tokens = int(round(float(num_str) * 1_000))
    elif unit == "m":
        tokens = int(round(float(num_str) * 1_000_000))
    else:
        return None
    if tokens <= 0:
        return None
    if allow_percent and base_window is not None and base_window > 0:
        return min(tokens, base_window)
    return tokens


def resolve_monitoring_thresholds(data_dir: Path | None = None) -> dict[str, float]:
    """Return validated (l1_ratio, l2_ratio, burst_l2_ratio) with fail-open defaults."""
    defaults = {
        "l1_ratio": DEFAULT_L1_RATIO,
        "l2_ratio": DEFAULT_L2_RATIO,
        "burst_l2_ratio": DEFAULT_BURST_L2_RATIO,
    }
    if data_dir is None:
        return defaults
    cfg = read_json_safe(Path(data_dir) / "config.json", default={})
    if not isinstance(cfg, dict):
        return defaults

    def _ratio(key: str, fallback: float) -> float:
        raw = cfg.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if 0.0 < val <= 1.0:
                return val
        return fallback

    l1 = _ratio("l1_ratio", DEFAULT_L1_RATIO)
    l2 = _ratio("l2_ratio", DEFAULT_L2_RATIO)
    burst = _ratio("burst_l2_ratio", DEFAULT_BURST_L2_RATIO)
    if not (0.0 < l1 < l2 <= burst <= 1.0):
        return defaults
    return {
        "l1_ratio": l1,
        "l2_ratio": l2,
        "burst_l2_ratio": burst,
    }


def resolve_quality_check_tokens(data_dir: Path | None = None) -> int | None:
    """Return absolute-token one-shot quality-check threshold (None disables)."""
    if data_dir is None:
        return DEFAULT_QUALITY_CHECK_TOKENS
    cfg = read_json_safe(Path(data_dir) / "config.json", default={})
    if not isinstance(cfg, dict) or "quality_check_tokens" not in cfg:
        return DEFAULT_QUALITY_CHECK_TOKENS
    raw = cfg.get("quality_check_tokens")
    if raw is None or (type(raw) is int and raw == 0):
        return None
    if type(raw) is int and raw > 0:
        return raw
    return DEFAULT_QUALITY_CHECK_TOKENS


def resolve_context_window(
    model: str | None,
    data_dir: Path | None = None,
) -> tuple[int | None, str]:
    """Resolve (context_window, window_source) without inventing unverified defaults."""
    base_window: int | None = None
    base_source = "unknown"
    if model and isinstance(model, str):
        model_clean = model.strip()
        if model_clean:
            model_lower = model_clean.lower()
            if data_dir is not None:
                cfg = read_json_safe(Path(data_dir) / "config.json", default={})
                windows = cfg.get("context_windows")
                if isinstance(windows, dict):
                    exact = _positive_int(windows.get(model_clean))
                    if exact is not None:
                        base_window = exact
                        base_source = "config_file"
                    else:
                        lowered_map: dict[str, int] = {}
                        for key, raw_val in windows.items():
                            val = _positive_int(raw_val)
                            if isinstance(key, str) and val is not None:
                                lowered_map[key.strip().lower()] = val
                        if model_lower in lowered_map:
                            base_window = lowered_map[model_lower]
                            base_source = "config_file"
                        else:
                            best_prefix_len = -1
                            best_val: int | None = None
                            for prefix, val in lowered_map.items():
                                if prefix and model_lower.startswith(prefix) and len(prefix) > best_prefix_len:
                                    best_prefix_len = len(prefix)
                                    best_val = val
                            if best_val is not None:
                                base_window = best_val
                                base_source = "config_file"

            if base_window is None:
                for prefix, window in MODEL_CONTEXT_WINDOWS:
                    if model_lower.startswith(prefix):
                        base_window = window
                        base_source = "builtin_default"
                        break

    compact_override = os.environ.get("AGY_CLI_AUTO_COMPACT_OVERRIDE", "").strip()
    if compact_override:
        parsed_compact = _parse_token_budget(
            compact_override,
            base_window=base_window,
            allow_percent=True,
        )
        if parsed_compact is not None:
            return parsed_compact, "compact_override"

    return base_window, base_source


def extract_json_objects(value: Any) -> Iterator[dict[str, Any]]:
    """Yield dict objects from nested Python containers, full JSON strings, or JSONL."""
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from extract_json_objects(item)
        return

    if isinstance(value, list):
        for item in value:
            yield from extract_json_objects(item)
        return

    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            for line in stripped.splitlines():
                line_s = line.strip()
                if not line_s:
                    continue
                try:
                    parsed_line = json.loads(line_s)
                except json.JSONDecodeError:
                    continue
                yield from extract_json_objects(parsed_line)
        else:
            yield from extract_json_objects(parsed)


def write_verified_json(output_path: Path, data: dict[str, Any]) -> None:
    """Write a UTF-8 JSON object to disk and verify round-trip readback equality."""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    target.write_text(rendered, encoding="utf-8")
    readback = json.loads(target.read_text(encoding="utf-8"))
    if readback != data:
        raise ValueError(f"UTF-8 output readback mismatch for {target}")


def load_transcript_full_contents(
    transcript_path: Path,
    *,
    strict: bool = False,
) -> dict[int, str]:
    """Load step_index -> content mappings from sibling transcript_full.jsonl."""
    full_path = Path(transcript_path).parent / "transcript_full.jsonl"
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
                if strict:
                    raise ValueError(
                        f"Malformed JSONL in {full_path.name} at line {lineno}: {exc}"
                    ) from exc
                continue
            if not isinstance(obj, dict):
                if strict:
                    raise ValueError(
                        f"Transcript line {lineno} in {full_path.name} must be a JSON object"
                    )
                continue
            idx = obj.get("step_index")
            content = obj.get("content")
            if type(idx) is int and idx >= 0 and isinstance(content, str):
                mapping[idx] = content
    return mapping


def extract_tool_json_objects(content: Any) -> list[dict[str, Any]]:
    """Extract JSON dict objects from raw tool output, including after 'Command output:'."""
    if not isinstance(content, str) or not content.strip():
        return []
    objs = list(extract_json_objects(content))
    if not objs and "Command output:" in content:
        objs = list(extract_json_objects(content.split("Command output:", 1)[1]))
    return objs


def parse_sections(text: str) -> tuple[dict[str, str], list[str]]:
    """Parse level-2 Markdown headings outside fenced code blocks, flagging duplicates."""
    sections: dict[str, str] = {}
    errors: list[str] = []

    current_heading: str | None = None
    current_lines: list[str] = []
    skip_duplicate = False

    fence_char: str | None = None
    fence_len = 0

    def _flush() -> None:
        if current_heading is not None and not skip_duplicate:
            sections[current_heading] = "\n".join(current_lines).strip()

    for line in text.splitlines():
        if fence_char is not None:
            stripped_l = line.lstrip()
            if (
                stripped_l.startswith(fence_char * fence_len)
                and not stripped_l.rstrip()[fence_len:].strip(fence_char)
            ):
                fence_char = None
                fence_len = 0
            if current_heading is not None and not skip_duplicate:
                current_lines.append(line)
            continue

        fence_match = _FENCE_OPEN_RE.match(line)
        if fence_match:
            marker, info = fence_match.group(1), fence_match.group(2)
            # CommonMark: backtick fence info strings cannot contain backticks.
            if not (marker[0] == "`" and "`" in info):
                fence_char = marker[0]
                fence_len = len(marker)
                if current_heading is not None and not skip_duplicate:
                    current_lines.append(line)
                continue

        heading_match = _HEADING_RE.match(line)
        if heading_match:
            _flush()
            heading = heading_match.group(1).strip()
            if heading in sections:
                errors.append(f"Duplicate section heading: {heading}")
                current_heading = heading
                current_lines = []
                skip_duplicate = True
            else:
                current_heading = heading
                current_lines = []
                skip_duplicate = False
            continue

        if current_heading is not None and not skip_duplicate:
            current_lines.append(line)

    _flush()
    return sections, errors


def _check_required_fields(
    section_name: str,
    body: str,
    errors: list[str],
) -> None:
    for label in REQUIRED_SECTION_FIELDS.get(section_name, ()):
        pattern = re.compile(
            rf"(?mi)^[^\S\r\n]*-[^\S\r\n]*{re.escape(label)}[^\S\r\n]*:[^\S\r\n]*\S.*$"
        )
        if not pattern.search(body):
            errors.append(
                f"Section '{section_name}' missing required field '- {label}: <value>'"
            )


def validate_packet_text(
    text: str,
    *,
    max_chars: int = 12_000,
    packet_path: str = "<inline>",
) -> dict[str, Any]:
    """Validate a handoff packet against section, boundary, enum, secret, and size rules."""
    errors: list[str] = []
    warnings: list[str] = []

    if type(max_chars) is not int or max_chars <= 0:
        errors.append("max_chars must be a positive integer")

    sections, parse_errors = parse_sections(text)
    errors.extend(parse_errors)

    for section_name in REQUIRED_SECTIONS:
        if section_name not in sections:
            errors.append(f"Missing required section: {section_name}")
            continue
        body = sections[section_name]
        if not body.strip():
            errors.append(f"Empty required section: {section_name}")
            continue
        _check_required_fields(section_name, body, errors)

    if _PLACEHOLDER_RE.search(text):
        errors.append("Unfilled placeholder marker ([FILL], [TODO], or [TBD]) found")

    verified_body = sections.get("Verified", "")
    if verified_body.strip():
        if not _VERIFIED_RE.search(verified_body):
            errors.append(
                "Section 'Verified' must contain explicit 'VERIFIED' marker"
            )
        if _UNVERIFIED_ITEM_LINE_RE.search(verified_body):
            errors.append(
                "Section 'Verified' must not contain 'UNVERIFIED' entries"
            )

    unverified_body = sections.get("Unverified & Open", "")
    if unverified_body.strip() and not _UNVERIFIED_RE.search(unverified_body):
        errors.append(
            "Section 'Unverified & Open' must contain explicit 'UNVERIFIED' marker"
        )

    goal_status: str | None = None
    handoff_state_body = sections.get("Handoff State", "")
    if handoff_state_body.strip():
        status_match = _GOAL_STATUS_RE.search(handoff_state_body)
        if status_match:
            candidate = status_match.group(1).strip()
            if candidate in GOAL_STATUSES:
                goal_status = candidate
            else:
                errors.append(
                    f"Invalid Goal status {candidate!r}; expected one of: {', '.join(GOAL_STATUSES)}"
                )

    for secret_name, pattern in SECRET_PATTERNS:
        if pattern.search(text):
            errors.append(f"Potential secret detected ({secret_name})")

    chars = len(text)
    if type(max_chars) is int and max_chars > 0 and chars > max_chars:
        errors.append(f"Packet length {chars} exceeds max_chars ({max_chars})")
    if chars < 400:
        warnings.append(f"Packet length {chars} is shorter than 400 characters")

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "chars": chars,
        "max_chars": max_chars,
        "packet_path": packet_path,
        "goal_status": goal_status,
        "sections": sections,
    }
