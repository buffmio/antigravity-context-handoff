"""Core constants, atomic JSON state primitives, and shared telemetry helpers for context-handoff."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

ACCOUNTING_BASIS = "antigravity.transcript.planner_response.v1"

MODEL_CONTEXT_WINDOWS: tuple[tuple[str, int], ...] = (
    ("gemini", 512_000),
    ("claude", 840_000),
)

DEFAULT_L1_RATIO = 0.70
DEFAULT_L2_RATIO = 0.80
DEFAULT_BURST_L2_RATIO = 0.85
DEFAULT_QUALITY_CHECK_TOKENS = 200_000
DEFAULT_QUALITY_CHECK_STEPS = 60
DEFAULT_HANDOFF_RETENTION_DAYS = 30

COMPACTION_MIN_PREV_TOKENS = 50_000
COMPACTION_DROP_RATIO = 0.65

HANDSHAKE_STATUSES: tuple[str, ...] = (
    "verified",
    "regression",
    "needs-compatible-permissions",
)

HANDSHAKE_STATUS_TO_MARKER: dict[str, str] = {
    "verified": "HANDOFF VERIFIED",
    "regression": "HANDOFF REGRESSION",
    "needs-compatible-permissions": "HANDOFF NEEDS COMPATIBLE PERMISSIONS",
}

LIFECYCLE_STATES: tuple[str, ...] = (
    "PREPARED",
    "DISPATCHED",
    "VISIBLE",
    "VERIFIED",
    "BLOCKED",
    "ARCHIVED",
)

_TOKEN_BUDGET_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([kKmM%]?)$")
FAILED_STEP_STATUSES = frozenset({"CANCELLED", "CANCELED", "FAILED", "ERROR"})
IN_PROGRESS_STEP_STATUSES = frozenset({"RUNNING", "PENDING", "IN_PROGRESS"})
_FAILED_STEP_STATUSES = FAILED_STEP_STATUSES
_INCOMPLETE_COMPACTION_STATUSES = FAILED_STEP_STATUSES | IN_PROGRESS_STEP_STATUSES | frozenset(
    {"SKIPPED"}
)
ROUTING_MODEL_ALIASES = frozenset({"auto", "default"})
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
_FORBIDDEN_ID_CHARS = frozenset('/\\:*?"<>|`')
_MAX_IDENTIFIER_LEN = 128
_PROVIDER_PREFIXES: tuple[str, ...] = (
    "models/",
    "google/",
    "anthropic/",
    "openai/",
    "vertex/",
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


def is_usable_model_name(model: Any) -> bool:
    """Return True if model is a concrete model name rather than empty or a routing alias."""
    if not isinstance(model, str):
        return False
    cleaned = model.strip()
    return bool(cleaned) and cleaned.lower() not in ROUTING_MODEL_ALIASES


def _infer_installed_plugin_dir_name() -> str:
    """Infer installed plugin directory name when running inside a plugins/<dir>/ tree."""
    try:
        resolved = Path(__file__).resolve()
        # Layout: <root>/plugins/<install_dir>/skills/context-handoff/scripts/handoff_core.py
        if (
            len(resolved.parents) >= 5
            and resolved.parents[2].name == "skills"
            and resolved.parents[4].name == "plugins"
            and resolved.parents[3].name
        ):
            return resolved.parents[3].name
    except OSError:
        pass
    return "context-handoff"


def resolve_app_data_dir(override: str | Path | None = None) -> Path:
    """Resolve the Antigravity application data directory.

    Priority: override > ANTIGRAVITY_APP_DATA_DIR > derived from PLUGIN_DATA
    (when matching <app>/plugin_data/<name>) > ~/.gemini/antigravity.
    """
    if override is not None:
        raw_override = str(override).strip()
        if raw_override and raw_override != ".":
            return Path(raw_override).expanduser()
        if isinstance(override, Path) and override == Path("."):
            return override.expanduser()

    env_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()

    env_plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if env_plugin_data:
        plugin_path = Path(env_plugin_data).expanduser()
        if (
            plugin_path.name
            and plugin_path.parent.name == "plugin_data"
            and plugin_path.parent.parent != plugin_path.parent
        ):
            return plugin_path.parent.parent

    return Path.home() / ".gemini" / "antigravity"


def resolve_plugin_data_dir(override: str | Path | None = None) -> Path:
    """Resolve plugin data dir: override > PLUGIN_DATA > <app_data_dir>/plugin_data/<plugin_dir>."""
    if override is not None:
        raw_override = str(override).strip()
        if raw_override and raw_override != ".":
            return Path(raw_override).expanduser()
        if isinstance(override, Path) and override == Path("."):
            return override.expanduser()

    env_plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if env_plugin_data:
        return Path(env_plugin_data).expanduser()

    return resolve_app_data_dir() / "plugin_data" / _infer_installed_plugin_dir_name()


def sha256_text(value: str) -> str:
    """Return the lowercase hex SHA-256 digest of a UTF-8 string."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def validate_identifier(value: str, kind: str) -> str:
    """Validate a filesystem- and prompt-safe identifier."""
    if not isinstance(value, str):
        raise ValueError(f"Invalid {kind} identifier: {value!r}")
    clean = value.strip()
    if (
        not clean
        or len(clean) > _MAX_IDENTIFIER_LEN
        or clean in {".", ".."}
        or any(
            ord(ch) < 32
            or ord(ch) == 127
            or ch.isspace()
            or ch in _FORBIDDEN_ID_CHARS
            for ch in clean
        )
    ):
        raise ValueError(f"Invalid {kind} identifier: {value!r}")
    return clean


