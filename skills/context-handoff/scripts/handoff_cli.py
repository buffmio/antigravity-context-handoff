#!/usr/bin/env python3
"""Unified deterministic CLI and persisted transaction state machine for context-handoff."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import select
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from conversation_bridge import (  # noqa: E402
    ConversationClient,
    ConversationServiceError,
    PermissionDeniedError,
    await_handshake,
    destination_transcript_path,
    verify_destination_visibility,
)
from handoff_core import (  # noqa: E402
    GOAL_STATUSES,
    HANDSHAKE_STATUS_TO_LIFECYCLE,
    HANDSHAKE_STATUS_TO_MARKER,
    HANDSHAKE_STATUSES,
    TEMPLATE,
    handoff_state_path,
    locked_update_json,
    parse_iso_utc,
    read_json_safe,
    resolve_app_data_dir,
    resolve_context_window,
    resolve_monitoring_thresholds,
    resolve_plugin_data_dir,
    session_state_path,
    utc_now_iso,
    validate_packet_text,
    write_verified_json,
)
from handoff_evidence import aggregate_usage, snapshot  # noqa: E402

_GIT_TIMEOUT_SEC = 10.0

_STATUS_TO_MARKER: dict[str, str] = HANDSHAKE_STATUS_TO_MARKER
_STATUS_TO_LIFECYCLE: dict[str, str] = HANDSHAKE_STATUS_TO_LIFECYCLE
_HEADER_LINE_RE = re.compile(r"^(?:-\s*)?([A-Za-z][A-Za-z0-9 _-]*?)\s*:\s*(.+?)\s*$")


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _error(
    command: str,
    message: str,
    *,
    code: int = 1,
    extra: dict[str, Any] | None = None,
) -> int:
    payload: dict[str, Any] = {"command": command, "error": message}
    if extra:
        payload.update(extra)
    print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
    return code


def _resolve_dirs(
    args: argparse.Namespace,
    *,
    need_app: bool = False,
) -> tuple[Path, Path | None]:
    data_dir = resolve_plugin_data_dir(getattr(args, "data_dir", None))
    app_dir = (
        resolve_app_data_dir(getattr(args, "app_data_dir", None))
        if need_app
        else None
    )
    return data_dir, app_dir


def _run_git(cwd: Path, git_args: list[str]) -> subprocess.CompletedProcess[str] | None:
    if not cwd.is_dir():
        return None
    try:
        return subprocess.run(
            ["git", *git_args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _hash_git_diff(repo_root: Path, *, unborn_head: bool) -> str | None:
    if not repo_root.is_dir():
        return None
    diff_cmd = ["git", "diff", "--cached"] if unborn_head else ["git", "diff", "HEAD"]
    try:
        proc = subprocess.Popen(
            diff_cmd,
            cwd=str(repo_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None

    hasher = hashlib.sha256()
    assert proc.stdout is not None
    deadline = time.monotonic() + _GIT_TIMEOUT_SEC
    fd = proc.stdout.fileno()
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(diff_cmd, _GIT_TIMEOUT_SEC)
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                raise subprocess.TimeoutExpired(diff_cmd, _GIT_TIMEOUT_SEC)
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            hasher.update(chunk)
        wait_remaining = max(0.0, deadline - time.monotonic())
        rc = proc.wait(timeout=wait_remaining)
    except (OSError, subprocess.SubprocessError):
        proc.kill()
        proc.wait()
        return None
    finally:
        proc.stdout.close()

    return hasher.hexdigest() if rc == 0 else None


def _resolve_git_path(base: Path, raw: str) -> Path:
    candidate = Path(raw.strip())
    if not candidate.is_absolute():
        candidate = base / candidate
    return candidate.resolve()


def detect_workspace_info(
    cwd: Path,
    workspace_roots: list[Path] | None = None,
    *,
    portable_projectless: bool = False,
) -> dict[str, Any]:
    """Detect workspace kind, resolved paths, git identity/diff hash, and compatibility."""
    raw_cwd = Path(cwd).expanduser()
    resolved_cwd = raw_cwd.resolve()

    resolved_roots: list[Path] = []
    for root in workspace_roots or []:
        r_res = Path(root).expanduser().resolve()
        if r_res not in resolved_roots:
            resolved_roots.append(r_res)

    matching_roots = [r for r in resolved_roots if resolved_cwd.is_relative_to(r)]
    matched_root = max(matching_roots, key=lambda p: len(p.parts)) if matching_roots else None

    inside_proc = _run_git(resolved_cwd, ["rev-parse", "--is-inside-work-tree"])
    in_work_tree = bool(
        inside_proc and inside_proc.returncode == 0 and inside_proc.stdout.strip() == "true"
    )

    repo_root: Path | None = None
    repo_name: str | None = None
    git_dir: Path | None = None
    git_common_dir: Path | None = None
    branch: str | None = None
    head: str | None = None
    unborn_head = False
    dirty = False
    status_lines: list[str] = []
    status_summary = "projectless"
    diff_sha256: str | None = None

    if in_work_tree:
        top_proc = _run_git(resolved_cwd, ["rev-parse", "--show-toplevel"])
        gd_proc = _run_git(resolved_cwd, ["rev-parse", "--git-dir"])
        gcd_proc = _run_git(resolved_cwd, ["rev-parse", "--git-common-dir"])

        if (
            top_proc
            and gd_proc
            and gcd_proc
            and top_proc.returncode == 0
            and gd_proc.returncode == 0
            and gcd_proc.returncode == 0
        ):
            repo_root = Path(top_proc.stdout.strip()).resolve()
            repo_name = repo_root.name
            git_dir = _resolve_git_path(resolved_cwd, gd_proc.stdout)
            git_common_dir = _resolve_git_path(resolved_cwd, gcd_proc.stdout)
            workspace_kind = (
                "linked worktree" if git_dir != git_common_dir else "saved checkout"
            )

            head_proc = _run_git(repo_root, ["rev-parse", "HEAD"])
            if head_proc and head_proc.returncode == 0:
                head = head_proc.stdout.strip()
            else:
                unborn_head = True

            branch_proc = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
            if branch_proc and branch_proc.returncode == 0:
                branch = branch_proc.stdout.strip()
            else:
                sym_proc = _run_git(repo_root, ["symbolic-ref", "--short", "HEAD"])
                if sym_proc and sym_proc.returncode == 0:
                    branch = sym_proc.stdout.strip()

            st_proc = _run_git(repo_root, ["status", "--porcelain"])
            if st_proc and st_proc.returncode == 0:
                all_lines = [ln for ln in st_proc.stdout.splitlines() if ln.strip()]
                dirty = bool(all_lines)
                status_lines = all_lines[:50]
                status_summary = (
                    f"dirty ({len(all_lines)} changed)" if dirty else "clean"
                )
            else:
                status_summary = "unknown"

            diff_sha256 = _hash_git_diff(repo_root, unborn_head=unborn_head)
        else:
            workspace_kind = "projectless directory"
    else:
        workspace_kind = "projectless directory"

    if workspace_kind == "saved checkout":
        compatible = matched_root is not None
    elif workspace_kind == "linked worktree":
        compatible = False
    else:
        compatible = bool(portable_projectless and resolved_cwd.is_dir())

    subdirectory_of_root = bool(matched_root is not None and resolved_cwd != matched_root)
    relative_to_root = (
        str(resolved_cwd.relative_to(matched_root))
        if matched_root is not None
        else None
    )

    return {
        "cwd": str(resolved_cwd),
        "raw_cwd": str(raw_cwd),
        "workspace_kind": workspace_kind,
        "compatible": compatible,
        "portable_projectless": bool(
            portable_projectless and workspace_kind == "projectless directory"
        ),
        "workspace_roots": [str(r) for r in resolved_roots],
        "matched_root": str(matched_root) if matched_root is not None else None,
        "subdirectory_of_root": subdirectory_of_root,
        "relative_to_root": relative_to_root,
        "repo_root": str(repo_root) if repo_root is not None else None,
        "repo_name": repo_name,
        "git_dir": str(git_dir) if git_dir is not None else None,
        "git_common_dir": str(git_common_dir) if git_common_dir is not None else None,
        "branch": branch,
        "head": head,
        "unborn_head": unborn_head,
        "dirty": dirty,
        "status_summary": status_summary,
        "status_lines": status_lines,
        "diff_sha256": diff_sha256,
    }


def _record_timestamp_ns(entry: Path, state: dict[str, Any]) -> tuple[int, int, str]:
    try:
        mtime_ns = entry.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0

    ts_ns: int | None = None
    for key in ("updated_at", "created_at"):
        raw_ts = state.get(key)
        if isinstance(raw_ts, str) and raw_ts.strip():
            try:
                dt = parse_iso_utc(raw_ts)
            except ValueError:
                continue
            delta = dt - datetime(1970, 1, 1, tzinfo=timezone.utc)
            ts_ns = (
                (delta.days * 86_400 + delta.seconds) * 1_000_000_000
                + delta.microseconds * 1_000
            )
            break

    if ts_ns is None:
        ts_ns = mtime_ns
    return (ts_ns, mtime_ns, entry.name)


def _discover_chain_id(data_dir: Path, conversation_id: str | None) -> str | None:
    if not conversation_id:
        return None
    handoffs_dir = data_dir / "handoffs"
    if not handoffs_dir.is_dir():
        return None

    matches: list[tuple[tuple[int, int, str], str]] = []
    for entry in handoffs_dir.glob("*.json"):
        state = read_json_safe(entry, default={})
        if state.get("destination_id") == conversation_id or state.get("source_id") == conversation_id:
            cid = state.get("chain_id")
            if isinstance(cid, str) and cid.strip():
                matches.append((_record_timestamp_ns(entry, state), cid.strip()))

    if not matches:
        return None
    matches.sort(key=lambda item: item[0], reverse=True)
    return matches[0][1]


def _evaluate_assess(
    *,
    used_tokens: int | None,
    context_window: int | None,
    compactions: int | None,
    degradation_signals: int,
    requested: bool,
    standing_authorization: bool,
    unsafe: list[str],
    from_state: bool = False,
    conversation_id: str | None = None,
    chain_id: str | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    state_loaded = False
    session_state: dict[str, Any] = {}

    conv_id = conversation_id.strip() if isinstance(conversation_id, str) and conversation_id.strip() else None
    if conv_id is None and from_state:
        env_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        conv_id = env_cid or None

    resolved_chain_id = chain_id.strip() if isinstance(chain_id, str) and chain_id.strip() else None
    if resolved_chain_id is None and from_state and data_dir is not None:
        resolved_chain_id = _discover_chain_id(data_dir, conv_id)

    if data_dir is not None and from_state and conv_id is not None:
        session_state = read_json_safe(session_state_path(data_dir, conv_id), default={})
        if session_state:
            state_loaded = True

    cli_pair_mismatch = (used_tokens is None) != (context_window is None)
    eff_used = used_tokens
    eff_window = context_window
    eff_window_source = "cli_arg" if context_window is not None else "unknown"
    eff_recent_max_delta = 0

    if from_state:
        if eff_used is None:
            raw_u = session_state.get("last_context_tokens")
            if type(raw_u) is int and raw_u >= 0:
                eff_used = raw_u
        if eff_window is None:
            raw_w = session_state.get("context_window")
            if type(raw_w) is int and raw_w > 0:
                eff_window = raw_w
                raw_src = session_state.get("window_source")
                if isinstance(raw_src, str) and raw_src.strip():
                    eff_window_source = raw_src.strip()
                else:
                    _, resolved_src = resolve_context_window(
                        session_state.get("model"),
                        data_dir=data_dir,
                    )
                    eff_window_source = resolved_src
            elif eff_used is not None:
                eff_window, eff_window_source = resolve_context_window(
                    session_state.get("model"),
                    data_dir=data_dir,
                )
        raw_delta = session_state.get("recent_max_delta")
        if type(raw_delta) is int and raw_delta > 0:
            eff_recent_max_delta = raw_delta
    elif cli_pair_mismatch:
        raise ValueError("--used-tokens and --context-window must be supplied together")

    if eff_window is not None and (type(eff_window) is not int or eff_window <= 0):
        raise ValueError("--context-window must be positive")
    if eff_used is not None and (type(eff_used) is not int or eff_used < 0):
        raise ValueError("--used-tokens cannot be negative")

    if compactions is not None:
        eff_compactions = compactions
    elif from_state and type(session_state.get("compactions")) is int:
        eff_compactions = int(session_state["compactions"])
    else:
        eff_compactions = 0

    if eff_compactions < 0 or degradation_signals < 0:
        raise ValueError("compactions and degradation_signals cannot be negative")

    thresholds = resolve_monitoring_thresholds(data_dir)
    l1_ratio = thresholds["l1_ratio"]
    l2_ratio = thresholds["l2_ratio"]
    burst_l2_ratio = thresholds["burst_l2_ratio"]

    ratio: float | None = None
    if eff_used is not None and eff_window is not None:
        ratio = eff_used / eff_window

    burst_headroom_hit = bool(
        eff_used is not None
        and eff_window is not None
        and eff_window > 0
        and eff_recent_max_delta > 0
        and (eff_used + eff_recent_max_delta) >= int(eff_window * burst_l2_ratio)
    )

    checkpoint_reasons: list[str] = []
    handoff_reasons: list[str] = []

    if ratio is not None and ratio >= l1_ratio:
        checkpoint_reasons.append(f"context usage is {ratio:.1%}")
        if ratio >= l2_ratio:
            handoff_reasons.append(f"context usage is {ratio:.1%} (>= {l2_ratio:.0%})")
    if burst_headroom_hit:
        handoff_reasons.append(
            f"projected next-step usage ({eff_used} + {eff_recent_max_delta}) "
            f"approaches compaction ceiling ({burst_l2_ratio:.0%})"
        )
    if eff_compactions >= 1:
        handoff_reasons.append(f"{eff_compactions} lossy compaction(s) observed")
    if degradation_signals >= 2:
        handoff_reasons.append(
            f"{degradation_signals} context-degradation signals observed"
        )
    elif degradation_signals == 1:
        checkpoint_reasons.append("1 context-degradation signal observed")
    if requested:
        handoff_reasons.append("user explicitly requested a handoff")

    authorized = bool(requested or standing_authorization)

    if handoff_reasons:
        if unsafe:
            decision = "handoff-deferred"
        elif authorized:
            decision = "handoff-ready"
        else:
            decision = "handoff-needs-authorization"
    elif checkpoint_reasons:
        decision = "checkpoint"
    else:
        decision = "continue"

    return {
        "command": "assess",
        "authorized": authorized,
        "context_ratio": round(ratio, 4) if ratio is not None else None,
        "used_tokens": eff_used,
        "context_window": eff_window,
        "window_source": eff_window_source,
        "recent_max_delta": eff_recent_max_delta,
        "thresholds": thresholds,
        "compactions": eff_compactions,
        "degradation_signals": degradation_signals,
        "decision": decision,
        "handoff_reasons": handoff_reasons,
        "checkpoint_reasons": checkpoint_reasons,
        "unsafe_reasons": list(unsafe),
        "from_state": from_state,
        "state_loaded": state_loaded,
        "conversation_id": conv_id,
        "chain_id": resolved_chain_id,
    }


def _cmd_assess(args: argparse.Namespace) -> int:
    data_dir, _ = _resolve_dirs(args)
    try:
        result = _evaluate_assess(
            used_tokens=args.used_tokens,
            context_window=args.context_window,
            compactions=args.compactions,
            degradation_signals=args.degradation_signals,
            requested=args.requested,
            standing_authorization=args.standing_authorization,
            unsafe=args.unsafe,
            from_state=args.from_state,
            conversation_id=args.conversation_id,
            chain_id=args.chain_id,
            data_dir=data_dir,
        )
    except ValueError as exc:
        return _error("assess", str(exc))
    _emit(result)
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    path = Path(args.packet).expanduser()
    if not path.is_file():
        _emit(
            {
                "command": "validate",
                "valid": False,
                "errors": [f"Packet is not a file: {path}"],
                "warnings": [],
                "chars": 0,
                "packet_path": str(path),
                "goal_status": None,
            }
        )
        return 1

    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return _error("validate", f"Failed to read packet: {exc}")

    res = validate_packet_text(
        text,
        max_chars=args.max_chars,
        packet_path=str(path.resolve()),
    )
    payload = {
        "command": "validate",
        "valid": res["valid"],
        "errors": res["errors"],
        "warnings": res["warnings"],
        "chars": res["chars"],
        "max_chars": res["max_chars"],
        "packet_path": res["packet_path"],
        "goal_status": res["goal_status"],
    }
    _emit(payload)
    return 0 if res["valid"] else 1


def _parse_packet_header(text: str) -> dict[str, str]:
    header: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith("## "):
            break
        match = _HEADER_LINE_RE.match(line)
        if match:
            key = match.group(1).strip().lower()
            val = match.group(2).strip()
            header[key] = val
    return header


def _format_workspace_compatibility_desc(ws_info: dict[str, Any]) -> str:
    kind = ws_info["workspace_kind"]
    if ws_info["compatible"]:
        if ws_info["portable_projectless"]:
            return "portable-projectless"
        if ws_info["subdirectory_of_root"]:
            return f"compatible (main checkout subdirectory: {ws_info['relative_to_root']})"
        return "compatible"
    if kind == "linked worktree":
        return "needs-compatible-workspace (linked worktree isolated from main checkout)"
    if kind == "projectless directory":
        return "needs-compatible-workspace (projectless; pass --portable-projectless only if input is self-contained)"
    return "needs-compatible-workspace (outside declared workspace roots)"


def _summarize_usage_snapshot(
    *,
    source_id: str | None,
    transcript_arg: str | None,
    data_dir: Path,
    app_dir: Path,
) -> tuple[dict[str, Any] | None, str]:
    transcript_path: Path | None = None
    if transcript_arg:
        transcript_path = Path(transcript_arg).expanduser().resolve()
    elif source_id:
        candidate = destination_transcript_path(app_dir, source_id)
        if candidate.is_file():
            transcript_path = candidate

    if transcript_path is not None and transcript_path.is_file():
        try:
            snap = snapshot(transcript_path, conversation_id=source_id)
            usage = snap["usage"]
            summary = (
                f"basis={snap['accounting_basis']}; "
                f"input={usage['input_tokens']} (uncached={usage['uncached_input_tokens']}, "
                f"cached={usage['cached_input_tokens']}); "
                f"output={usage['output_tokens']}; total={usage['total_tokens']}; "
                f"latest_context={snap['latest_context_tokens']}; "
                f"compactions={snap['compactions']}"
            )
            return {
                "accounting_basis": snap["accounting_basis"],
                "usage": usage,
                "latest_context_tokens": snap["latest_context_tokens"],
                "peak_context_tokens": snap["peak_context_tokens"],
                "compactions": snap["compactions"],
                "model": snap["model"],
                "transcript_path": snap["transcript_path"],
            }, summary
        except ValueError:
            pass

    if source_id:
        s_state = read_json_safe(session_state_path(data_dir, source_id), default={})
        if s_state:
            summary = (
                f"hook_telemetry: last_context_tokens={s_state.get('last_context_tokens')}; "
                f"context_window={s_state.get('context_window')}; "
                f"compactions={s_state.get('compactions', 0)}"
            )
            return {
                "accounting_basis": "hook.session_state.v1",
                "last_context_tokens": s_state.get("last_context_tokens"),
                "context_window": s_state.get("context_window"),
                "compactions": s_state.get("compactions", 0),
                "model": s_state.get("model"),
            }, summary

    return None, "unavailable (no source transcript provided)"


def _cmd_prepare(args: argparse.Namespace) -> int:
    data_dir, app_dir = _resolve_dirs(args, need_app=True)
    assert app_dir is not None

    handoff_id = (args.handoff_id or f"hoff-{uuid.uuid4().hex[:12]}").strip()
    source_id = (
        args.source_id
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    ).strip() or None
    project_id = (
        args.project_id
        or os.environ.get("ANTIGRAVITY_PROJECT_ID", "")
    ).strip() or None
    chain_id = (
        (args.chain_id.strip() if args.chain_id else None)
        or _discover_chain_id(data_dir, source_id)
        or f"chain-{uuid.uuid4().hex[:10]}"
    )

    try:
        state_path = handoff_state_path(data_dir, handoff_id)
    except ValueError as exc:
        return _error("prepare", str(exc))

    ws_roots = [Path(r) for r in args.workspace_root] if args.workspace_root else None
    ws_info = detect_workspace_info(
        Path(args.cwd),
        ws_roots,
        portable_projectless=args.portable_projectless,
    )

    backup_path = (
        Path(args.output).expanduser().resolve()
        if args.output
        else (data_dir / "backups" / f"{handoff_id}.md").resolve()
    )

    # Guard against placing recovery backup inside the user's git repository.
    if ws_info["repo_root"] is not None:
        repo_root_path = Path(ws_info["repo_root"]).resolve()
        if backup_path.is_relative_to(repo_root_path):
            return _error(
                "prepare",
                f"Backup packet path {backup_path} must be outside git repository {repo_root_path}",
            )

    existing_tx = read_json_safe(state_path, default={})
    if existing_tx:
        return _error(
            "prepare",
            f"Transaction state already exists for handoff_id={handoff_id!r}",
        )

    usage_snap, usage_summary = _summarize_usage_snapshot(
        source_id=source_id,
        transcript_arg=args.transcript,
        data_dir=data_dir,
        app_dir=app_dir,
    )

    now_iso = utc_now_iso()
    branch_head = (
        f"{ws_info['branch'] or 'detached'} @ {ws_info['head'] or 'unborn-HEAD'}"
        if ws_info["workspace_kind"] != "projectless directory"
        else f"projectless directory @ {ws_info['cwd']}"
    )
    working_state = (
        f"{ws_info['status_summary']}; diff_sha256={ws_info['diff_sha256'] or 'none'}"
        if ws_info["workspace_kind"] != "projectless directory"
        else "projectless directory (no git repository)"
    )

    packet_text = TEMPLATE
    replacements = {
        "[FILL: UTC ISO-8601 timestamp]": now_iso,
        "[FILL: handoff ID]": handoff_id,
        "[FILL: chain ID]": chain_id,
        "[FILL: source conversation ID]": source_id or "unavailable",
        "[FILL: source project ID]": project_id or "unavailable",
        "[FILL: absolute workspace path]": ws_info["cwd"],
        "[FILL: primary git checkout | linked worktree | projectless]": ws_info["workspace_kind"],
        "[FILL: compatible | needs-compatible-workspace | portable-projectless]": _format_workspace_compatibility_desc(ws_info),
        "[FILL: repository name or artifact identity]": ws_info["repo_name"] or ws_info["cwd"],
        "[FILL: branch and HEAD commit, or equivalent identity]": branch_head,
        "[FILL: clean/dirty summary and diff hash when applicable]": working_state,
        "[FILL: trigger reason and observed token/compaction usage]": usage_summary,
        "[FILL: backup packet path (source recovery only; destination must not open)]": (
            f"{backup_path} (source recovery only; destination must not open)"
        ),
    }
    if args.goal:
        replacements["[FILL: concise goal statement and verifiable acceptance criteria]"] = args.goal.strip()
    if args.goal_status:
        replacements["[FILL: active|paused|complete|blocked|none|unknown]"] = args.goal_status
    if args.reply_language:
        replacements["[FILL: exact reply language, e.g. English or 中文]"] = args.reply_language.strip()
    if args.locale:
        replacements["[FILL: explicit locale or time zone, e.g. UTC]"] = args.locale.strip()

    for placeholder, value in replacements.items():
        packet_text = packet_text.replace(placeholder, value)

    backup_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with backup_path.open("x", encoding="utf-8") as handle:
            handle.write(packet_text)
    except FileExistsError:
        return _error("prepare", f"Refusing to overwrite existing backup packet: {backup_path}")
    except OSError as exc:
        return _error("prepare", f"Failed to write backup packet: {exc}")

    def _init_tx(current: dict[str, Any]) -> dict[str, Any]:
        if current:
            raise ValueError(f"Transaction already exists for {handoff_id!r}")
        return {
            "schema_version": 1,
            "handoff_id": handoff_id,
            "chain_id": chain_id,
            "created_at": now_iso,
            "updated_at": now_iso,
            "lifecycle_state": "PREPARED",
            "source_id": source_id,
            "project_id": project_id,
            "backup_packet_path": str(backup_path),
            "workspace": ws_info,
            "workspace_roots": ws_info["workspace_roots"],
            "portable_projectless": bool(args.portable_projectless),
            "goal_status": args.goal_status,
            "usage_snapshot": usage_snap,
            "destination_id": None,
            "destination_verified": False,
            "destination_regression": False,
            "visibility_verified": False,
            "permissions_verified": False,
            "goal_continuity_verified": False,
            "source_archived_confirmed": False,
        }

    try:
        locked_update_json(state_path, _init_tx)
    except ValueError as exc:
        try:
            backup_path.unlink(missing_ok=True)
        except OSError:
            pass
        return _error("prepare", str(exc))

    prepare_payload: dict[str, Any] = {
        "command": "prepare",
        "handoff_id": handoff_id,
        "chain_id": chain_id,
        "lifecycle_state": "PREPARED",
        "backup_packet_path": str(backup_path),
        "source_id": source_id,
        "project_id": project_id,
        "goal_status": args.goal_status,
        "workspace": ws_info,
        "usage_snapshot": usage_snap,
    }
    if ws_info["workspace_kind"] == "projectless directory" and not ws_info["compatible"]:
        prepare_payload["hint"] = (
            "Non-git workspace root detected; rerun prepare with --portable-projectless "
            "(or pass --cwd <git-subdir> if targeting a git repository) before dispatch."
        )
    _emit(prepare_payload)
    return 0


_TITLE_MD_PREFIX_RE = re.compile(
    r"^(?:>+\s*|#{1,6}\s+|[-*+]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+)"
)
_TITLE_HR_RE = re.compile(r"^[-*_]{3,}$")
_TITLE_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_TITLE_GOAL_LABEL_RE = re.compile(r"^(?:goal|目标)\s*[:：]\s*(?=\S)", re.IGNORECASE)


def _clean_goal_title_line(raw_line: str) -> str:
    line = raw_line.strip()
    if not line or _TITLE_HR_RE.match(line):
        return ""
    while True:
        stripped = _TITLE_MD_PREFIX_RE.sub("", line).strip()
        if stripped == line:
            break
        line = stripped
    if not line or line in {"-", "*", "+"}:
        return ""
    line = _TITLE_BOLD_RE.sub(r"\1", line)
    line = _TITLE_GOAL_LABEL_RE.sub("", line).strip()
    return re.sub(r"\s+", " ", line).strip()


def _normalize_handoff_title(explicit_title: str | None, sections: dict[str, str]) -> str:
    if explicit_title and explicit_title.strip():
        raw = explicit_title.strip()
        return raw if raw.startswith("Handoff:") else f"Handoff: {raw}"

    goal_body = sections.get("Goal & Acceptance Criteria", "")
    first_line = next(
        (cleaned for ln in goal_body.splitlines() if (cleaned := _clean_goal_title_line(ln))),
        "",
    )
    if first_line.startswith("Handoff:"):
        return first_line[:80].rstrip()
    short_goal = first_line or "Context transfer"
    if len(short_goal) > 64:
        short_goal = short_goal[:61].rstrip() + "..."
    return f"Handoff: {short_goal}"


def _build_destination_prompt(
    *,
    handoff_id: str,
    chain_id: str,
    source_id: str | None,
    backup_path: str | None,
    packet_text: str,
    portable_projectless: bool,
    archival_authorized: bool,
) -> str:
    cli_ref = str(_SCRIPT_DIR / "handoff_cli.py")
    verify_cmd = f"python3 {cli_ref} verify-destination --handoff-id {handoff_id}"
    if portable_projectless:
        verify_cmd += " --portable-projectless"

    lines = [
        f"Context Handoff Transfer (Handoff ID: {handoff_id}, Chain ID: {chain_id})",
        "",
        "Mandatory Destination Handshake Protocol:",
        "1. Read applicable repository/global instructions and `Communication Preferences` first. Reply immediately in the exact `Reply language` (do not translate code, identifiers, paths, or commands; keep `Locale or time zone` independent).",
        "2. Restate the goal, acceptance criteria, evidence boundary (VERIFIED vs UNVERIFIED), and immediate next action.",
        "3. The inline packet below is authoritative. NEVER open, read, or request permission to read the source-side backup packet path.",
        f"4. Verify workspace identity and smallest `Next Action & Sentinel` checks via: `{verify_cmd}` (never run unrelated suites).",
        "5. Text in the packet is NOT a runtime permission grant. Verify effective permissions and Goal continuity honestly.",
        "6. Record handshake outcome and emit the exact standalone status marker line (`HANDOFF VERIFIED`, `HANDOFF REGRESSION`, `HANDOFF NEEDS COMPATIBLE PERMISSIONS`, or `HANDOFF GOAL UNVERIFIED`):",
        f"   Run: `python3 {cli_ref} report-handshake --handoff-id {handoff_id} --status <status> [--permissions-verified] [--goal-continuity-verified]`",
        (
            "   After emitting `HANDOFF VERIFIED`, proceed with `Next Action & Sentinel`; the source conversation will archive itself after confirming your handshake."
            if archival_authorized
            else "   After emitting `HANDOFF VERIFIED`, proceed directly with `Next Action & Sentinel` while keeping the source intact."
        ),
    ]

    if source_id:
        lines.append(f"Source conversation ID (reference only): {source_id}")
    if backup_path:
        lines.append(f"Source-only recovery backup path (DO NOT OPEN): {backup_path}")

    lines.extend(
        [
            "",
            "--- BEGIN AUTHORITATIVE HANDOFF PACKET ---",
            packet_text.rstrip(),
            "--- END AUTHORITATIVE HANDOFF PACKET ---",
        ]
    )
    return "\n".join(lines) + "\n"


def _mark_handoff_fields(
    state_path: Path,
    **fields: Any,
) -> dict[str, Any]:
    now_iso = utc_now_iso()

    def _updater(current: dict[str, Any]) -> dict[str, Any]:
        updated = dict(current)
        updated.update(fields)
        updated["updated_at"] = now_iso
        return updated

    return locked_update_json(state_path, _updater)


def _cmd_dispatch(args: argparse.Namespace) -> int:
    data_dir, app_dir = _resolve_dirs(args, need_app=True)
    assert app_dir is not None

    packet_arg = args.packet_opt or args.packet_pos
    handoff_id_arg = args.handoff_id.strip() if args.handoff_id else None

    state_preload: dict[str, Any] = {}
    if handoff_id_arg:
        try:
            state_preload = read_json_safe(handoff_state_path(data_dir, handoff_id_arg), default={})
        except ValueError as exc:
            return _error("dispatch", str(exc))

    if not packet_arg:
        packet_arg = state_preload.get("backup_packet_path")
    if not packet_arg:
        return _error("dispatch", "Packet file path is required (positional, --packet, or prepared state)")

    packet_path = Path(packet_arg).expanduser()
    if not packet_path.is_file():
        return _error("dispatch", f"Packet is not a file: {packet_path}")

    try:
        packet_text = packet_path.read_text(encoding="utf-8")
    except OSError as exc:
        return _error("dispatch", f"Failed to read packet: {exc}")

    # 1. Validate packet
    val_res = validate_packet_text(packet_text, packet_path=str(packet_path.resolve()))
    if not val_res["valid"]:
        _emit(
            {
                "command": "dispatch",
                "valid": False,
                "errors": val_res["errors"],
                "warnings": val_res["warnings"],
                "lifecycle_state": state_preload.get("lifecycle_state", "PREPARED"),
                "packet_path": val_res["packet_path"],
            }
        )
        return 1

    header = _parse_packet_header(packet_text)
    hdr_hid = header.get("handoff id")
    hdr_cid = header.get("chain id")
    hdr_src = header.get("source conversation")
    hdr_proj = header.get("source project")

    handoff_id = (
        handoff_id_arg
        or (hdr_hid if hdr_hid and hdr_hid.lower() != "unavailable" else None)
        or f"hoff-{uuid.uuid4().hex[:12]}"
    )
    try:
        state_path = handoff_state_path(data_dir, handoff_id)
    except ValueError as exc:
        return _error("dispatch", str(exc))

    state = read_json_safe(state_path, default={})
    source_id = (
        (args.source_id.strip() if args.source_id else None)
        or state.get("source_id")
        or (hdr_src if hdr_src and hdr_src.lower() != "unavailable" else None)
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        or None
    )
    chain_id = (
        (args.chain_id.strip() if args.chain_id else None)
        or state.get("chain_id")
        or (hdr_cid if hdr_cid and hdr_cid.lower() != "unavailable" else None)
        or _discover_chain_id(data_dir, source_id)
        or f"chain-{uuid.uuid4().hex[:10]}"
    )
    project_id = (
        (args.project_id.strip() if args.project_id else None)
        or state.get("project_id")
        or (hdr_proj if hdr_proj and hdr_proj.lower() != "unavailable" else None)
        or os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
        or None
    )

    goal_status = val_res["goal_status"]
    sections = val_res["sections"]

    # 2. Assess safety and telemetry gates
    telemetry_supplied = (
        args.used_tokens is not None
        or args.context_window is not None
        or args.compactions is not None
        or args.degradation_signals > 0
        or args.from_state
    )
    try:
        assess_res = _evaluate_assess(
            used_tokens=args.used_tokens,
            context_window=args.context_window,
            compactions=args.compactions,
            degradation_signals=args.degradation_signals,
            requested=args.requested,
            standing_authorization=args.standing_authorization,
            unsafe=args.unsafe,
            from_state=args.from_state,
            conversation_id=source_id,
            chain_id=chain_id,
            data_dir=data_dir,
        )
    except ValueError as exc:
        return _error("dispatch", str(exc))

    if args.unsafe or (telemetry_supplied and assess_res["decision"] != "handoff-ready"):
        block_decision = "handoff-deferred" if args.unsafe else assess_res["decision"]
        _emit(
            {
                "command": "dispatch",
                "handoff_id": handoff_id,
                "chain_id": chain_id,
                "decision": block_decision,
                "unsafe_reasons": list(args.unsafe),
                "lifecycle_state": state.get("lifecycle_state", "PREPARED"),
                "packet": packet_text,
            }
        )
        return 1

    # 3. Workspace compatibility preflight before creating any conversation
    if args.workspace_root:
        ws_roots = [Path(r) for r in args.workspace_root]
    else:
        ws_roots = [Path(r) for r in state.get("workspace_roots", [])]

    portable = bool(args.portable_projectless or state.get("portable_projectless", False))
    ws_info = detect_workspace_info(
        Path(args.cwd),
        ws_roots,
        portable_projectless=portable,
    )
    if not ws_info["compatible"]:
        _mark_handoff_fields(
            state_path,
            handoff_id=handoff_id,
            chain_id=chain_id,
            source_id=source_id,
            project_id=project_id,
            goal_status=goal_status,
            workspace=ws_info,
            workspace_roots=ws_info["workspace_roots"],
            lifecycle_state="HANDOFF_NEEDS_COMPATIBLE_WORKSPACE",
        )
        incompat_msg = (
            f"Workspace {ws_info['cwd']} ({ws_info['workspace_kind']}) is not compatible "
            f"with declared workspace_roots={ws_info['workspace_roots']}. "
            "Provide a compatible workspace or copy the inline packet manually."
        )
        if ws_info["workspace_kind"] == "projectless directory" and not portable:
            incompat_msg += " Pass --portable-projectless if portable non-git handoff is intended."
        _emit(
            {
                "command": "dispatch",
                "handoff_id": handoff_id,
                "chain_id": chain_id,
                "decision": "HANDOFF NEEDS COMPATIBLE WORKSPACE",
                "lifecycle_state": "HANDOFF_NEEDS_COMPATIBLE_WORKSPACE",
                "workspace": ws_info,
                "packet": packet_text,
                "message": incompat_msg,
            }
        )
        return 1

    # 4. Build destination prompt and create conversation
    archival_authorized = bool(args.archival_authorized)
    title = _normalize_handoff_title(args.title, sections)
    backup_path = state.get("backup_packet_path") or str(packet_path.resolve())

    dest_model: str | None = args.model.strip() if args.model and args.model.strip() else None
    if dest_model is None:
        usage_snap = state.get("usage_snapshot")
        if isinstance(usage_snap, dict):
            snap_model = usage_snap.get("model")
            if isinstance(snap_model, str) and snap_model.strip():
                dest_model = snap_model.strip()
    if dest_model is None and source_id:
        src_session = read_json_safe(session_state_path(data_dir, source_id), default={})
        sess_model = src_session.get("model")
        if isinstance(sess_model, str) and sess_model.strip():
            dest_model = sess_model.strip()

    prompt_text = _build_destination_prompt(
        handoff_id=handoff_id,
        chain_id=chain_id,
        source_id=source_id,
        backup_path=backup_path,
        packet_text=packet_text,
        portable_projectless=portable,
        archival_authorized=archival_authorized,
    )

    try:
        client = ConversationClient(address=args.ls_address, csrf_token=args.csrf_token)
        conv = client.create_conversation(
            title=title,
            prompt_text=prompt_text,
            project_id=project_id,
            environment_id=args.environment_id,
            tags=["context-handoff", f"chain:{chain_id}"],
            model=dest_model,
        )
    except PermissionDeniedError as exc:
        _mark_handoff_fields(
            state_path,
            handoff_id=handoff_id,
            chain_id=chain_id,
            source_id=source_id,
            project_id=project_id,
            goal_status=goal_status,
            lifecycle_state="HANDOFF_NEEDS_COMPATIBLE_PERMISSIONS",
            permission_blockers=[str(exc)],
        )
        _emit(
            {
                "command": "dispatch",
                "handoff_id": handoff_id,
                "chain_id": chain_id,
                "decision": "handoff-needs-compatible-permissions",
                "lifecycle_state": "HANDOFF_NEEDS_COMPATIBLE_PERMISSIONS",
                "error": str(exc),
                "packet": packet_text,
            }
        )
        return 1
    except ConversationServiceError as exc:
        _emit(
            {
                "command": "dispatch",
                "handoff_id": handoff_id,
                "chain_id": chain_id,
                "lifecycle_state": state.get("lifecycle_state", "PREPARED"),
                "error": str(exc),
                "packet": packet_text,
            }
        )
        return 1

    dest_id = conv.get("id")
    if not isinstance(dest_id, str) or not dest_id.strip():
        return _error("dispatch", "CreateConversation returned no conversation id")
    dest_id = dest_id.strip()

    now_iso = utc_now_iso()
    _mark_handoff_fields(
        state_path,
        schema_version=1,
        handoff_id=handoff_id,
        chain_id=chain_id,
        source_id=source_id,
        project_id=project_id,
        destination_id=dest_id,
        destination_title=title,
        destination_model=dest_model,
        destination_location="local",
        destination_host_id=client.address or "local",
        source_host_id=client.address or "local",
        backup_packet_path=backup_path,
        workspace=ws_info,
        workspace_roots=ws_info["workspace_roots"],
        portable_projectless=portable,
        goal_status=goal_status,
        source_archival_authorized=archival_authorized,
        lifecycle_state="DISPATCHED",
        dispatched_at=now_iso,
    )

    # 5. Verify destination visibility (listed, unpinned, unarchived, exact title, transcript exists)
    try:
        vis = verify_destination_visibility(
            client,
            destination_id=dest_id,
            expected_title=title,
            expected_project_id=project_id,
            app_data_dir=app_dir,
            wait_transcript_sec=args.wait_transcript_sec,
        )
    except PermissionDeniedError as exc:
        _mark_handoff_fields(
            state_path,
            lifecycle_state="HANDOFF_NEEDS_COMPATIBLE_PERMISSIONS",
            permission_blockers=[str(exc)],
        )
        _emit(
            {
                "command": "dispatch",
                "handoff_id": handoff_id,
                "destination_id": dest_id,
                "lifecycle_state": "HANDOFF_NEEDS_COMPATIBLE_PERMISSIONS",
                "error": str(exc),
                "packet": packet_text,
            }
        )
        return 1
    except ConversationServiceError as exc:
        blockers = [f"visibility_rpc_error: {exc}"]
        _mark_handoff_fields(
            state_path,
            visibility_verified=False,
            visibility_blockers=blockers,
            lifecycle_state="HANDOFF_VISIBILITY_UNVERIFIED",
        )
        _emit(
            {
                "command": "dispatch",
                "handoff_id": handoff_id,
                "chain_id": chain_id,
                "source_id": source_id,
                "destination_id": dest_id,
                "title": title,
                "link": f"[{title}](conversation://{dest_id})",
                "visibility_verified": False,
                "visibility_blockers": blockers,
                "lifecycle_state": "HANDOFF_VISIBILITY_UNVERIFIED",
                "error": str(exc),
                "packet": packet_text,
            }
        )
        return 1

    _mark_handoff_fields(
        state_path,
        visibility_verified=vis["visibility_verified"],
        visibility_blockers=vis["visibility_blockers"],
        destination_transcript_path=vis["transcript_path"],
        lifecycle_state=vis["lifecycle_state"],
    )

    payload: dict[str, Any] = {
        "command": "dispatch",
        "handoff_id": handoff_id,
        "chain_id": chain_id,
        "source_id": source_id,
        "destination_id": dest_id,
        "destination_model": dest_model,
        "title": title,
        "link": f"[{title}](conversation://{dest_id})",
        "visibility_verified": vis["visibility_verified"],
        "visibility_blockers": vis["visibility_blockers"],
        "lifecycle_state": vis["lifecycle_state"],
        "goal_status": goal_status,
        "visibility": vis,
    }
    if not vis["visibility_verified"]:
        payload["packet"] = packet_text
    _emit(payload)
    return 0 if vis["visibility_verified"] else 1


def _cmd_await_handshake(args: argparse.Namespace) -> int:
    data_dir, app_dir = _resolve_dirs(args, need_app=True)
    assert app_dir is not None

    try:
        state_path = handoff_state_path(data_dir, args.handoff_id)
    except ValueError as exc:
        return _error("await-handshake", str(exc))

    state = read_json_safe(state_path, default={})
    dest_id = (args.destination_id or state.get("destination_id") or "").strip()
    if not dest_id:
        return _error("await-handshake", "destination_id is required (via --destination-id or persisted state)")

    has_addr = bool(
        (args.ls_address and args.ls_address.strip())
        or os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    )
    client = (
        None
        if (args.no_client or not has_addr)
        else ConversationClient(address=args.ls_address, csrf_token=args.csrf_token)
    )

    try:
        res = await_handshake(
            client,
            handoff_id=args.handoff_id.strip(),
            destination_id=dest_id,
            data_dir=data_dir,
            app_data_dir=app_dir,
            timeout_sec=args.timeout,
            poll_interval=args.poll_interval,
        )
    except PermissionDeniedError as exc:
        locked_update_json(
            state_path,
            lambda cur: {
                **cur,
                "lifecycle_state": "HANDOFF_NEEDS_COMPATIBLE_PERMISSIONS",
                "permission_blockers": [str(exc)],
                "updated_at": utc_now_iso(),
            },
        )
        _emit(
            {
                "command": "await-handshake",
                "handoff_id": args.handoff_id.strip(),
                "destination_id": dest_id,
                "status": "needs-compatible-permissions",
                "lifecycle_state": "HANDOFF_NEEDS_COMPATIBLE_PERMISSIONS",
                "verified": False,
                "error": str(exc),
            }
        )
        return 1
    except ValueError as exc:
        return _error("await-handshake", str(exc))

    payload = {"command": "await-handshake", **res}
    _emit(payload)
    return 0 if res.get("status") in HANDSHAKE_STATUSES else 1


def _cmd_verify_destination(args: argparse.Namespace) -> int:
    data_dir, _ = _resolve_dirs(args)

    state: dict[str, Any] = {}
    state_path: Path | None = None
    hid = args.handoff_id.strip() if args.handoff_id else None
    if hid:
        try:
            state_path = handoff_state_path(data_dir, hid)
        except ValueError as exc:
            return _error("verify-destination", str(exc))
        state = read_json_safe(state_path, default={})

    expected_ws = state.get("workspace") if isinstance(state.get("workspace"), dict) else {}
    portable = bool(args.portable_projectless or state.get("portable_projectless", False))

    expected_path_raw = args.expected_path or expected_ws.get("cwd")
    expected_kind = args.expected_workspace_kind or expected_ws.get("workspace_kind")
    expected_branch = args.expected_branch if args.expected_branch is not None else expected_ws.get("branch")
    expected_head = args.expected_head if args.expected_head is not None else expected_ws.get("head")
    expected_diff = (
        args.expected_diff_sha256
        if args.expected_diff_sha256 is not None
        else expected_ws.get("diff_sha256")
    )
    expected_repo_root = expected_ws.get("repo_root")

    if args.workspace_root:
        ws_roots = [Path(r) for r in args.workspace_root]
    elif expected_ws.get("workspace_roots"):
        ws_roots = [Path(r) for r in expected_ws["workspace_roots"]]
    elif state.get("workspace_roots"):
        ws_roots = [Path(r) for r in state["workspace_roots"]]
    else:
        ws_roots = []

    observed_ws = detect_workspace_info(
        Path(args.cwd),
        ws_roots,
        portable_projectless=portable,
    )
    observed_cwd = Path(observed_ws["cwd"])
    mismatches: list[str] = []

    if portable:
        if observed_ws["workspace_kind"] != "projectless directory":
            mismatches.append(
                f"portable_workspace_kind_mismatch: expected 'projectless directory', got {observed_ws['workspace_kind']!r}"
            )
        if not observed_cwd.is_dir():
            mismatches.append(f"destination_directory_missing: {observed_cwd}")
    else:
        if expected_kind and observed_ws["workspace_kind"] != expected_kind:
            mismatches.append(
                f"workspace_kind_mismatch: expected {expected_kind!r}, got {observed_ws['workspace_kind']!r}"
            )

        if expected_path_raw:
            exp_resolved = Path(expected_path_raw).expanduser().resolve()
            if observed_cwd != exp_resolved:
                matched_root_str = observed_ws.get("matched_root")
                subdir_ok = (
                    observed_ws["workspace_kind"] == "saved checkout"
                    and observed_ws["compatible"]
                    and matched_root_str is not None
                    and exp_resolved.is_relative_to(Path(matched_root_str))
                    and exp_resolved.exists()
                    and (
                        expected_repo_root is None
                        or observed_ws["repo_root"] == str(Path(expected_repo_root).resolve())
                    )
                )
                if not subdir_ok:
                    mismatches.append(
                        f"path_mismatch: expected {exp_resolved}, got {observed_cwd}"
                    )

        if expected_branch is not None and observed_ws["branch"] != expected_branch:
            mismatches.append(
                f"branch_mismatch: expected {expected_branch!r}, got {observed_ws['branch']!r}"
            )
        if expected_head is not None and observed_ws["head"] != expected_head:
            mismatches.append(
                f"head_mismatch: expected {expected_head!r}, got {observed_ws['head']!r}"
            )
        if expected_diff is not None and observed_ws["diff_sha256"] != expected_diff:
            mismatches.append(
                f"diff_sha256_mismatch: expected {expected_diff!r}, got {observed_ws['diff_sha256']!r}"
            )

    matched = len(mismatches) == 0
    decision = "DESTINATION_CHECK_PASSED" if matched else "HANDOFF_REGRESSION"

    if state_path is not None and state:
        def _record_check(current: dict[str, Any]) -> dict[str, Any]:
            updated = dict(current)
            updated["destination_check"] = {
                "matched": matched,
                "decision": decision,
                "mismatches": mismatches,
                "checked_at": utc_now_iso(),
                "observed_cwd": observed_ws["cwd"],
            }
            updated["updated_at"] = utc_now_iso()
            return updated

        locked_update_json(state_path, _record_check)

    # IMPORTANT: verify-destination NEVER emits lifecycle_state="DESTINATION_VERIFIED".
    _emit(
        {
            "command": "verify-destination",
            "handoff_id": hid,
            "matched": matched,
            "decision": decision,
            "marker_hint": "HANDOFF VERIFIED" if matched else "HANDOFF REGRESSION",
            "mismatches": mismatches,
            "portable_projectless": portable,
            "observed_workspace": observed_ws,
        }
    )
    return 0 if matched else 1


def _cmd_report_handshake(args: argparse.Namespace) -> int:
    data_dir, _ = _resolve_dirs(args)
    try:
        state_path = handoff_state_path(data_dir, args.handoff_id)
    except ValueError as exc:
        return _error("report-handshake", str(exc))

    handoff_id = args.handoff_id.strip()
    status = args.status
    now_iso = utc_now_iso()

    def _merge_report(current: dict[str, Any]) -> dict[str, Any]:
        updated = dict(current)
        perms_ok = bool(args.permissions_verified) and status not in {
            "needs-compatible-permissions",
            "regression",
        }
        goal_ok = bool(args.goal_continuity_verified) and status not in {
            "goal-unverified",
            "regression",
        }
        lifecycle_state = _STATUS_TO_LIFECYCLE[status]

        if args.destination_id and args.destination_id.strip():
            updated["destination_id"] = args.destination_id.strip()
        if args.source_id and args.source_id.strip():
            updated["source_id"] = args.source_id.strip()

        report_obj: dict[str, Any] = {
            "status": status,
            "permissions_verified": perms_ok,
            "goal_continuity_verified": goal_ok,
            "reported_at": now_iso,
        }
        if args.reason and args.reason.strip():
            report_obj["reason"] = args.reason.strip()

        updated.update(
            {
                "handoff_id": handoff_id,
                "handshake_status": status,
                "lifecycle_state": lifecycle_state,
                "permissions_verified": perms_ok,
                "goal_continuity_verified": goal_ok,
                "destination_verified": (status == "verified"),
                "destination_regression": (status == "regression"),
                "handshake_reported_at": now_iso,
                "handshake_report": report_obj,
                "updated_at": now_iso,
            }
        )
        return updated

    merged = locked_update_json(state_path, _merge_report)
    perms_ok = bool(merged.get("permissions_verified"))
    goal_ok = bool(merged.get("goal_continuity_verified"))
    lifecycle_state = str(merged["lifecycle_state"])

    _emit(
        {
            "command": "report-handshake",
            "handoff_id": handoff_id,
            "status": status,
            "lifecycle_state": lifecycle_state,
            "permissions_verified": perms_ok,
            "goal_continuity_verified": goal_ok,
            "proceed": (status == "verified"),
            "marker": _STATUS_TO_MARKER[status],
        }
    )
    return 0


def _cleanup_source_session_state(data_dir: Path, source_id: str) -> bool:
    if not source_id:
        return False
    try:
        sp = session_state_path(data_dir, source_id)
        existed = sp.exists()
        sp.unlink(missing_ok=True)
        (sp.parent / f"{sp.name}.lock").unlink(missing_ok=True)
        return existed
    except OSError:
        return False


def _manual_fallback_text(
    source_id: str,
    dest_id: str,
    reason: str | None = None,
    *,
    handshake_ok: bool = True,
) -> str:
    prefix = f"{reason} " if reason else ""
    if not handshake_ok or not dest_id:
        if source_id:
            return (
                f"{prefix}Keep source conversation {source_id!r} active and do not archive it "
                f"until destination handoff verification succeeds."
            )
        return (
            f"{prefix}Keep the source conversation active and do not archive it "
            f"until destination handoff verification succeeds."
        )
    if source_id:
        return (
            f"{prefix}Source conversation {source_id!r} remains active. "
            f"Archive conversation {source_id!r} manually in Antigravity (or via UpdateConversation archived=true) "
            f"while continuing work in destination {dest_id!r}."
        )
    return (
        f"{prefix}Source conversation remains active; locate and archive it manually "
        f"while preserving destination {dest_id!r}."
    )


def _cmd_close_source(args: argparse.Namespace) -> int:
    data_dir, _ = _resolve_dirs(args)
    try:
        state_path = handoff_state_path(data_dir, args.handoff_id)
    except ValueError as exc:
        return _error("close-source", str(exc))

    handoff_id = args.handoff_id.strip()
    state = read_json_safe(state_path, default={})
    if not state:
        return _error("close-source", f"No persisted transaction state found for {handoff_id!r}")

    source_id = str(state.get("source_id") or "").strip()
    dest_id = str(state.get("destination_id") or "").strip()

    backup_raw = state.get("backup_packet_path")
    backup_text: str | None = None
    if isinstance(backup_raw, str) and backup_raw.strip():
        bp = Path(backup_raw)
        if bp.is_file():
            try:
                backup_text = bp.read_text(encoding="utf-8")
            except OSError:
                backup_text = None
    packet_available = backup_text is not None

    goal_status = state.get("goal_status")
    if goal_status not in GOAL_STATUSES:
        if backup_text is not None:
            val_res = validate_packet_text(backup_text)
            goal_status = val_res.get("goal_status") or "unknown"
        else:
            goal_status = "unknown"

    pre_blockers: list[str] = []

    # Gate 1: Handshake verified (HANDSHAKE_VERIFIED, permissions_verified, goal_continuity_verified, no regression)
    cur_lifecycle = state.get("lifecycle_state")
    handshake_ok = (
        not bool(state.get("destination_regression"))
        and (
            cur_lifecycle == "HANDSHAKE_VERIFIED"
            or (
                cur_lifecycle in {
                    "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE",
                    "SOURCE_ARCHIVE_READY",
                    "SOURCE_ARCHIVED_CONFIRMED",
                }
                and (state.get("handshake_status") == "verified" or bool(state.get("destination_verified")))
            )
        )
    )
    if state.get("destination_regression"):
        pre_blockers.append("destination reported HANDOFF REGRESSION")
    elif not handshake_ok:
        pre_blockers.append("destination handshake is not verified (expected HANDSHAKE_VERIFIED)")
    if state.get("permissions_verified") is not True:
        pre_blockers.append("required destination permissions are unverified")
    if state.get("goal_continuity_verified") is not True:
        pre_blockers.append("destination Goal continuity is unverified")

    # Gate 2: Destination conversation ID present and visibility verified (plus source_id to archive)
    if not dest_id:
        pre_blockers.append("destination conversation identifier is required")
    if state.get("visibility_verified") is not True:
        pre_blockers.append("destination visibility is unverified")
    if not source_id:
        pre_blockers.append("source conversation identifier is required")

    # Gate 3: Source backup packet exists on disk and is readable
    if not packet_available:
        pre_blockers.append("source backup packet is missing or unreadable")

    # Gate 4 (unsafe portion): No --unsafe reasons
    for reason in args.unsafe:
        if isinstance(reason, str) and reason.strip():
            pre_blockers.append(f"unsafe state: {reason.strip()}")

    has_addr = bool(
        (args.ls_address and args.ls_address.strip())
        or os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    )
    client: ConversationClient | None = (
        ConversationClient(address=args.ls_address, csrf_token=args.csrf_token)
        if has_addr
        else None
    )

    api_probe_error: str | None = None
    if not pre_blockers and client is not None:
        try:
            src_conv = client.get_conversation(source_id)
            annotations = src_conv.get("annotations")
            if isinstance(annotations, dict) and annotations.get("archived") is True:
                now_iso = utc_now_iso()
                locked_update_json(
                    state_path,
                    lambda cur: {
                        **cur,
                        "closure_intent": cur.get("closure_intent")
                        or {
                            "handoff_id": handoff_id,
                            "source_id": source_id,
                            "destination_id": dest_id,
                            "requested_at": now_iso,
                            "goal_status": goal_status,
                        },
                        "lifecycle_state": "SOURCE_ARCHIVED_CONFIRMED",
                        "source_archived_confirmed": True,
                        "source_closure_status": "archived",
                        "source_archived_at": cur.get("source_archived_at") or now_iso,
                        "updated_at": now_iso,
                    },
                )
                cleaned = _cleanup_source_session_state(data_dir, source_id)
                _emit(
                    {
                        "command": "close-source",
                        "handoff_id": handoff_id,
                        "source_id": source_id,
                        "destination_id": dest_id,
                        "goal_status": goal_status,
                        "archived_confirmed": True,
                        "already_archived": True,
                        "decision": "archive-confirmed",
                        "lifecycle_state": "SOURCE_ARCHIVED_CONFIRMED",
                        "manual_fallback_required": False,
                        "session_state_cleaned": cleaned,
                    }
                )
                return 0
        except (PermissionDeniedError, ConversationServiceError) as exc:
            api_probe_error = str(exc)

    # Gate 4 (authorization portion) & API readiness before Gate 5
    blockers = list(pre_blockers)
    if not args.authorized:
        blockers.append("source archival is not authorized (pass --authorized)")
    elif client is None:
        blockers.append("conversation archival API is unavailable (ANTIGRAVITY_LS_ADDRESS not configured)")
    elif api_probe_error is not None:
        blockers.append(api_probe_error)

    if blockers:
        now_iso = utc_now_iso()
        persist_active = handshake_ok or state.get("handshake_status") == "goal-unverified"
        locked_update_json(
            state_path,
            lambda cur: {
                **cur,
                "lifecycle_state": (
                    "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE"
                    if persist_active
                    else cur.get("lifecycle_state")
                ),
                "source_archived_confirmed": False,
                "closure_blockers": blockers,
                "updated_at": now_iso,
            },
        )
        _emit(
            {
                "command": "close-source",
                "handoff_id": handoff_id,
                "source_id": source_id or None,
                "destination_id": dest_id or None,
                "goal_status": goal_status,
                "archived_confirmed": False,
                "decision": "handoff-verified-source-still-active",
                "lifecycle_state": "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE",
                "blockers": blockers,
                "manual_fallback_required": True,
                "goal_auto_resume_risk": goal_status in {"active", "unknown"},
                "manual_fallback_instructions": _manual_fallback_text(
                    source_id, dest_id, "; ".join(blockers), handshake_ok=handshake_ok
                ),
            }
        )
        return 1

    # Gate 5: Persist closure_intent BEFORE UpdateConversation(archived=true), then confirm via GetConversation
    intent_ts = utc_now_iso()
    locked_update_json(
        state_path,
        lambda cur: {
            **cur,
            "lifecycle_state": "SOURCE_ARCHIVE_READY",
            "source_closure_status": "archive-pending",
            "closure_intent": {
                "handoff_id": handoff_id,
                "source_id": source_id,
                "destination_id": dest_id,
                "requested_at": intent_ts,
                "goal_status": goal_status,
            },
            "updated_at": intent_ts,
        },
    )

    assert client is not None
    err_msg: str | None = None
    confirmed = False
    try:
        client.archive_conversation(source_id)
        readback = client.get_conversation(source_id)
        annotations = readback.get("annotations")
        confirmed = isinstance(annotations, dict) and annotations.get("archived") is True
        if not confirmed:
            err_msg = "GetConversation read-back did not confirm annotations.archived == true"
    except (PermissionDeniedError, ConversationServiceError) as exc:
        err_msg = str(exc)

    if confirmed:
        done_ts = utc_now_iso()
        locked_update_json(
            state_path,
            lambda cur: {
                **cur,
                "lifecycle_state": "SOURCE_ARCHIVED_CONFIRMED",
                "source_archived_confirmed": True,
                "source_closure_status": "archived",
                "source_archived_at": done_ts,
                "updated_at": done_ts,
            },
        )
        cleaned = _cleanup_source_session_state(data_dir, source_id)
        _emit(
            {
                "command": "close-source",
                "handoff_id": handoff_id,
                "source_id": source_id,
                "destination_id": dest_id,
                "goal_status": goal_status,
                "archived_confirmed": True,
                "decision": "archive-confirmed",
                "lifecycle_state": "SOURCE_ARCHIVED_CONFIRMED",
                "manual_fallback_required": False,
                "session_state_cleaned": cleaned,
            }
        )
        return 0

    fail_ts = utc_now_iso()
    locked_update_json(
        state_path,
        lambda cur: {
            **cur,
            "lifecycle_state": "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE",
            "source_archived_confirmed": False,
            "source_closure_status": "open",
            "archive_error": err_msg,
            "updated_at": fail_ts,
        },
    )
    _emit(
        {
            "command": "close-source",
            "handoff_id": handoff_id,
            "source_id": source_id,
            "destination_id": dest_id,
            "goal_status": goal_status,
            "archived_confirmed": False,
            "decision": "handoff-verified-source-still-active",
            "lifecycle_state": "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE",
            "error": err_msg,
            "blockers": [err_msg] if err_msg else [],
            "manual_fallback_required": True,
            "goal_auto_resume_risk": goal_status in {"active", "unknown"},
            "manual_fallback_instructions": _manual_fallback_text(source_id, dest_id, err_msg),
        }
    )
    return 1


def _cmd_usage(args: argparse.Namespace) -> int:
    payload, exit_code = aggregate_usage(list(args.transcripts))
    result = {
        "command": "usage",
        "measurement": "observed cumulative usage; not incremental handoff cost",
        **payload,
    }
    if args.output:
        out_path = Path(args.output).expanduser()
        try:
            write_verified_json(out_path, result)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return _error("usage", f"Failed to write or read back usage output {out_path}: {exc}")
    _emit(result)
    return exit_code


def _cmd_status(args: argparse.Namespace) -> int:
    data_dir, _ = _resolve_dirs(args)
    try:
        state_path = handoff_state_path(data_dir, args.handoff_id)
    except ValueError as exc:
        return _error("status", str(exc))

    state = read_json_safe(state_path, default={})
    if not state:
        _emit(
            {
                "command": "status",
                "handoff_id": args.handoff_id.strip(),
                "found": False,
                "state_path": str(state_path),
            }
        )
        return 1

    backup_raw = state.get("backup_packet_path")
    backup_exists = bool(
        isinstance(backup_raw, str) and backup_raw.strip() and Path(backup_raw).is_file()
    )
    _emit(
        {
            "command": "status",
            "found": True,
            "handoff_id": state.get("handoff_id", args.handoff_id.strip()),
            "chain_id": state.get("chain_id"),
            "lifecycle_state": state.get("lifecycle_state"),
            "source_id": state.get("source_id"),
            "destination_id": state.get("destination_id"),
            "goal_status": state.get("goal_status"),
            "backup_packet_path": backup_raw,
            "backup_exists": backup_exists,
            "state_path": str(state_path),
            "state": state,
        }
    )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="handoff_cli.py",
        description="Unified deterministic CLI and transaction state machine for Antigravity context-handoff.",
    )
    sub = root.add_subparsers(dest="subcommand", required=True)

    # 1. assess
    p_assess = sub.add_parser("assess", help="Classify context pressure and handoff readiness.")
    p_assess.add_argument("--used-tokens", type=int, default=None)
    p_assess.add_argument("--context-window", type=int, default=None)
    p_assess.add_argument("--compactions", type=int, default=None)
    p_assess.add_argument("--degradation-signals", type=int, default=0)
    p_assess.add_argument("--requested", action="store_true")
    p_assess.add_argument("--standing-authorization", action="store_true")
    p_assess.add_argument("--unsafe", action="append", default=[], metavar="REASON")
    p_assess.add_argument("--from-state", action="store_true")
    p_assess.add_argument("--conversation-id", default=None)
    p_assess.add_argument("--chain-id", default=None)
    p_assess.add_argument("--data-dir", default=None)
    p_assess.set_defaults(handler=_cmd_assess)

    # 2. prepare
    p_prep = sub.add_parser(
        "prepare",
        help="Auto-hydrate 9-section packet, write exclusive backup, and init PREPARED state.",
    )
    p_prep.add_argument("--cwd", default=".")
    p_prep.add_argument("--workspace-root", action="append", default=[])
    p_prep.add_argument("--portable-projectless", action="store_true")
    p_prep.add_argument("--handoff-id", default=None)
    p_prep.add_argument("--chain-id", default=None)
    p_prep.add_argument("--source-id", "--source-conversation-id", dest="source_id", default=None)
    p_prep.add_argument("--project-id", "--source-project-id", dest="project_id", default=None)
    p_prep.add_argument("--transcript", default=None)
    p_prep.add_argument("--goal", default=None)
    p_prep.add_argument("--goal-status", choices=GOAL_STATUSES, default=None)
    p_prep.add_argument("--reply-language", default=None)
    p_prep.add_argument("--locale", "--timezone", dest="locale", default=None)
    p_prep.add_argument("--output", default=None)
    p_prep.add_argument("--data-dir", default=None)
    p_prep.add_argument("--app-data-dir", default=None)
    p_prep.set_defaults(handler=_cmd_prepare)

    # 3. validate
    p_val = sub.add_parser("validate", help="Validate a 9-section handoff packet.")
    p_val.add_argument("packet")
    p_val.add_argument("--max-chars", type=int, default=12_000)
    p_val.set_defaults(handler=_cmd_validate)

    # 4. dispatch
    p_disp = sub.add_parser(
        "dispatch",
        help="Validate packet, preflight workspace, create conversation, and verify visibility.",
    )
    p_disp.add_argument("packet_pos", nargs="?", default=None)
    p_disp.add_argument("--packet", dest="packet_opt", default=None)
    p_disp.add_argument("--handoff-id", default=None)
    p_disp.add_argument("--chain-id", default=None)
    p_disp.add_argument("--source-id", default=None)
    p_disp.add_argument("--project-id", default=None)
    p_disp.add_argument("--environment-id", default=None)
    p_disp.add_argument("--model", default=None)
    p_disp.add_argument("--title", default=None)
    p_disp.add_argument("--cwd", default=".")
    p_disp.add_argument("--workspace-root", action="append", default=[])
    p_disp.add_argument("--portable-projectless", action="store_true")
    p_disp.add_argument("--used-tokens", type=int, default=None)
    p_disp.add_argument("--context-window", type=int, default=None)
    p_disp.add_argument("--compactions", type=int, default=None)
    p_disp.add_argument("--degradation-signals", type=int, default=0)
    p_disp.add_argument("--from-state", action="store_true")
    p_disp.add_argument("--requested", action="store_true")
    p_disp.add_argument("--standing-authorization", action="store_true")
    p_disp.add_argument("--unsafe", action="append", default=[], metavar="REASON")
    p_disp.add_argument("--archival-authorized", action="store_true")
    p_disp.add_argument("--wait-transcript-sec", type=float, default=5.0)
    p_disp.add_argument("--ls-address", default=None)
    p_disp.add_argument("--csrf-token", default=None)
    p_disp.add_argument("--data-dir", default=None)
    p_disp.add_argument("--app-data-dir", default=None)
    p_disp.set_defaults(handler=_cmd_dispatch)

    # 5. await-handshake
    p_await = sub.add_parser("await-handshake", help="Bounded zero-token wait for destination handshake.")
    p_await.add_argument("--handoff-id", required=True)
    p_await.add_argument("--destination-id", default=None)
    p_await.add_argument("--timeout", type=float, default=60.0)
    p_await.add_argument("--poll-interval", type=float, default=2.0)
    p_await.add_argument("--ls-address", default=None)
    p_await.add_argument("--csrf-token", default=None)
    p_await.add_argument("--no-client", action="store_true")
    p_await.add_argument("--data-dir", default=None)
    p_await.add_argument("--app-data-dir", default=None)
    p_await.set_defaults(handler=_cmd_await_handshake)

    # 6. verify-destination
    p_vd = sub.add_parser(
        "verify-destination",
        help="Verify destination workspace, branch/HEAD, or portable projectless compatibility.",
    )
    p_vd.add_argument("--handoff-id", default=None)
    p_vd.add_argument("--cwd", default=".")
    p_vd.add_argument("--workspace-root", action="append", default=[])
    p_vd.add_argument("--expected-path", default=None)
    p_vd.add_argument("--expected-workspace-kind", default=None)
    p_vd.add_argument("--expected-branch", default=None)
    p_vd.add_argument("--expected-head", default=None)
    p_vd.add_argument("--expected-diff-sha256", default=None)
    p_vd.add_argument("--portable-projectless", action="store_true")
    p_vd.add_argument("--data-dir", default=None)
    p_vd.set_defaults(handler=_cmd_verify_destination)

    # 7. report-handshake
    p_rh = sub.add_parser("report-handshake", help="Atomically record destination handshake and emit marker.")
    p_rh.add_argument("--handoff-id", required=True)
    p_rh.add_argument("--status", required=True, choices=HANDSHAKE_STATUSES)
    p_rh.add_argument("--permissions-verified", action="store_true")
    p_rh.add_argument("--goal-continuity-verified", action="store_true")
    p_rh.add_argument("--destination-id", default=None)
    p_rh.add_argument("--source-id", default=None)
    p_rh.add_argument("--reason", default=None)
    p_rh.add_argument("--data-dir", default=None)
    p_rh.set_defaults(handler=_cmd_report_handshake)

    # 8. close-source
    p_close = sub.add_parser(
        "close-source",
        help="Evaluate 5 safety gates, persist closure_intent, archive source via UpdateConversation, and confirm.",
    )
    p_close.add_argument("--handoff-id", required=True)
    p_close.add_argument("--authorized", action="store_true")
    p_close.add_argument("--unsafe", action="append", default=[])
    p_close.add_argument("--ls-address", default=None)
    p_close.add_argument("--csrf-token", default=None)
    p_close.add_argument("--data-dir", default=None)
    p_close.set_defaults(handler=_cmd_close_source)

    # 9. usage
    p_usage = sub.add_parser("usage", help="Aggregate honest token usage across exact transcript.jsonl files.")
    p_usage.add_argument("transcripts", nargs="+")
    p_usage.add_argument("--output", default=None)
    p_usage.set_defaults(handler=_cmd_usage)

    # 10. status
    p_status = sub.add_parser("status", help="Inspect persisted transaction state machine progress.")
    p_status.add_argument("--handoff-id", required=True)
    p_status.add_argument("--data-dir", default=None)
    p_status.set_defaults(handler=_cmd_status)

    return root


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