def session_state_path(data_dir: Path, conversation_id: str) -> Path:
    """Return the hashed session state file path for a conversation ID."""
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        raise ValueError("conversation_id must not be empty")
    return Path(data_dir) / "sessions" / f"{sha256_text(conversation_id.strip())}.json"


def handoff_state_path(data_dir: Path, handoff_id: str) -> Path:
    """Return the persisted transaction state file path for a handoff ID."""
    clean_id = validate_identifier(handoff_id, "handoff_id")
    return Path(data_dir) / "handoffs" / f"{clean_id}.json"


def read_json_safe(
    path: Path,
    default: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read a JSON object from disk, returning a copy of default if missing or invalid."""
    fallback = dict(default) if default is not None else {}
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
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
    payload = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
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
    *,
    timeout_sec: float | None = None,
) -> dict[str, Any]:
    """Read-modify-write a JSON object under both thread and POSIX flock exclusion."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.parent / f"{target.name}.lock"
    thread_lock = _get_thread_lock(target)
    deadline = (
        time.monotonic() + max(0.0, float(timeout_sec))
        if timeout_sec is not None
        else None
    )

    if deadline is not None:
        remaining = max(0.0, deadline - time.monotonic())
        if not thread_lock.acquire(timeout=remaining):
            raise TimeoutError(f"Timed out acquiring thread lock for {target}")
    else:
        thread_lock.acquire()

    try:
        inode_retries = 0
        max_inode_retries = 200
        while True:
            lock_file = open(lock_path, "a+", encoding="utf-8")
            try:
                if fcntl is not None:
                    if deadline is None:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                    else:
                        while True:
                            try:
                                fcntl.flock(
                                    lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
                                )
                                break
                            except BlockingIOError as exc:
                                if time.monotonic() >= deadline:
                                    raise TimeoutError(
                                        f"Timed out acquiring file lock for {lock_path}"
                                    ) from exc
                                time.sleep(0.01)
                    # Guard against POSIX flock-unlink inode split race.
                    try:
                        fd_stat = os.fstat(lock_file.fileno())
                        path_stat = os.stat(lock_path)
                        if fd_stat.st_ino != path_stat.st_ino or fd_stat.st_dev != path_stat.st_dev:
                            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                            lock_file.close()
                            inode_retries += 1
                            if (
                                (deadline is not None and time.monotonic() >= deadline)
                                or (deadline is None and inode_retries >= max_inode_retries)
                            ):
                                raise TimeoutError(
                                    f"Timed out acquiring stable lock inode for {lock_path}"
                                )
                            time.sleep(0.005)
                            continue
                    except FileNotFoundError:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                        lock_file.close()
                        inode_retries += 1
                        if (
                            (deadline is not None and time.monotonic() >= deadline)
                            or (deadline is None and inode_retries >= max_inode_retries)
                        ):
                            raise TimeoutError(
                                f"Timed out acquiring stable lock inode for {lock_path}"
                            )
                        time.sleep(0.005)
                        continue
                    except OSError:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                        lock_file.close()
                        raise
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
            finally:
                if not lock_file.closed:
                    lock_file.close()
    finally:
        thread_lock.release()


def safe_unlink_lock(
    lock_path: Path,
    *,
    unlink_target: Path | None = None,
    should_unlink: Callable[[], bool] | None = None,
) -> bool:
    """Safely remove a lock file (and optionally its paired data file) only when uncontended.

    When `should_unlink` is provided, acquires the lock (creating it if needed so
    concurrent `locked_update_json` writers synchronize) and evaluates `should_unlink()`
    while holding the lock before unlinking.
    """
    if fcntl is None:
        if should_unlink is not None:
            try:
                if not should_unlink():
                    return False
            except OSError:
                return False
        removed = False
        try:
            if unlink_target is not None:
                unlink_target.unlink(missing_ok=True)
                removed = True
            lock_path.unlink(missing_ok=True)
            return True if not unlink_target else removed
        except OSError:
            return False

    open_flags = (os.O_CREAT | os.O_RDWR) if should_unlink is not None else os.O_RDONLY
    try:
        fd = os.open(str(lock_path), open_flags, 0o600)
    except FileNotFoundError:
        if unlink_target is not None:
            try:
                unlink_target.unlink(missing_ok=True)
                return True
            except OSError:
                return False
        return True
    except OSError:
        return False

    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        try:
            fd_stat = os.fstat(fd)
            path_stat = os.stat(lock_path)
            if fd_stat.st_ino != path_stat.st_ino or fd_stat.st_dev != path_stat.st_dev:
                return False
            if should_unlink is not None and not should_unlink():
                return False
            if unlink_target is not None:
                unlink_target.unlink(missing_ok=True)
            lock_path.unlink(missing_ok=True)
            return True
        except OSError:
            return False
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(fd)


def iter_unfenced_lines(text: str) -> tuple[list[tuple[int, str]], bool]:
    """Return ((1-based lineno, line) for lines outside CommonMark code fences, has_unclosed_fence)."""
    unfenced: list[tuple[int, str]] = []
    fence_char: str | None = None
    fence_len = 0
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip(" ")
        leading_spaces = len(line) - len(stripped)
        if fence_char is not None:
            if leading_spaces <= 3:
                rest = stripped.rstrip(" \t")
                if rest and len(rest) >= fence_len and set(rest) == {fence_char}:
                    fence_char = None
                    fence_len = 0
            continue
        match = _FENCE_OPEN_RE.match(line)
        if match:
            marker = match.group(1)
            # CommonMark: backtick info strings must not contain backticks.
            info = line[match.end() :]
            if marker[0] == "`" and "`" in info:
                unfenced.append((lineno, line))
                continue
            fence_char = marker[0]
            fence_len = len(marker)
            continue
        unfenced.append((lineno, line))
    return unfenced, fence_char is not None


def strip_fenced_blocks(text: str) -> str:
    """Return text with CommonMark fenced code blocks removed."""
    unfenced, _ = iter_unfenced_lines(text)
    return "\n".join(line for _, line in unfenced)


def write_verified_json(output_path: Path, data: dict[str, Any]) -> None:
    """Atomically write a UTF-8 JSON object to disk and verify round-trip readback equality."""
    target = Path(output_path)
    atomic_write_json(target, data)
    readback = json.loads(target.read_text(encoding="utf-8"))
    if readback != data:
        raise ValueError(f"UTF-8 output readback mismatch for {target}")


def parse_iso_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    if not isinstance(value, str):
        raise ValueError(f"Invalid ISO-8601 timestamp: {value!r}")
    raw = value.strip()
    if not raw:
        raise ValueError("Empty ISO-8601 timestamp")
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc_z(dt: datetime) -> str:
    """Format a datetime as a UTC ISO-8601 string with a trailing 'Z'."""
    utc_dt = (
        dt.replace(tzinfo=timezone.utc)
        if dt.tzinfo is None
        else dt.astimezone(timezone.utc)
    )
    return utc_dt.isoformat().replace("+00:00", "Z")


def utc_now_iso() -> str:
    """Return the current UTC timestamp as an ISO-8601 string with Z suffix."""
    return format_utc_z(datetime.now(timezone.utc))


def load_plugin_config(data_dir: Path | None) -> dict[str, Any]:
    """Read plugin config.json once, returning an empty dict if missing or invalid."""
    if data_dir is None:
        return {}
    return read_json_safe(Path(data_dir) / "config.json", default={})


def _positive_int(value: Any) -> int | None:
    if type(value) is int and value > 0:
        return value
    return None


def _parse_token_budget(raw: str, base_window: int | None = None) -> int | None:
    """Parse an integer, K/M shorthand, or percentage token budget.

    Percentage budgets require base_window; explicit absolute/K/M overrides are
    honored as specified so users can override outdated built-in defaults.
    """
    cleaned = raw.strip()
    if not cleaned:
        return None
    match = _TOKEN_BUDGET_RE.match(cleaned)
    if not match:
        return None
    num_str, unit = match.group(1), match.group(2).lower()
    if unit == "%":
        if base_window is None or base_window <= 0:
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
    return tokens


def resolve_monitoring_thresholds(
    data_dir: Path | None = None,
    *,
    cfg: dict[str, Any] | None = None,
) -> dict[str, float]:
    """Return validated (l1_ratio, l2_ratio, burst_l2_ratio) with fail-open defaults."""
    defaults = {
        "l1_ratio": DEFAULT_L1_RATIO,
        "l2_ratio": DEFAULT_L2_RATIO,
        "burst_l2_ratio": DEFAULT_BURST_L2_RATIO,
    }
    config = cfg if cfg is not None else load_plugin_config(data_dir)
    if not isinstance(config, dict) or not config:
        return defaults

    def _ratio(key: str, fallback: float) -> float:
        raw = config.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if 0.0 < val <= 1.0:
                return val
        return fallback

    l1 = _ratio("l1_ratio", DEFAULT_L1_RATIO)
    l2 = _ratio("l2_ratio", DEFAULT_L2_RATIO)
    default_burst = max(DEFAULT_BURST_L2_RATIO, l2)
    burst = _ratio("burst_l2_ratio", default_burst)
    if not (0.0 < l1 < l2 <= burst <= 1.0):
        return defaults
    return {
        "l1_ratio": l1,
        "l2_ratio": l2,
        "burst_l2_ratio": burst,
    }


def resolve_quality_check_tokens(
    data_dir: Path | None = None,
    *,
    cfg: dict[str, Any] | None = None,
) -> int | None:
    """Return absolute-token one-shot quality-check threshold (None disables)."""
    config = cfg if cfg is not None else load_plugin_config(data_dir)
    if not isinstance(config, dict) or "quality_check_tokens" not in config:
        return DEFAULT_QUALITY_CHECK_TOKENS
    raw = config.get("quality_check_tokens")
    if raw is None or raw is False or (type(raw) is int and raw == 0):
        return None
    if type(raw) is int and raw > 0:
        return raw
    return DEFAULT_QUALITY_CHECK_TOKENS


def resolve_quality_check_steps(
    data_dir: Path | None = None,
    *,
    cfg: dict[str, Any] | None = None,
) -> int | None:
    """Return planner-steps quality-check threshold (None disables)."""
    config = cfg if cfg is not None else load_plugin_config(data_dir)
    if not isinstance(config, dict) or "quality_check_steps" not in config:
        return DEFAULT_QUALITY_CHECK_STEPS
    raw = config.get("quality_check_steps")
    if raw is None or raw is False or (type(raw) is int and raw == 0):
        return None
    if type(raw) is int and raw > 0:
        return raw
    return DEFAULT_QUALITY_CHECK_STEPS


def resolve_handoff_retention_days(
    data_dir: Path | None = None,
    *,
    cfg: dict[str, Any] | None = None,
) -> int | None:
    """Return retention period in days for expired handoffs/backups (None disables pruning)."""
    config = cfg if cfg is not None else load_plugin_config(data_dir)
    if not isinstance(config, dict) or "handoff_retention_days" not in config:
        return DEFAULT_HANDOFF_RETENTION_DAYS
    raw = config.get("handoff_retention_days")
    if raw is None or raw is False or (type(raw) is int and raw == 0):
        return None
    if type(raw) is int and raw > 0:
        return raw
    return DEFAULT_HANDOFF_RETENTION_DAYS


def _strip_provider_prefix(model_lower: str) -> str:
    for provider_prefix in _PROVIDER_PREFIXES:
        if model_lower.startswith(provider_prefix):
            return model_lower[len(provider_prefix) :]
    return model_lower


def _match_context_window(
    model_lower: str,
    entries: list[tuple[str, int]],
) -> int | None:
    """Resolve context window using exact match then boundary-safe longest prefix."""
    norm_model = _strip_provider_prefix(model_lower)
    candidates = [model_lower] if norm_model == model_lower else [model_lower, norm_model]

    exact_map: dict[str, int] = {k: v for k, v in entries}
    for cand in candidates:
        if cand in exact_map:
            return exact_map[cand]

    best_len = -1
    best_val: int | None = None
    for cand in candidates:
        for prefix, window in entries:
            if not prefix or not cand.startswith(prefix):
                continue
            # Require end or non-alphanumeric boundary for non-hyphenated prefixes
            # so 'gpt-5' does not accidentally match 'gpt-50'.
            if not prefix.endswith("-") and len(cand) > len(prefix):
                if cand[len(prefix)].isalnum():
                    continue
            if len(prefix) > best_len:
                best_len = len(prefix)
                best_val = window
    return best_val


def resolve_context_window(
    model: str | None,
    data_dir: Path | None = None,
    *,
    cfg: dict[str, Any] | None = None,
) -> tuple[int | None, str]:
    """Resolve (context_window, window_source) without inventing unverified defaults."""
    base_window: int | None = None
    base_source = "unknown"

    if model and isinstance(model, str):
        model_clean = model.strip()
        if model_clean:
            model_lower = model_clean.lower()
            config = cfg if cfg is not None else load_plugin_config(data_dir)
            windows = config.get("context_windows") if isinstance(config, dict) else None
            if isinstance(windows, dict):
                exact = _positive_int(windows.get(model_clean))
                if exact is not None:
                    base_window = exact
                    base_source = "config_file"
                else:
                    config_entries: list[tuple[str, int]] = []
                    for key, raw_val in windows.items():
                        val = _positive_int(raw_val)
                        if isinstance(key, str) and key.strip() and val is not None:
                            config_entries.append((key.strip().lower(), val))
                    matched_cfg = _match_context_window(model_lower, config_entries)
                    if matched_cfg is not None:
                        base_window = matched_cfg
                        base_source = "config_file"

            if base_window is None:
                matched_builtin = _match_context_window(
                    model_lower, list(MODEL_CONTEXT_WINDOWS)
                )
                if matched_builtin is not None:
                    base_window = matched_builtin
                    base_source = "builtin_default"

    compact_override = os.environ.get("AGY_CLI_AUTO_COMPACT_OVERRIDE", "").strip()
    if compact_override:
        parsed_compact = _parse_token_budget(compact_override, base_window=base_window)
        if parsed_compact is not None:
            return parsed_compact, "compact_override"

    return base_window, base_source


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
    if isinstance(status, str) and status.strip().upper() in _INCOMPLETE_COMPACTION_STATUSES:
        return False
    return True


def is_compaction_drop(
    prev_tokens: int | None,
    cur_tokens: int,
    *,
    prev_model: str | None = None,
    cur_model: str | None = None,
) -> bool:
    """Return True if occupancy drops sharply enough (>=50k & <=65%) on the same model."""
    if (
        isinstance(prev_model, str)
        and isinstance(cur_model, str)
        and prev_model.strip()
        and cur_model.strip()
        and prev_model.strip() != cur_model.strip()
    ):
        return False
    return (
        type(prev_tokens) is int
        and type(cur_tokens) is int
        and prev_tokens >= COMPACTION_MIN_PREV_TOKENS
        and cur_tokens > 0
        and cur_tokens <= int(prev_tokens * COMPACTION_DROP_RATIO)
    )


def is_burst_headroom_hit(
    used_tokens: int | None,
    context_window: int | None,
    recent_max_delta: int,
    burst_l2_ratio: float,
) -> bool:
    """Return True when projected next-step occupancy meets or exceeds burst L2 headroom."""
    return bool(
        type(used_tokens) is int
        and type(context_window) is int
        and type(recent_max_delta) is int
        and isinstance(burst_l2_ratio, (int, float))
        and not isinstance(burst_l2_ratio, bool)
        and math.isfinite(float(burst_l2_ratio))
        and used_tokens >= 0
        and context_window > 0
        and recent_max_delta > 0
        and (used_tokens + recent_max_delta) >= int(round(context_window * float(burst_l2_ratio)))
    )


def _iter_embedded_json_objects(text: str) -> Iterator[dict[str, Any]]:
    """Extract JSON objects embedded inside mixed text using JSONDecoder.raw_decode."""
    decoder = json.JSONDecoder()
    pos = 0
    length = len(text)
    failed_attempts = 0
    max_failed_attempts = 512
    while pos < length:
        brace = text.find("{", pos)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
        except json.JSONDecodeError:
            failed_attempts += 1
            if failed_attempts >= max_failed_attempts:
                break
            pos = brace + 1
            continue
        if isinstance(obj, dict):
            yield from extract_json_objects(obj)
        pos = max(end, brace + 1)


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
            if "{" in stripped:
                yield from _iter_embedded_json_objects(stripped)
        else:
            yield from extract_json_objects(parsed)


def extract_tool_json_objects(content: Any) -> list[dict[str, Any]]:
    """Extract JSON dict objects from raw tool output."""
    if not isinstance(content, str) or not content.strip():
        return []
    return list(extract_json_objects(content))


def load_transcript_full_contents(
    transcript_path: Path,
    *,
    strict: bool = False,
    step_indices: set[int] | None = None,
) -> dict[int, str]:
    """Load step_index -> content mappings from sibling transcript_full.jsonl."""
    full_path = Path(transcript_path).parent / "transcript_full.jsonl"
    if not full_path.is_file():
        return {}
    if step_indices is not None and not step_indices:
        return {}
    mapping: dict[int, str] = {}
    errors_mode = "strict" if strict else "replace"
    try:
        with open(full_path, "r", encoding="utf-8", errors=errors_mode) as handle:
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
                    if step_indices is None or idx in step_indices:
                        mapping[idx] = content
    except OSError:
        if strict:
            raise
        return {}
    except UnicodeDecodeError as exc:
        raise ValueError(f"Invalid UTF-8 in {full_path.name}: {exc}") from exc
    return mapping
