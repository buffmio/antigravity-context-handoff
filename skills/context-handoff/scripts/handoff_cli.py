#!/usr/bin/env python3
"""Unified deterministic CLI for Antigravity-native context-handoff (v1.1.0)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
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
    conversation_transcript_path,
    verify_destination_visibility,
)
from handoff_core import (  # noqa: E402
    HANDSHAKE_STATUSES,
    HANDSHAKE_STATUS_TO_MARKER,
    handoff_state_path,
    is_burst_headroom_hit,
    is_usable_model_name,
    load_plugin_config,
    read_json_safe,
    resolve_app_data_dir,
    resolve_context_window,
    resolve_monitoring_thresholds,
    resolve_plugin_data_dir,
    safe_unlink_lock,
    session_state_path,
    sha256_text,
    utc_now_iso,
    validate_identifier,
    write_verified_json,
)
from handoff_evidence import aggregate_usage, snapshot  # noqa: E402
from handoff_packet import (  # noqa: E402
    build_destination_prompt,
    extract_source_archival,
    hydrate_packet_template,
    normalize_handoff_title,
    parse_packet_header,
    validate_packet_text,
    verify_packet_workspace_against_live,
)
from handoff_state import (  # noqa: E402
    acquire_archival_lease,
    acquire_dispatch_lease,
    can_allocate_destination,
    evaluate_closure_gates,
    init_prepared_state,
    record_archive_blocked,
    record_archived,
    record_blocked,
    record_dispatch_uncertain,
    record_dispatched,
    record_handshake,
    record_remote_archival_reconciliation,
    record_visibility,
    release_archival_lease,
    release_dispatch_lease,
)
from handoff_workspace import (  # noqa: E402
    compare_workspace,
    detect_workspace_info,
    format_workspace_compatibility_desc,
)


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _error(command: str, message: str, *, code: int = 1, extra: dict[str, Any] | None = None) -> int:
    payload: dict[str, Any] = {"command": command, "error": message}
    if extra:
        payload.update(extra)
    print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
    return code


def _clean_opt(value: Any) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned and cleaned.lower() != "unavailable":
            return cleaned
    return None


def _clean_unsafe_reasons(raw: list[str] | None) -> list[str]:
    return [item.strip() for item in (raw or []) if isinstance(item, str) and item.strip()]


def _resolve_workspace_options(
    args: argparse.Namespace,
    fallback_ws: dict[str, Any],
    *,
    default_cwd: str = ".",
) -> tuple[Path, list[Path], bool, list[Path] | None]:
    ws_roots = (
        [Path(r) for r in args.workspace_root]
        if args.workspace_root
        else [Path(r) for r in fallback_ws.get("workspace_roots", [])]
    )
    portable = bool(args.portable_projectless or fallback_ws.get("portable_projectless", False))
    track_repos = (
        [Path(r) for r in args.track_repo]
        if args.track_repo
        else [
            Path(item["path"])
            for item in (fallback_ws.get("tracked_repos") or [])
            if isinstance(item, dict) and isinstance(item.get("path"), str)
        ]
    )
    cwd = Path(args.cwd or fallback_ws.get("cwd") or default_cwd)
    return cwd, ws_roots, portable, (track_repos or None)


def _check_header_and_archival_conflicts(
    *,
    args: argparse.Namespace,
    header: dict[str, str],
    sections: dict[str, str],
    effective_archival: bool,
    require_packet_archival_match: bool,
    persisted_state: dict[str, Any] | None = None,
) -> str | None:
    for cli_flag, cli_val, hdr_key, hdr_label, state_key in (
        ("--handoff-id", _clean_opt(getattr(args, "handoff_id", None)), "handoff id", "Handoff ID", "handoff_id"),
        ("--chain-id", _clean_opt(getattr(args, "chain_id", None)), "chain id", "Chain ID", "chain_id"),
        ("--source-id", _clean_opt(getattr(args, "source_id", None)), "source conversation", "Source conversation", "source_id"),
        ("--project-id", _clean_opt(getattr(args, "project_id", None)), "source project", "Source project", "project_id"),
    ):
        hdr_val = _clean_opt(header.get(hdr_key))
        state_val = _clean_opt(persisted_state.get(state_key)) if isinstance(persisted_state, dict) else None
        if cli_val and hdr_val and cli_val != hdr_val:
            return f"Explicit {cli_flag} {cli_val!r} conflicts with packet header {hdr_label} {hdr_val!r}"
        if state_val and cli_val and cli_val != state_val:
            return (
                f"Explicit {cli_flag} {cli_val!r} conflicts with persisted {state_key} {state_val!r}; "
                "create a new handoff_id and re-authorize"
            )
        if state_val and hdr_val and hdr_val != state_val:
            return (
                f"Packet header {hdr_label} {hdr_val!r} conflicts with persisted {state_key} {state_val!r}; "
                "create a new handoff_id and re-authorize"
            )
    file_archival = extract_source_archival(sections)
    if args.archival_authorized and file_archival == "not-authorized":
        return "Explicit --archival-authorized conflicts with packet Source archival: not-authorized"
    persisted_has_bound_source = bool(
        isinstance(persisted_state, dict)
        and _clean_opt(persisted_state.get("source_id")) is not None
    )
    if (
        isinstance(persisted_state, dict)
        and persisted_has_bound_source
        and persisted_state.get("archival_authorized") is True
        and file_archival == "not-authorized"
    ):
        return (
            "Persisted archival authorization conflicts with packet Source archival: not-authorized; "
            "create a new handoff_id or align archival authorization explicitly"
        )
    if require_packet_archival_match and file_archival == "authorized" and not effective_archival:
        return "Packet Source archival: authorized requires explicit --archival-authorized (or authorized prepared state)"
    return None


def _create_exclusive_managed_snapshot(
    data_dir: Path,
    handoff_id: str,
    text: str,
    ws_info: dict[str, Any],
) -> Path:
    """Create a private (0600) exclusive snapshot inside validated data_dir/backups without overwriting."""
    if data_dir.is_symlink():
        raise OSError(f"Refusing to write snapshot under symlink data_dir: {data_dir}")
    backups_dir = data_dir / "backups"
    if backups_dir.is_symlink():
        raise OSError(f"Refusing to write snapshot into symlink backups dir: {backups_dir}")
    backups_dir.mkdir(parents=True, exist_ok=True)
    if backups_dir.is_symlink() or not backups_dir.is_dir():
        raise OSError(f"Invalid managed backups directory: {backups_dir}")

    resolved_data = data_dir.resolve()
    resolved_backups = backups_dir.resolve()
    if not resolved_backups.is_relative_to(resolved_data):
        raise OSError(f"Managed backups directory escaped data_dir: {resolved_backups}")

    repo_err = _check_backup_outside_repos(resolved_backups / f"{handoff_id}.md", ws_info)
    if repo_err:
        raise ValueError(repo_err)

    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for attempt in range(16):
        name = f"{handoff_id}.md" if attempt == 0 else f"{handoff_id}-{uuid.uuid4().hex[:8]}.md"
        candidate = resolved_backups / name
        if os.path.lexists(str(candidate)):
            continue
        if str(candidate) in text:
            raise ValueError("Packet text must not leak the source-side backup packet path")
        try:
            fd = os.open(str(candidate), open_flags, 0o600)
        except FileExistsError:
            continue
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            return candidate
        except BaseException:
            candidate.unlink(missing_ok=True)
            raise
    raise OSError(f"Failed to allocate unique snapshot path for handoff_id={handoff_id!r}")


def _check_reserved_output_path(backup_path: Path, data_dir: Path) -> str | None:
    """Reject --output targets that collide with internal managed directories or metadata files."""
    name = backup_path.name
    if name == ".prune_cursor" or name.endswith(".lock") or (name.startswith(".") and name.endswith(".tmp")):
        return f"Output path {backup_path} collides with a reserved internal filename ({name!r})"
    try:
        res_data = data_dir.expanduser().resolve()
        res_out = backup_path.expanduser().resolve()
    except OSError:
        res_data = data_dir
        res_out = backup_path
    for internal_dir in ("handoffs", "sessions"):
        if res_out.is_relative_to(res_data / internal_dir):
            return f"Output path {backup_path} must not target internal directory {internal_dir}/"
    return None


def _check_backup_outside_repos(backup_path: Path, ws_info: dict[str, Any]) -> str | None:
    guarded_repo_roots: list[Path] = []
    if ws_info.get("repo_root") is not None:
        guarded_repo_roots.append(Path(ws_info["repo_root"]).expanduser().resolve())
    for tracked in ws_info.get("tracked_repos") or []:
        if (
            isinstance(tracked, dict)
            and isinstance(tracked.get("repo_root"), str)
            and tracked["repo_root"].strip()
        ):
            guarded_repo_roots.append(Path(tracked["repo_root"]).expanduser().resolve())
    for repo_root_path in guarded_repo_roots:
        if backup_path.is_relative_to(repo_root_path):
            return f"Backup packet path {backup_path} must be outside git repository {repo_root_path}"
    return None


def _resolve_confirm_cwd(ws_info: dict[str, Any]) -> str | None:
    ws_roots = ws_info.get("workspace_roots") or []
    cwd_str = ws_info.get("cwd")
    if not isinstance(cwd_str, str) or not cwd_str.strip():
        return None
    if ws_info.get("subdirectory_of_root"):
        return cwd_str
    if isinstance(ws_roots, list) and len(ws_roots) > 1:
        return cwd_str
    if isinstance(ws_roots, list) and len(ws_roots) == 1 and ws_roots[0] != cwd_str:
        return cwd_str
    return None


def _write_private_exclusive(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())


def _resolve_dirs(args: argparse.Namespace, *, need_app: bool = False) -> tuple[Path, Path | None]:
    raw_data_dir = getattr(args, "data_dir", None)
    data_dir = resolve_plugin_data_dir(raw_data_dir)
    if not need_app:
        return data_dir, None
    raw_app_dir = getattr(args, "app_data_dir", None)
    if (
        (not isinstance(raw_app_dir, str) or not raw_app_dir.strip())
        and not os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
        and isinstance(raw_data_dir, str)
        and raw_data_dir.strip()
        and data_dir.parent.name == "plugin_data"
    ):
        return data_dir, data_dir.parent.parent
    return data_dir, resolve_app_data_dir(raw_app_dir)


def _optional_client(args: argparse.Namespace, *, disabled: bool = False) -> ConversationClient | None:
    if disabled:
        return None
    ls_addr = getattr(args, "ls_address", None)
    csrf = getattr(args, "csrf_token", None)
    has_addr = bool(
        (isinstance(ls_addr, str) and ls_addr.strip())
        or os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    )
    return ConversationClient(address=ls_addr, csrf_token=csrf) if has_addr else None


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
    conv_id = _clean_opt(conversation_id)
    if conv_id is None and from_state:
        conv_id = _clean_opt(os.environ.get("ANTIGRAVITY_CONVERSATION_ID", ""))

    session_state = (
        read_json_safe(session_state_path(data_dir, conv_id), default={})
        if (data_dir is not None and from_state and conv_id is not None)
        else {}
    )
    cfg = load_plugin_config(data_dir)
    eff_used, eff_window = used_tokens, context_window
    eff_window_source = "cli_arg" if context_window is not None else "unknown"
    eff_recent_max_delta = 0
    assess_warnings: list[str] = []
    auto_signal_reasons: list[str] = []
    planner_steps: int | None = None

    if from_state:
        if not session_state:
            assess_warnings.append(
                "session_state_missing: hook telemetry not found for conversation_id"
            )
        if eff_used is None and type(session_state.get("last_context_tokens")) is int and session_state["last_context_tokens"] >= 0:
            eff_used = session_state["last_context_tokens"]
        if eff_window is None:
            live_w, live_src = resolve_context_window(session_state.get("model"), cfg=cfg)
            if live_w is not None:
                eff_window, eff_window_source = live_w, live_src
            else:
                raw_w = session_state.get("context_window")
                if type(raw_w) is int and raw_w > 0:
                    eff_window = raw_w
                    raw_src = session_state.get("window_source")
                    eff_window_source = (
                        raw_src.strip()
                        if isinstance(raw_src, str) and raw_src.strip()
                        else "unknown"
                    )
                elif session_state:
                    assess_warnings.append(
                        "context_window_unknown: model context window could not be resolved; ratio checks skipped"
                    )
        raw_delta = session_state.get("recent_max_delta")
        raw_eff_delta = session_state.get("effective_burst_delta")
        delta_candidates = [
            d for d in (raw_delta, raw_eff_delta) if type(d) is int and d > 0
        ]
        if delta_candidates:
            eff_recent_max_delta = max(delta_candidates)
        raw_auto = session_state.get("auto_signals")
        if isinstance(raw_auto, list):
            auto_signal_reasons = sorted(
                {s.strip() for s in raw_auto if isinstance(s, str) and s.strip()}
            )
        raw_psteps = session_state.get("planner_steps")
        if type(raw_psteps) is int and raw_psteps >= 0:
            planner_steps = raw_psteps
    elif (used_tokens is None) != (context_window is None):
        raise ValueError("--used-tokens and --context-window must be supplied together")

    if eff_window is not None and (type(eff_window) is not int or eff_window <= 0):
        raise ValueError("--context-window must be positive")
    if eff_used is not None and (type(eff_used) is not int or eff_used < 0):
        raise ValueError("--used-tokens cannot be negative")

    if compactions is not None:
        eff_compactions = compactions
    elif (
        from_state
        and type(session_state.get("compactions")) is int
        and session_state["compactions"] >= 0
    ):
        eff_compactions = int(session_state["compactions"])
    else:
        eff_compactions = 0

    if eff_compactions < 0 or degradation_signals < 0:
        raise ValueError("compactions and degradation_signals cannot be negative")

    thresholds = resolve_monitoring_thresholds(cfg=cfg)
    l1_ratio, l2_ratio, burst_l2_ratio = thresholds["l1_ratio"], thresholds["l2_ratio"], thresholds["burst_l2_ratio"]
    ratio: float | None = eff_used / eff_window if (eff_used is not None and eff_window is not None) else None

    auto_degradation_signals = len(auto_signal_reasons)
    effective_degradation_signals = max(degradation_signals, auto_degradation_signals)

    checkpoint_reasons: list[str] = []
    handoff_reasons: list[str] = []
    if ratio is not None and ratio >= l1_ratio:
        checkpoint_reasons.append(f"context usage is {ratio:.1%}")
        if ratio >= l2_ratio:
            handoff_reasons.append(f"context usage is {ratio:.1%} (>= {l2_ratio:.0%})")
    if is_burst_headroom_hit(eff_used, eff_window, eff_recent_max_delta, burst_l2_ratio):
        handoff_reasons.append(
            f"projected next-step usage ({eff_used} + {eff_recent_max_delta}) "
            f"approaches compaction ceiling ({burst_l2_ratio:.0%})"
        )
    if eff_compactions >= 1:
        handoff_reasons.append(f"{eff_compactions} lossy compaction(s) observed")
    if effective_degradation_signals >= 2:
        handoff_reasons.append(
            f"{effective_degradation_signals} context-degradation signals observed"
        )
    elif effective_degradation_signals == 1:
        checkpoint_reasons.append("1 context-degradation signal observed")
    if ratio is not None and ratio >= l1_ratio and effective_degradation_signals >= 1:
        handoff_reasons.append(
            f"L1 context usage ({ratio:.1%}) combined with {effective_degradation_signals} degradation signal(s)"
        )
    if requested:
        handoff_reasons.append("user explicitly requested a handoff")

    clean_unsafe = _clean_unsafe_reasons(unsafe)
    authorized = bool(requested or standing_authorization)
    if handoff_reasons:
        decision = "handoff-deferred" if clean_unsafe else ("handoff-ready" if authorized else "handoff-needs-authorization")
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
        "planner_steps": planner_steps,
        "thresholds": thresholds,
        "compactions": eff_compactions,
        "degradation_signals": effective_degradation_signals,
        "reported_degradation_signals": degradation_signals,
        "auto_degradation_signals": auto_degradation_signals,
        "auto_signal_reasons": auto_signal_reasons,
        "effective_degradation_signals": effective_degradation_signals,
        "decision": decision,
        "handoff_reasons": handoff_reasons,
        "checkpoint_reasons": checkpoint_reasons,
        "unsafe_reasons": clean_unsafe,
        "warnings": assess_warnings,
        "from_state": from_state,
        "state_loaded": bool(session_state),
        "conversation_id": conv_id,
        "chain_id": _clean_opt(chain_id),
    }


def _cmd_assess(args: argparse.Namespace) -> int:
    data_dir, _ = _resolve_dirs(args)
    try:
        result = _evaluate_assess(
            used_tokens=args.used_tokens, context_window=args.context_window,
            compactions=args.compactions, degradation_signals=args.degradation_signals,
            requested=args.requested, standing_authorization=args.standing_authorization,
            unsafe=args.unsafe, from_state=args.from_state,
            conversation_id=args.conversation_id, chain_id=args.chain_id, data_dir=data_dir,
        )
    except ValueError as exc:
        return _error("assess", str(exc))
    _emit(result)
    return 0


def _summarize_usage_snapshot(
    *, source_id: str | None, transcript_arg: str | None, data_dir: Path, app_dir: Path,
) -> tuple[dict[str, Any] | None, str]:
    transcript_path: Path | None = None
    if transcript_arg:
        transcript_path = Path(transcript_arg).expanduser().resolve()
    elif source_id:
        try:
            candidate = conversation_transcript_path(app_dir, source_id)
        except ValueError:
            candidate = None
        if candidate is not None and candidate.is_file():
            transcript_path = candidate

    if transcript_path is not None and transcript_path.is_file():
        try:
            snap = snapshot(transcript_path, conversation_id=source_id)
            usage = snap["usage"]
            summary = (
                f"basis={snap['accounting_basis']}; input={usage['input_tokens']} "
                f"(uncached={usage['uncached_input_tokens']}, cached={usage['cached_input_tokens']}); "
                f"output={usage['output_tokens']}; total={usage['total_tokens']}; "
                f"latest_context={snap['latest_context_tokens']}; compactions={snap['compactions']}"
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
        except (OSError, ValueError):
            pass

    if source_id:
        s_state = read_json_safe(session_state_path(data_dir, source_id), default={})
        if s_state:
            summary = (
                f"hook_telemetry: last_context_tokens={s_state.get('last_context_tokens')}; "
                f"context_window={s_state.get('context_window')}; compactions={s_state.get('compactions', 0)}"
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

    from_file_text: str | None = None
    file_header: dict[str, str] = {}
    file_sections: dict[str, str] | None = None
    if args.from_file:
        src_path = Path(args.from_file).expanduser()
        if not src_path.is_file():
            return _error("prepare", f"--from-file is not a file: {src_path}")
        try:
            from_file_text = src_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return _error("prepare", f"Failed to read --from-file: {exc}")
        val_res = validate_packet_text(
            from_file_text,
            max_chars=args.max_chars,
            packet_path=str(src_path.resolve()),
        )
        if not val_res["valid"]:
            _emit({"command": "prepare", "valid": False, "errors": val_res["errors"],
                   "warnings": val_res["warnings"], "packet_path": val_res["packet_path"]})
            return 1
        file_header = parse_packet_header(from_file_text)
        file_sections = val_res["sections"]
        conflict = _check_header_and_archival_conflicts(
            args=args,
            header=file_header,
            sections=file_sections,
            effective_archival=bool(args.archival_authorized),
            require_packet_archival_match=False,
        )
        if conflict:
            return _error("prepare", conflict)

    parent_handoff_id = _clean_opt(args.parent_handoff_id)
    parent_state: dict[str, Any] = {}
    if parent_handoff_id is not None:
        try:
            parent_handoff_id = validate_identifier(parent_handoff_id, "parent_handoff_id")
            parent_state = read_json_safe(handoff_state_path(data_dir, parent_handoff_id), default={})
        except ValueError as exc:
            return _error("prepare", str(exc))

    chain_hop = args.chain_hop
    if chain_hop is not None and (type(chain_hop) is not int or chain_hop <= 0):
        return _error("prepare", "--chain-hop must be a positive integer")
    if chain_hop is None and parent_handoff_id is not None:
        parent_hop = parent_state.get("chain_hop")
        chain_hop = (parent_hop + 1) if (type(parent_hop) is int and parent_hop >= 1) else 2

    handoff_id = _clean_opt(args.handoff_id) or _clean_opt(file_header.get("handoff id")) or f"hoff-{uuid.uuid4().hex[:12]}"
    explicit_source_id = _clean_opt(args.source_id)
    header_source_id = _clean_opt(file_header.get("source conversation"))
    env_source_id = _clean_opt(os.environ.get("ANTIGRAVITY_CONVERSATION_ID", ""))
    source_id = explicit_source_id or header_source_id or env_source_id
    project_id = _clean_opt(args.project_id) or _clean_opt(file_header.get("source project")) or _clean_opt(os.environ.get("ANTIGRAVITY_PROJECT_ID", ""))
    chain_id = (
        _clean_opt(args.chain_id)
        or _clean_opt(file_header.get("chain id"))
        or _clean_opt(parent_state.get("chain_id"))
        or f"chain-{uuid.uuid4().hex[:10]}"
    )

    try:
        state_path = handoff_state_path(data_dir, handoff_id)
        chain_id = validate_identifier(chain_id, "chain_id")
        if source_id is not None:
            source_id = validate_identifier(source_id, "source_id")
    except ValueError as exc:
        return _error("prepare", str(exc))

    archival_authorized = bool(args.archival_authorized)
    if archival_authorized and source_id is None:
        return _error(
            "prepare",
            "--archival-authorized requires a known --source-id (or ANTIGRAVITY_CONVERSATION_ID)",
        )
    if (
        archival_authorized
        and explicit_source_id is None
        and env_source_id is not None
        and source_id != env_source_id
    ):
        return _error(
            "prepare",
            f"Refusing implicit --archival-authorized for packet source {source_id!r} while "
            f"current conversation is {env_source_id!r}; pass explicit --source-id {source_id!r} to confirm",
        )

    ws_roots = [Path(r) for r in args.workspace_root] if args.workspace_root else None
    track_repos = [Path(r) for r in args.track_repo] if args.track_repo else None
    ws_info = detect_workspace_info(
        Path(args.cwd),
        ws_roots,
        portable_projectless=args.portable_projectless,
        track_repos=track_repos,
    )
    if file_sections is not None:
        ws_body_mismatches = verify_packet_workspace_against_live(
            file_sections,
            ws_info,
            portable=bool(args.portable_projectless),
        )
        if ws_body_mismatches:
            return _error(
                "prepare",
                f"Imported packet Workspace section does not match live workspace: "
                f"{'; '.join(ws_body_mismatches)}. Refresh Workspace fields before importing.",
                extra={"mismatches": ws_body_mismatches},
            )
    backup_path = Path(args.output).expanduser().resolve() if args.output else (data_dir / "backups" / f"{handoff_id}.md").resolve()

    if args.output:
        reserved_err = _check_reserved_output_path(backup_path, data_dir)
        if reserved_err:
            return _error("prepare", reserved_err)

    repo_guard_err = _check_backup_outside_repos(backup_path, ws_info)
    if repo_guard_err:
        return _error("prepare", repo_guard_err)

    if state_path.exists():
        return _error("prepare", f"Transaction state already exists for handoff_id={handoff_id!r}")

    usage_snap, usage_summary = _summarize_usage_snapshot(
        source_id=source_id, transcript_arg=args.transcript, data_dir=data_dir, app_dir=app_dir,
    )
    now_iso = utc_now_iso()
    packet_text = (
        from_file_text
        if from_file_text is not None
        else hydrate_packet_template(
            now_iso=now_iso, handoff_id=handoff_id, chain_id=chain_id,
            source_id=source_id, project_id=project_id, ws_info=ws_info,
            compatibility_desc=format_workspace_compatibility_desc(ws_info),
            usage_summary=usage_summary, archival_authorized=archival_authorized,
            goal=args.goal, reply_language=args.reply_language, locale=args.locale,
            parent_handoff_id=parent_handoff_id, chain_hop=chain_hop,
        )
    )

    try:
        _write_private_exclusive(backup_path, packet_text)
    except FileExistsError:
        return _error("prepare", f"Refusing to overwrite existing backup packet: {backup_path}")
    except OSError as exc:
        return _error("prepare", f"Failed to write backup packet: {exc}")

    try:
        init_prepared_state(
            state_path, handoff_id=handoff_id, chain_id=chain_id, source_id=source_id,
            project_id=project_id, backup_packet_path=str(backup_path),
            archival_authorized=archival_authorized, workspace=ws_info,
            usage_snapshot=usage_snap, created_at=now_iso,
            parent_handoff_id=parent_handoff_id, chain_hop=chain_hop,
        )
    except (ValueError, OSError) as exc:
        try:
            backup_path.unlink(missing_ok=True)
        except OSError:
            pass
        return _error("prepare", str(exc))

    payload: dict[str, Any] = {
        "command": "prepare", "handoff_id": handoff_id, "chain_id": chain_id,
        "lifecycle_state": "PREPARED", "backup_packet_path": str(backup_path),
        "source_id": source_id, "project_id": project_id,
        "archival_authorized": archival_authorized, "from_file": from_file_text is not None,
        "workspace": ws_info, "usage_snapshot": usage_snap,
    }
    if parent_handoff_id is not None:
        payload["parent_handoff_id"] = parent_handoff_id
    if chain_hop is not None:
        payload["chain_hop"] = chain_hop
    if ws_info["workspace_kind"] == "projectless directory" and not ws_info["compatible"]:
        payload["hint"] = (
            "Non-git workspace root detected; rerun prepare with --portable-projectless "
            "(or pass --cwd <git-subdir> if targeting a git repository) before dispatch."
        )
    _emit(payload)
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    path = Path(args.packet).expanduser()
    if not path.is_file():
        _emit({"command": "validate", "valid": False, "errors": [f"Packet is not a file: {path}"],
               "warnings": [], "chars": 0, "packet_path": str(path)})
        return 1
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return _error("validate", f"Failed to read packet: {exc}")

    res = validate_packet_text(text, max_chars=args.max_chars, packet_path=str(path.resolve()))
    _emit({
        "command": "validate", "valid": res["valid"], "errors": res["errors"],
        "warnings": res["warnings"], "chars": res["chars"],
        "estimated_tokens": res["estimated_tokens"],
        "max_chars": res["max_chars"], "packet_path": res["packet_path"],
    })
    return 0 if res["valid"] else 1


def _observe_and_persist_handshake(
    client: ConversationClient | None,
    *,
    handoff_id: str,
    destination_id: str,
    data_dir: Path,
    app_dir: Path,
    state_path: Path,
    timeout_sec: float,
    poll_interval: float,
) -> tuple[dict[str, Any], str | None]:
    res = await_handshake(
        client, handoff_id=handoff_id, destination_id=destination_id,
        data_dir=data_dir, app_data_dir=app_dir,
        timeout_sec=timeout_sec, poll_interval=poll_interval,
    )
    state = read_json_safe(state_path, default={}) if state_path.exists() else {}
    cur_lc = state.get("lifecycle_state") if isinstance(state, dict) else None
    dest_obj = state.get("destination") if isinstance(state.get("destination"), dict) else {}
    persisted_dest_id = _clean_opt(dest_obj.get("id"))
    has_persisted_dest = bool(
        state and cur_lc != "PREPARED" and persisted_dest_id == destination_id
    )

    if res["status"] == "verified" and not bool(res.get("permissions_verified")):
        pending_res = dict(res)
        pending_res["status"] = "pending-verification"
        pending_res["permissions_verified"] = False
        pending_res["reason"] = (
            res.get("reason")
            or "observed handshake marker text without confirmed destination permissions"
        )
        return pending_res, cur_lc

    if not has_persisted_dest:
        if state and res["status"] == "verified":
            pending_res = dict(res)
            pending_res["status"] = "pending-verification"
            pending_res["permissions_verified"] = False
            pending_res["reason"] = (
                "cannot verify handshake before a destination conversation is persisted"
            )
            return pending_res, cur_lc
        return res, cur_lc

    if res["status"] in HANDSHAKE_STATUSES and res["source"] != "persisted_state":
        persist_source = "transcript_confirm" if res["source"] == "confirm" else res["source"]
        updated = record_handshake(
            state_path,
            status=res["status"],
            permissions_verified=bool(res["permissions_verified"]),
            source=persist_source,
            mismatches=res.get("mismatches"),
            reason=res.get("reason"),
            expected_destination_id=destination_id,
            require_dispatched=True,
        )
        return res, updated["lifecycle_state"]
    return res, cur_lc


def _load_dispatch_packet(
    args: argparse.Namespace,
    data_dir: Path,
) -> tuple[Path, str, dict[str, Any], dict[str, Any]] | int:
    packet_arg = args.packet_opt or args.packet_pos
    handoff_id_arg = _clean_opt(args.handoff_id)

    state_preload: dict[str, Any] = {}
    if handoff_id_arg:
        try:
            state_preload = read_json_safe(handoff_state_path(data_dir, handoff_id_arg), default={})
        except ValueError as exc:
            return _error("dispatch", str(exc))

    packet_arg = packet_arg or state_preload.get("backup_packet_path")
    if not packet_arg:
        return _error("dispatch", "Packet file path is required (positional, --packet, or prepared state)")

    packet_path = Path(packet_arg).expanduser()
    if not packet_path.is_file():
        return _error("dispatch", f"Packet is not a file: {packet_path}")
    try:
        packet_text = packet_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return _error("dispatch", f"Failed to read packet: {exc}")

    val_res = validate_packet_text(
        packet_text,
        max_chars=args.max_chars,
        packet_path=str(packet_path.resolve()),
    )
    if not val_res["valid"]:
        _emit({
            "command": "dispatch", "valid": False, "errors": val_res["errors"],
            "warnings": val_res["warnings"], "packet_path": val_res["packet_path"],
            "lifecycle_state": state_preload.get("lifecycle_state", "PREPARED"),
        })
        return 1
    return packet_path, packet_text, val_res, state_preload


def _allocate_new_destination(
    args: argparse.Namespace,
    *,
    data_dir: Path,
    state_path: Path,
    state: dict[str, Any],
    packet_path: Path,
    packet_text: str,
    val_res: dict[str, Any],
    handoff_id: str,
    chain_id: str,
    source_id: str | None,
    project_id: str | None,
    archival_authorized: bool,
) -> tuple[ConversationClient, str, str, str | None] | int:
    clean_unsafe = _clean_unsafe_reasons(args.unsafe)
    telemetry_supplied = any((
        args.used_tokens is not None, args.context_window is not None,
        args.compactions is not None, args.degradation_signals > 0, args.from_state,
    ))
    try:
        assess_res = _evaluate_assess(
            used_tokens=args.used_tokens, context_window=args.context_window,
            compactions=args.compactions, degradation_signals=args.degradation_signals,
            requested=args.requested, standing_authorization=args.standing_authorization,
            unsafe=clean_unsafe, from_state=args.from_state,
            conversation_id=source_id, chain_id=chain_id, data_dir=data_dir,
        )
    except ValueError as exc:
        return _error("dispatch", str(exc))

    if clean_unsafe or (telemetry_supplied and assess_res["decision"] != "handoff-ready"):
        _emit({
            "command": "dispatch", "handoff_id": handoff_id, "chain_id": chain_id,
            "decision": "handoff-deferred" if clean_unsafe else assess_res["decision"],
            "handoff_reasons": assess_res["handoff_reasons"],
            "checkpoint_reasons": assess_res["checkpoint_reasons"],
            "auto_signal_reasons": assess_res["auto_signal_reasons"],
            "warnings": assess_res["warnings"],
            "unsafe_reasons": clean_unsafe,
            "lifecycle_state": state.get("lifecycle_state", "PREPARED"),
            "packet": packet_text,
        })
        return 1

    prepared_ws = state.get("workspace") if isinstance(state.get("workspace"), dict) else {}
    cwd, ws_roots, portable, track_repos = _resolve_workspace_options(args, prepared_ws)
    ws_info = detect_workspace_info(cwd, ws_roots, portable_projectless=portable, track_repos=track_repos)

    if prepared_ws:
        ws_drift = compare_workspace(prepared_ws, ws_info, portable=portable)
        if ws_drift:
            return _error(
                "dispatch",
                f"Workspace drifted since prepare: {'; '.join(ws_drift)}. "
                "Re-prepare and update the packet before dispatching.",
                extra={
                    "handoff_id": handoff_id,
                    "lifecycle_state": state.get("lifecycle_state", "PREPARED"),
                    "mismatches": ws_drift,
                },
            )

    pkt_ws_mismatches = verify_packet_workspace_against_live(
        val_res["sections"],
        ws_info,
        portable=portable,
    )
    if pkt_ws_mismatches:
        return _error(
            "dispatch",
            f"Packet Workspace section does not match live workspace: "
            f"{'; '.join(pkt_ws_mismatches)}. Refresh Workspace fields before dispatching.",
            extra={
                "handoff_id": handoff_id,
                "lifecycle_state": state.get("lifecycle_state", "PREPARED"),
                "mismatches": pkt_ws_mismatches,
            },
        )

    base_meta = {
        "handoff_id": handoff_id, "chain_id": chain_id, "source_id": source_id,
        "project_id": project_id, "archival_authorized": archival_authorized, "workspace": ws_info,
    }
    if not ws_info["compatible"]:
        incompat_msg = (
            f"Workspace {ws_info['cwd']} ({ws_info['workspace_kind']}) is not compatible "
            f"with declared workspace_roots={ws_info['workspace_roots']}. "
            "Provide a compatible workspace or copy the inline packet manually."
        )
        if ws_info["workspace_kind"] == "projectless directory" and not portable:
            incompat_msg += " Pass --portable-projectless if portable non-git handoff is intended."
        try:
            record_blocked(state_path, block_reason="workspace", blockers=[incompat_msg], extra_top=base_meta)
        except (ValueError, OSError) as exc:
            return _error("dispatch", str(exc))
        _emit({
            "command": "dispatch", "handoff_id": handoff_id, "chain_id": chain_id,
            "decision": "HANDOFF NEEDS COMPATIBLE WORKSPACE", "lifecycle_state": "BLOCKED",
            "block_reason": "workspace", "workspace": ws_info, "packet": packet_text, "message": incompat_msg,
        })
        return 1

    title = normalize_handoff_title(args.title, val_res["sections"])
    dispatched_sha256 = sha256_text(packet_text)
    resolved_input_pkt = str(packet_path.resolve())
    existing_bp_raw = _clean_opt(state.get("backup_packet_path"))
    for leaked_cand in (resolved_input_pkt, existing_bp_raw):
        if leaked_cand and leaked_cand.strip() in packet_text:
            return _error("dispatch", "Packet text must not leak the source-side backup packet path")

    dest_model = _clean_opt(args.model)
    if dest_model is None and isinstance(state.get("usage_snapshot"), dict):
        cand = _clean_opt(state["usage_snapshot"].get("model"))
        if is_usable_model_name(cand):
            dest_model = cand
    if dest_model is None and source_id:
        cand = _clean_opt(read_json_safe(session_state_path(data_dir, source_id), default={}).get("model"))
        if is_usable_model_name(cand):
            dest_model = cand

    prompt_text = build_destination_prompt(
        cli_path=_SCRIPT_DIR / "handoff_cli.py", handoff_id=handoff_id, chain_id=chain_id,
        source_id=source_id, packet_text=packet_text,
        portable_projectless=portable, archival_authorized=archival_authorized,
        confirm_cwd=_resolve_confirm_cwd(ws_info),
        data_dir=data_dir,
    )

    try:
        locked_state = acquire_dispatch_lease(
            state_path,
            handoff_id=handoff_id,
            expected_identity={
                "handoff_id": handoff_id,
                "chain_id": chain_id,
                "source_id": source_id,
                "project_id": project_id,
            },
        )
    except (ValueError, OSError) as exc:
        return _error(
            "dispatch",
            str(exc),
            extra={"handoff_id": handoff_id, "lifecycle_state": state.get("lifecycle_state")},
        )

    locked_bp_raw = _clean_opt(locked_state.get("backup_packet_path")) or existing_bp_raw
    backup_path: str | None = None
    created_snapshot: Path | None = None
    if locked_bp_raw:
        existing_bp = Path(locked_bp_raw).expanduser()
        try:
            if (
                not existing_bp.is_symlink()
                and existing_bp.is_file()
                and existing_bp.read_text(encoding="utf-8") == packet_text
            ):
                backup_path = str(existing_bp.resolve())
        except (OSError, UnicodeDecodeError):
            backup_path = None

    if backup_path is None:
        try:
            created_snapshot = _create_exclusive_managed_snapshot(
                data_dir, handoff_id, packet_text, ws_info
            )
            backup_path = str(created_snapshot)
        except (ValueError, OSError) as exc:
            release_dispatch_lease(state_path)
            return _error("dispatch", f"Failed to write dispatched packet snapshot: {exc}")

    resolved_backup = Path(backup_path).expanduser().resolve()
    if backup_path.strip() in packet_text or str(resolved_backup) in packet_text:
        if created_snapshot is not None:
            created_snapshot.unlink(missing_ok=True)
        release_dispatch_lease(state_path)
        return _error("dispatch", "Packet text must not leak the source-side backup packet path")

    client = ConversationClient(address=args.ls_address, csrf_token=args.csrf_token)
    try:
        conv = client.create_conversation(
            title=title, prompt_text=prompt_text, project_id=project_id,
            environment_id=args.environment_id,
            tags=["context-handoff", f"chain:{chain_id}", f"handoff:{handoff_id}"],
            model=dest_model,
        )
    except PermissionDeniedError as exc:
        if created_snapshot is not None:
            created_snapshot.unlink(missing_ok=True)
        release_dispatch_lease(state_path)
        try:
            record_blocked(state_path, block_reason="permissions", blockers=[str(exc)], extra_top=base_meta)
        except (ValueError, OSError) as v_exc:
            return _error("dispatch", str(v_exc))
        _emit({
            "command": "dispatch", "handoff_id": handoff_id, "chain_id": chain_id,
            "decision": "handoff-needs-compatible-permissions", "lifecycle_state": "BLOCKED",
            "block_reason": "permissions", "error": str(exc), "packet": packet_text,
        })
        return 1
    except ConversationServiceError as exc:
        if getattr(exc, "uncertain", True):
            try:
                record_dispatch_uncertain(
                    state_path,
                    title=title,
                    model=dest_model,
                    error=str(exc),
                    archival_authorized=archival_authorized,
                    workspace=ws_info,
                    backup_packet_path=backup_path,
                    dispatched_packet_sha256=dispatched_sha256,
                    source_id=source_id,
                    project_id=project_id,
                    chain_id=chain_id,
                    handoff_id=handoff_id,
                )
            except (ValueError, OSError) as u_exc:
                return _error("dispatch", str(u_exc))
            _emit({
                "command": "dispatch", "handoff_id": handoff_id, "chain_id": chain_id,
                "decision": "dispatch-outcome-uncertain",
                "lifecycle_state": "BLOCKED", "block_reason": "dispatch_uncertain",
                "error": str(exc), "packet": packet_text,
            })
            return 1
        if created_snapshot is not None:
            created_snapshot.unlink(missing_ok=True)
        release_dispatch_lease(state_path)
        _emit({
            "command": "dispatch", "handoff_id": handoff_id, "chain_id": chain_id,
            "lifecycle_state": state.get("lifecycle_state", "PREPARED"),
            "error": str(exc), "packet": packet_text,
        })
        return 1

    dest_id = _clean_opt(conv.get("id"))
    if not dest_id:
        record_dispatch_uncertain(
            state_path,
            title=title,
            model=dest_model,
            error="CreateConversation returned no conversation id",
            archival_authorized=archival_authorized,
            workspace=ws_info,
            backup_packet_path=backup_path,
            dispatched_packet_sha256=dispatched_sha256,
            source_id=source_id,
            project_id=project_id,
            chain_id=chain_id,
            handoff_id=handoff_id,
        )
        return _error("dispatch", "CreateConversation returned no conversation id")

    try:
        record_dispatched(
            state_path, destination_id=dest_id, title=title, model=dest_model,
            archival_authorized=archival_authorized, workspace=ws_info, backup_packet_path=backup_path,
            source_id=source_id, project_id=project_id, chain_id=chain_id, handoff_id=handoff_id,
            dispatched_packet_sha256=dispatched_sha256,
        )
    except (ValueError, OSError) as exc:
        return _error(
            "dispatch",
            str(exc),
            extra={"handoff_id": handoff_id, "destination_id": dest_id},
        )
    return client, dest_id, title, dest_model


def _cmd_dispatch(args: argparse.Namespace) -> int:
    data_dir, app_dir = _resolve_dirs(args, need_app=True)
    assert app_dir is not None

    loaded = _load_dispatch_packet(args, data_dir)
    if isinstance(loaded, int):
        return loaded
    packet_path, packet_text, val_res, _ = loaded

    header = parse_packet_header(packet_text)
    handoff_id_arg = _clean_opt(args.handoff_id)
    header_handoff_id = _clean_opt(header.get("handoff id"))
    handoff_id = handoff_id_arg or header_handoff_id or f"hoff-{uuid.uuid4().hex[:12]}"
    try:
        state_path = handoff_state_path(data_dir, handoff_id)
    except ValueError as exc:
        return _error("dispatch", str(exc))

    state = read_json_safe(state_path, default={})
    if _clean_opt(args.source_id) is not None:
        try:
            validate_identifier(_clean_opt(args.source_id) or "", "source_id")
        except ValueError as exc:
            return _error("dispatch", str(exc))
    persisted_source_id = _clean_opt(state.get("source_id"))
    persisted_auth_src = _clean_opt(state.get("archival_authorized_source_id"))
    persisted_archival = bool(
        state.get("archival_authorized") is True
        and persisted_source_id is not None
        and (persisted_auth_src is None or persisted_auth_src == persisted_source_id)
    )
    archival_authorized = bool(args.archival_authorized or persisted_archival)
    conflict = _check_header_and_archival_conflicts(
        args=args,
        header=header,
        sections=val_res["sections"],
        effective_archival=archival_authorized,
        require_packet_archival_match=False,
        persisted_state=state if state else None,
    )
    if conflict:
        return _error("dispatch", conflict)

    existing_lifecycle = state.get("lifecycle_state")
    existing_dest = state.get("destination") if isinstance(state.get("destination"), dict) else {}
    existing_dest_id = _clean_opt(existing_dest.get("id"))
    existing_vis_verified = bool(existing_dest.get("visibility_verified"))
    existing_block_reason = _clean_opt(state.get("block_reason"))
    reconcile_uncertain = bool(
        existing_dest_id is None
        and existing_lifecycle == "BLOCKED"
        and existing_block_reason == "dispatch_uncertain"
    )
    reverify_existing_dest = bool(
        existing_dest_id is not None
        and not existing_vis_verified
        and (
            (existing_lifecycle == "BLOCKED" and existing_block_reason in {"visibility", "permissions"})
            or existing_lifecycle in {"DISPATCHED", "VERIFIED"}
        )
    )
    if not reverify_existing_dest and not reconcile_uncertain:
        can_alloc, deny_reason = can_allocate_destination(state)
        if not can_alloc:
            return _error(
                "dispatch",
                deny_reason or f"Cannot dispatch handoff_id={handoff_id!r} from lifecycle_state={existing_lifecycle!r}",
                extra={"handoff_id": handoff_id, "lifecycle_state": existing_lifecycle},
            )

    explicit_source_id = _clean_opt(args.source_id)
    env_source_id = _clean_opt(os.environ.get("ANTIGRAVITY_CONVERSATION_ID", ""))
    source_id = explicit_source_id or _clean_opt(state.get("source_id")) or _clean_opt(header.get("source conversation")) or env_source_id
    chain_id = _clean_opt(args.chain_id) or _clean_opt(state.get("chain_id")) or _clean_opt(header.get("chain id")) or f"chain-{uuid.uuid4().hex[:10]}"
    project_id = _clean_opt(args.project_id) or _clean_opt(state.get("project_id")) or _clean_opt(header.get("source project")) or _clean_opt(os.environ.get("ANTIGRAVITY_PROJECT_ID", ""))
    try:
        chain_id = validate_identifier(chain_id, "chain_id")
        if source_id is not None:
            source_id = validate_identifier(source_id, "source_id")
    except ValueError as exc:
        return _error("dispatch", str(exc))

    if archival_authorized and source_id is None:
        return _error(
            "dispatch",
            "--archival-authorized requires a known --source-id (or ANTIGRAVITY_CONVERSATION_ID)",
        )
    if (
        args.archival_authorized
        and explicit_source_id is None
        and env_source_id is not None
        and source_id != env_source_id
    ):
        return _error(
            "dispatch",
            f"Refusing implicit --archival-authorized for source {source_id!r} while "
            f"current conversation is {env_source_id!r}; pass explicit --source-id {source_id!r} to confirm",
        )

    if reconcile_uncertain:
        unc_meta = state.get("dispatch_uncertain") if isinstance(state.get("dispatch_uncertain"), dict) else {}
        expected_title = _clean_opt(unc_meta.get("title")) or normalize_handoff_title(args.title, val_res["sections"])
        dest_model = _clean_opt(unc_meta.get("model"))
        client = ConversationClient(address=args.ls_address, csrf_token=args.csrf_token)
        handoff_tag = f"handoff:{handoff_id}"
        try:
            try:
                convs = client.list_conversations(project_id=project_id, tags=[handoff_tag])
            except TypeError:
                convs = client.list_conversations()
        except (PermissionDeniedError, ConversationServiceError) as exc:
            _emit({
                "command": "dispatch", "handoff_id": handoff_id, "chain_id": chain_id,
                "decision": "dispatch-outcome-uncertain",
                "lifecycle_state": "BLOCKED", "block_reason": "dispatch_uncertain",
                "error": f"Unable to reconcile uncertain CreateConversation outcome: {exc}",
                "packet": packet_text,
            })
            return 1

        list_truncated = bool(getattr(client, "last_list_truncated", False))
        tag_matches: list[str] = []
        if not list_truncated:
            for conv_item in convs:
                if not isinstance(conv_item, dict):
                    continue
                cid = _clean_opt(conv_item.get("id"))
                if not cid or cid == source_id:
                    continue
                meta_obj = conv_item.get("metadata") if isinstance(conv_item.get("metadata"), dict) else {}
                ann_obj = conv_item.get("annotations") if isinstance(conv_item.get("annotations"), dict) else {}
                cfg_obj = conv_item.get("config") if isinstance(conv_item.get("config"), dict) else {}
                merged_tags: list[str] = []
                for raw_tag_list in (meta_obj.get("tags"), ann_obj.get("tags"), conv_item.get("tags")):
                    if isinstance(raw_tag_list, list):
                        for t in raw_tag_list:
                            if isinstance(t, str) and t not in merged_tags:
                                merged_tags.append(t)
                if handoff_tag not in merged_tags:
                    continue
                if any(
                    t.startswith("handoff:") and t != handoff_tag
                    for t in merged_tags
                ):
                    continue
                c_proj = (
                    _clean_opt(meta_obj.get("projectId"))
                    or _clean_opt(cfg_obj.get("projectId"))
                    or _clean_opt(conv_item.get("projectId"))
                )
                if project_id is not None and c_proj is not None and c_proj != project_id:
                    continue
                tag_matches.append(cid)

        if list_truncated or len(tag_matches) != 1:
            detail = (
                f"Cannot safely reconcile uncertain CreateConversation outcome "
                f"(exact_tag_matches={len(tag_matches)}, list_truncated={list_truncated}); "
                "inspect existing conversations manually or create a new handoff_id."
            )
            _emit({
                "command": "dispatch", "handoff_id": handoff_id, "chain_id": chain_id,
                "decision": "dispatch-outcome-uncertain",
                "lifecycle_state": "BLOCKED", "block_reason": "dispatch_uncertain",
                "error": detail, "packet": packet_text,
            })
            return 1

        dest_id = tag_matches[0]
        title = expected_title
        try:
            record_dispatched(
                state_path,
                destination_id=dest_id,
                title=title,
                model=dest_model,
                archival_authorized=archival_authorized,
                workspace=state.get("workspace") if isinstance(state.get("workspace"), dict) else {},
                backup_packet_path=_clean_opt(state.get("backup_packet_path")),
                source_id=source_id,
                project_id=project_id,
                chain_id=chain_id,
                handoff_id=handoff_id,
                dispatched_packet_sha256=_clean_opt(state.get("dispatched_packet_sha256")) or sha256_text(packet_text),
                allow_from_uncertain=True,
            )
        except (ValueError, OSError) as exc:
            return _error("dispatch", str(exc))
    elif reverify_existing_dest:
        assert existing_dest_id is not None
        dest_id = existing_dest_id
        title = _clean_opt(existing_dest.get("title")) or normalize_handoff_title(args.title, val_res["sections"])
        dest_model = _clean_opt(existing_dest.get("model"))
        client = ConversationClient(address=args.ls_address, csrf_token=args.csrf_token)
    else:
        allocated = _allocate_new_destination(
            args, data_dir=data_dir, state_path=state_path, state=state,
            packet_path=packet_path, packet_text=packet_text, val_res=val_res,
            handoff_id=handoff_id, chain_id=chain_id, source_id=source_id,
            project_id=project_id, archival_authorized=archival_authorized,
        )
        if isinstance(allocated, int):
            return allocated
        client, dest_id, title, dest_model = allocated

    # Verify destination visibility (PermissionDeniedError propagates; RPC errors become blockers)
    try:
        vis = verify_destination_visibility(
            client, destination_id=dest_id, expected_title=title,
            expected_project_id=project_id, app_data_dir=app_dir,
            wait_transcript_sec=args.wait_transcript_sec,
        )
    except PermissionDeniedError as exc:
        try:
            record_blocked(state_path, block_reason="permissions", blockers=[str(exc)], extra_dest={"id": dest_id})
        except (ValueError, OSError) as v_exc:
            return _error("dispatch", str(v_exc))
        _emit({
            "command": "dispatch", "handoff_id": handoff_id, "chain_id": chain_id,
            "destination_id": dest_id, "decision": "handoff-needs-compatible-permissions",
            "lifecycle_state": "BLOCKED", "block_reason": "permissions",
            "error": str(exc), "packet": packet_text,
        })
        return 1
    except ValueError as exc:
        return _error("dispatch", str(exc))

    try:
        vis_state = record_visibility(
            state_path, visibility_verified=vis["visibility_verified"],
            transcript_path=vis["transcript_path"], blockers=vis["visibility_blockers"],
        )
    except (ValueError, OSError) as exc:
        return _error("dispatch", str(exc))
    payload: dict[str, Any] = {
        "command": "dispatch", "handoff_id": handoff_id, "chain_id": chain_id,
        "source_id": source_id, "destination_id": dest_id, "destination_model": dest_model,
        "title": title, "link": f"[{title}](conversation://{dest_id})",
        "visibility_verified": vis["visibility_verified"],
        "visibility_blockers": vis["visibility_blockers"],
        "lifecycle_state": vis_state["lifecycle_state"],
        "block_reason": vis_state.get("block_reason"),
        "visibility": vis,
    }
    if not vis["visibility_verified"]:
        payload["status_marker"] = "HANDOFF_VISIBILITY_UNVERIFIED"
        payload["packet"] = packet_text
        _emit(payload)
        return 1

    # Optional bounded zero-token wait for handshake
    if args.await_handshake:
        try:
            hs_res, hs_lifecycle = _observe_and_persist_handshake(
                client, handoff_id=handoff_id, destination_id=dest_id,
                data_dir=data_dir, app_dir=app_dir, state_path=state_path,
                timeout_sec=args.timeout, poll_interval=args.poll_interval,
            )
        except PermissionDeniedError as exc:
            try:
                record_blocked(state_path, block_reason="permissions", blockers=[str(exc)])
            except (ValueError, OSError) as v_exc:
                return _error("dispatch", str(v_exc))
            payload.update({
                "decision": "handoff-needs-compatible-permissions",
                "lifecycle_state": "BLOCKED", "block_reason": "permissions", "error": str(exc),
            })
            _emit(payload)
            return 1
        except (ValueError, OSError) as exc:
            return _error("dispatch", str(exc))
        payload["handshake"] = hs_res
        if hs_lifecycle is not None:
            payload["lifecycle_state"] = hs_lifecycle
        _emit(payload)
        return 0 if (hs_res.get("status") == "verified" and hs_res.get("permissions_verified") is True) else 1

    _emit(payload)
    return 0


def _cmd_confirm(args: argparse.Namespace) -> int:
    data_dir, _ = _resolve_dirs(args)
    try:
        state_path = handoff_state_path(data_dir, args.handoff_id)
    except ValueError as exc:
        return _error("confirm", str(exc))

    handoff_id = args.handoff_id.strip()
    state = read_json_safe(state_path, default={})
    if not state:
        return _error("confirm", f"No persisted transaction state found for {handoff_id!r}")

    dest_obj = state.get("destination") if isinstance(state.get("destination"), dict) else {}
    dest_id = _clean_opt(dest_obj.get("id"))
    if state.get("lifecycle_state") == "PREPARED" or not dest_id:
        return _error(
            "confirm",
            f"Cannot confirm handoff {handoff_id!r} before a destination conversation is dispatched "
            f"(lifecycle_state={state.get('lifecycle_state')!r})",
        )

    caller_conv_id = _clean_opt(os.environ.get("ANTIGRAVITY_CONVERSATION_ID", ""))
    src_id = _clean_opt(state.get("source_id"))
    if caller_conv_id:
        if src_id and caller_conv_id == src_id:
            return _error(
                "confirm",
                f"Refusing confirm from source conversation {caller_conv_id!r} (expected destination {dest_id!r})",
            )
        if caller_conv_id != dest_id:
            return _error(
                "confirm",
                f"Current conversation {caller_conv_id!r} does not match dispatched destination {dest_id!r}",
            )

    expected_ws = state.get("workspace") if isinstance(state.get("workspace"), dict) else {}
    if args.cwd is None:
        live_cwd = Path.cwd().resolve()
        matched_root_raw = _clean_opt(expected_ws.get("matched_root"))
        if (
            expected_ws.get("subdirectory_of_root") is True
            and matched_root_raw
            and str(live_cwd) == str(Path(matched_root_raw).expanduser().resolve())
        ):
            exp_cwd = expected_ws.get("cwd") or matched_root_raw
            return _error(
                "confirm",
                f"Target workspace is subdirectory {exp_cwd!r} under root {matched_root_raw!r}; "
                f"rerun confirm with explicit --cwd {exp_cwd!r}",
                extra={"handoff_id": handoff_id, "lifecycle_state": state.get("lifecycle_state")},
            )
        cwd_arg_resolved = str(live_cwd)
    else:
        cwd_arg_resolved = args.cwd

    confirm_args = argparse.Namespace(**vars(args))
    confirm_args.cwd = cwd_arg_resolved
    cwd, ws_roots, portable, track_repos = _resolve_workspace_options(confirm_args, expected_ws)
    observed_ws = detect_workspace_info(cwd, ws_roots, portable_projectless=portable, track_repos=track_repos)
    mismatches = compare_workspace(expected_ws, observed_ws, portable=portable)

    if not caller_conv_id:
        _emit({
            "command": "confirm", "handoff_id": handoff_id,
            "status": "pending-verification",
            "marker": HANDSHAKE_STATUS_TO_MARKER["needs-compatible-permissions"],
            "lifecycle_state": state.get("lifecycle_state"),
            "permissions_verified": False,
            "matched": len(mismatches) == 0, "mismatches": mismatches,
            "reason": args.reason or "destination conversation identity unverified (ANTIGRAVITY_CONVERSATION_ID is not set)",
            "portable_projectless": portable, "observed_workspace": observed_ws,
        })
        return 1

    if mismatches:
        status, perms_ok, reason = "regression", False, (args.reason or "; ".join(mismatches))
    elif args.status in {"regression", "needs-compatible-permissions"}:
        status, perms_ok, reason = args.status, False, args.reason
    elif not args.permissions_verified:
        status = "needs-compatible-permissions"
        perms_ok = False
        reason = args.reason or "destination permissions not verified (pass --permissions-verified after confirming)"
    else:
        status, perms_ok, reason = "verified", True, args.reason

    try:
        updated = record_handshake(
            state_path, status=status, permissions_verified=perms_ok,
            source="confirm", mismatches=mismatches, reason=reason,
            expected_destination_id=dest_id,
            caller_conversation_id=caller_conv_id,
            require_dispatched=True,
        )
    except (ValueError, OSError) as exc:
        return _error("confirm", str(exc))
    _emit({
        "command": "confirm", "handoff_id": handoff_id, "status": status,
        "marker": HANDSHAKE_STATUS_TO_MARKER[status],
        "lifecycle_state": updated["lifecycle_state"],
        "permissions_verified": updated["handshake"]["permissions_verified"],
        "matched": len(mismatches) == 0, "mismatches": mismatches,
        "reason": updated["handshake"]["reason"],
        "portable_projectless": portable, "observed_workspace": observed_ws,
    })
    return 0 if status == "verified" else 1


def _cmd_await_handshake(args: argparse.Namespace) -> int:
    data_dir, app_dir = _resolve_dirs(args, need_app=True)
    assert app_dir is not None

    try:
        state_path = handoff_state_path(data_dir, args.handoff_id)
    except ValueError as exc:
        return _error("await-handshake", str(exc))

    handoff_id = args.handoff_id.strip()
    state = read_json_safe(state_path, default={})
    dest_obj = state.get("destination") if isinstance(state.get("destination"), dict) else {}
    persisted_dest_id = _clean_opt(dest_obj.get("id"))
    arg_dest_id = _clean_opt(args.destination_id)
    if persisted_dest_id and arg_dest_id and persisted_dest_id != arg_dest_id:
        return _error(
            "await-handshake",
            f"Explicit --destination-id {arg_dest_id!r} conflicts with persisted destination {persisted_dest_id!r}",
        )
    dest_id = arg_dest_id or persisted_dest_id
    if not dest_id:
        return _error("await-handshake", "destination_id is required (via --destination-id or persisted state)")

    client = _optional_client(args, disabled=bool(args.no_client))
    try:
        res, lifecycle_state = _observe_and_persist_handshake(
            client, handoff_id=handoff_id, destination_id=dest_id,
            data_dir=data_dir, app_dir=app_dir, state_path=state_path,
            timeout_sec=args.timeout, poll_interval=args.poll_interval,
        )
    except PermissionDeniedError as exc:
        if state_path.exists():
            try:
                record_blocked(state_path, block_reason="permissions", blockers=[str(exc)])
            except (ValueError, OSError) as v_exc:
                return _error("await-handshake", str(v_exc))
        _emit({
            "command": "await-handshake", "handoff_id": handoff_id, "destination_id": dest_id,
            "status": "needs-compatible-permissions", "lifecycle_state": "BLOCKED",
            "block_reason": "permissions", "verified": False, "error": str(exc),
        })
        return 1
    except (ValueError, OSError) as exc:
        return _error("await-handshake", str(exc))

    is_verified = bool(
        res.get("status") == "verified"
        and res.get("permissions_verified") is True
        and (not state_path.exists() or lifecycle_state in {"VERIFIED", "ARCHIVED"})
    )
    _emit({"command": "await-handshake", **res, "lifecycle_state": lifecycle_state, "verified": is_verified})
    return 0 if is_verified else 1


def _cleanup_source_session_state(data_dir: Path, source_id: str) -> bool:
    if not source_id:
        return False
    try:
        sp = session_state_path(data_dir, source_id)
        existed = sp.exists()
        lock_path = sp.parent / f"{sp.name}.lock"
        if not safe_unlink_lock(lock_path, unlink_target=sp):
            return False
        return existed
    except OSError:
        return False


def _manual_fallback_text(
    source_id: str,
    dest_id: str,
    reason: str | None = None,
    *,
    can_archive_manually: bool = True,
) -> str:
    prefix = f"{reason} " if reason else ""
    if not can_archive_manually or not dest_id:
        subj = f"source conversation {source_id!r}" if source_id else "the source conversation"
        return f"{prefix}Keep {subj} active and do not archive it until all safety gates and destination verification succeed."
    if source_id:
        return (
            f"{prefix}Source conversation {source_id!r} remains active. "
            f"Archive conversation {source_id!r} manually in Antigravity (or via UpdateConversation archived=true) "
            f"while continuing work in destination {dest_id!r}."
        )
    return f"{prefix}Source conversation remains active; locate and archive it manually while preserving destination {dest_id!r}."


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
    dest_obj = state.get("destination") if isinstance(state.get("destination"), dict) else {}
    dest_id = str(dest_obj.get("id") or "").strip()
    closure_obj = state.get("closure") if isinstance(state.get("closure"), dict) else {}

    def _emit_archived(
        *,
        already_archived: bool,
        persist: bool = True,
        lease_token: str | None = None,
    ) -> int:
        if persist:
            try:
                record_archived(
                    state_path,
                    already_archived=already_archived,
                    enforce_gates=True,
                    lease_token=lease_token,
                )
            except (ValueError, OSError) as exc:
                if (not already_archived and lease_token is not None) or already_archived:
                    try:
                        rec_state = record_remote_archival_reconciliation(state_path, error=str(exc))
                        _emit({
                            "command": "close-source", "handoff_id": handoff_id,
                            "source_id": source_id, "destination_id": dest_id,
                            "archived_confirmed": False,
                            "remote_archived_confirmed": True,
                            "decision": "remote-archived-reconciliation-required",
                            "status_marker": None,
                            "lifecycle_state": rec_state.get("lifecycle_state"),
                            "error": str(exc),
                        })
                        return 1
                    except OSError:
                        pass
                return _error("close-source", str(exc))
        cleaned = _cleanup_source_session_state(data_dir, source_id)
        out: dict[str, Any] = {
            "command": "close-source", "handoff_id": handoff_id, "source_id": source_id,
            "destination_id": dest_id, "archived_confirmed": True,
            "decision": "archive-confirmed", "status_marker": "SOURCE_ARCHIVED_CONFIRMED",
            "lifecycle_state": "ARCHIVED", "manual_fallback_required": False,
            "session_state_cleaned": cleaned,
        }
        if already_archived:
            out["already_archived"] = True
        _emit(out)
        return 0

    if state.get("lifecycle_state") == "ARCHIVED" and closure_obj.get("archived_confirmed") is True:
        return _emit_archived(already_archived=True, persist=False)

    if closure_obj.get("remote_archived_confirmed") is True:
        _emit({
            "command": "close-source", "handoff_id": handoff_id,
            "source_id": source_id or None, "destination_id": dest_id or None,
            "archived_confirmed": False,
            "remote_archived_confirmed": True,
            "decision": "remote-archived-reconciliation-required",
            "status_marker": None,
            "lifecycle_state": state.get("lifecycle_state"),
            "error": closure_obj.get("reconciliation_error") or closure_obj.get("error"),
        })
        return 1

    def _emit_unknown(err_detail: str, *, lifecycle_val: str | None = None) -> int:
        _emit({
            "command": "close-source", "handoff_id": handoff_id,
            "source_id": source_id or None, "destination_id": dest_id or None,
            "archived_confirmed": False,
            "decision": "source-archival-outcome-unknown",
            "status_marker": None,
            "archival_outcome_unknown": err_detail,
            "lifecycle_state": lifecycle_val or state.get("lifecycle_state"),
            "blockers": [err_detail],
            "error": err_detail,
            "manual_fallback_required": True,
            "manual_fallback_instructions": (
                f"Remote archival outcome for source conversation {source_id!r} is unknown ({err_detail}). "
                "Inspect the source conversation state before retrying or taking manual action."
            ),
        })
        return 1

    prior_unknown = _clean_opt(closure_obj.get("archival_outcome_unknown"))

    clean_unsafe = _clean_unsafe_reasons(args.unsafe)
    handshake_ok, pre_blockers, auth_blockers = evaluate_closure_gates(
        state, authorized_flag=bool(args.authorized), unsafe_reasons=clean_unsafe,
    )

    def _emit_blocked(
        *,
        ok: bool,
        blockers_list: list[str],
        error: str | None = None,
        can_archive_manually: bool | None = None,
    ) -> int:
        try:
            updated = record_archive_blocked(state_path, handshake_ok=ok, blockers=blockers_list, error=error)
        except (ValueError, OSError) as exc:
            return _error("close-source", str(exc))
        effective_ok = bool(ok and updated.get("lifecycle_state") == "VERIFIED")
        allow_manual = effective_ok if can_archive_manually is None else bool(can_archive_manually and effective_ok)
        out: dict[str, Any] = {
            "command": "close-source", "handoff_id": handoff_id,
            "source_id": source_id or None, "destination_id": dest_id or None,
            "archived_confirmed": False,
            "decision": "handoff-verified-source-still-active" if effective_ok else "source-archival-blocked",
            "status_marker": "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE" if effective_ok else None,
            "lifecycle_state": updated["lifecycle_state"],
            "blockers": blockers_list, "manual_fallback_required": True,
            "manual_fallback_instructions": _manual_fallback_text(
                source_id, dest_id, error or "; ".join(blockers_list), can_archive_manually=allow_manual,
            ),
        }
        if error:
            out["error"] = error
        _emit(out)
        return 1

    client = _optional_client(args)
    api_probe_error: str | None = None
    probe_annotations: dict[str, Any] | None = None
    if (prior_unknown or (not pre_blockers and not auth_blockers)) and client is not None and source_id:
        try:
            annotations = client.get_conversation(source_id).get("annotations")
            if isinstance(annotations, dict):
                probe_annotations = annotations
                if annotations.get("archived") is True:
                    return _emit_archived(already_archived=True)
        except (PermissionDeniedError, ConversationServiceError, ValueError) as exc:
            api_probe_error = str(exc)

    if prior_unknown and (client is None or api_probe_error is not None or probe_annotations is None):
        detail = api_probe_error or prior_unknown
        try:
            updated = record_archive_blocked(
                state_path, handshake_ok=handshake_ok, blockers=[detail], error=detail
            )
            lc_val = updated.get("lifecycle_state")
        except (ValueError, OSError):
            lc_val = state.get("lifecycle_state")
        return _emit_unknown(detail, lifecycle_val=lc_val)

    blockers = list(pre_blockers) + list(auth_blockers)
    if not pre_blockers and not auth_blockers:
        if client is None:
            blockers.append("conversation archival API is unavailable (ANTIGRAVITY_LS_ADDRESS not configured)")
        elif api_probe_error is not None:
            blockers.append(api_probe_error)
    if blockers:
        can_archive_manually = bool(handshake_ok and not pre_blockers and not auth_blockers)
        effective_error = None if auth_blockers else api_probe_error
        return _emit_blocked(
            ok=handshake_ok,
            blockers_list=blockers,
            error=effective_error,
            can_archive_manually=can_archive_manually,
        )

    # Atomically re-verify all 4 gates under lock and acquire archival execution lease
    # immediately before issuing any remote UpdateConversation call.
    try:
        acquired, _, lease_hs_ok, lease_pre_b, lease_auth_b, lease_token = acquire_archival_lease(
            state_path,
            authorized_flag=bool(args.authorized),
            unsafe_reasons=clean_unsafe,
        )
    except (ValueError, OSError) as exc:
        return _error("close-source", str(exc))
    if not acquired or lease_token is None:
        lease_blockers = list(lease_pre_b) + list(lease_auth_b)
        return _emit_blocked(
            ok=lease_hs_ok,
            blockers_list=lease_blockers or ["archival lease rejected"],
            can_archive_manually=bool(lease_hs_ok and not lease_pre_b and not lease_auth_b),
        )

    assert client is not None
    err_msg: str | None = None
    confirmed = False
    proven_still_active = False
    outcome_unknown = False
    try:
        if hasattr(client, "_call") and probe_annotations is not None:
            client.archive_conversation(source_id, preserve_annotations=probe_annotations)
        else:
            client.archive_conversation(source_id)
        for attempt in range(2):
            annotations = client.get_conversation(source_id).get("annotations")
            if isinstance(annotations, dict):
                if annotations.get("archived") is True:
                    confirmed = True
                    break
                if annotations.get("archived") is False:
                    proven_still_active = True
            if attempt == 1:
                break
        if not confirmed:
            err_msg = "GetConversation read-back did not confirm annotations.archived == true"
            outcome_unknown = not proven_still_active
    except PermissionDeniedError as exc:
        err_msg = str(exc)
        outcome_unknown = False
    except ConversationServiceError as exc:
        err_msg = str(exc)
        outcome_unknown = bool(getattr(exc, "uncertain", True))
    except ValueError as exc:
        err_msg = str(exc)
        outcome_unknown = True

    if confirmed:
        return _emit_archived(already_archived=False, lease_token=lease_token)
    if outcome_unknown:
        unknown_detail = err_msg or "source archival outcome could not be confirmed"
        release_archival_lease(state_path, token=lease_token, unknown_outcome=unknown_detail)
        try:
            updated = record_archive_blocked(
                state_path, handshake_ok=True, blockers=[unknown_detail], error=unknown_detail
            )
            lc_val = updated.get("lifecycle_state")
        except (ValueError, OSError):
            lc_val = state.get("lifecycle_state")
        return _emit_unknown(unknown_detail, lifecycle_val=lc_val)
    release_archival_lease(state_path, token=lease_token)
    return _emit_blocked(ok=True, blockers_list=[err_msg] if err_msg else ["source archival read-back failed"], error=err_msg)


def _cmd_snapshot(args: argparse.Namespace) -> int:
    try:
        snap = snapshot(args.transcript, conversation_id=args.conversation_id, until=args.until)
    except (OSError, ValueError) as exc:
        return _error("snapshot", str(exc))
    result = {"command": "snapshot", **snap}
    if args.output:
        out_path = Path(args.output).expanduser()
        try:
            write_verified_json(out_path, result)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return _error("snapshot", f"Failed to write or read back snapshot {out_path}: {exc}")
    _emit(result)
    return 0


def _cmd_usage(args: argparse.Namespace) -> int:
    payload, exit_code = aggregate_usage(list(args.transcripts))
    result = {"command": "usage", "measurement": "observed cumulative usage; not incremental handoff cost", **payload}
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

    handoff_id = args.handoff_id.strip()
    state = read_json_safe(state_path, default={})
    if not state:
        _emit({"command": "status", "handoff_id": handoff_id, "found": False, "state_path": str(state_path)})
        return 1

    backup_raw = state.get("backup_packet_path")
    dest_obj = state.get("destination") if isinstance(state.get("destination"), dict) else {}
    _emit({
        "command": "status", "found": True,
        "handoff_id": state.get("handoff_id", handoff_id), "chain_id": state.get("chain_id"),
        "lifecycle_state": state.get("lifecycle_state"), "block_reason": state.get("block_reason"),
        "source_id": state.get("source_id"), "destination_id": dest_obj.get("id"),
        "archival_authorized": bool(state.get("archival_authorized", False)),
        "backup_packet_path": backup_raw,
        "backup_exists": bool(isinstance(backup_raw, str) and backup_raw.strip() and Path(backup_raw).is_file()),
        "state_path": str(state_path), "state": state,
    })
    return 0


def _make_infra_parent(
    *, include_app: bool = False, include_rpc: bool = False, suppress_defaults: bool = False,
) -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    default_val: Any = argparse.SUPPRESS if suppress_defaults else None
    parent.add_argument("--data-dir", default=default_val)
    if include_app:
        parent.add_argument("--app-data-dir", default=default_val)
    if include_rpc:
        parent.add_argument("--ls-address", default=default_val)
        parent.add_argument("--csrf-token", default=default_val)
    return parent


def _make_workspace_parent(*, cwd_default: str | None = ".") -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument("--cwd", default=cwd_default)
    parent.add_argument("--workspace-root", action="append", default=[])
    parent.add_argument("--portable-projectless", action="store_true")
    parent.add_argument("--track-repo", action="append", default=[])
    return parent


def _make_telemetry_parent() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument("--used-tokens", type=int, default=None)
    parent.add_argument("--context-window", type=int, default=None)
    parent.add_argument("--compactions", type=int, default=None)
    parent.add_argument("--degradation-signals", type=int, default=0)
    parent.add_argument("--from-state", action="store_true")
    parent.add_argument("--requested", action="store_true")
    parent.add_argument("--standing-authorization", action="store_true")
    parent.add_argument("--unsafe", action="append", default=[], metavar="REASON")
    return parent


def _build_parser() -> argparse.ArgumentParser:
    root_infra = _make_infra_parent(include_app=True, include_rpc=True, suppress_defaults=False)
    sub_data = _make_infra_parent(suppress_defaults=True)
    sub_app = _make_infra_parent(include_app=True, suppress_defaults=True)
    sub_rpc = _make_infra_parent(include_rpc=True, suppress_defaults=True)
    sub_app_rpc = _make_infra_parent(include_app=True, include_rpc=True, suppress_defaults=True)
    ws_parent = _make_workspace_parent(cwd_default=".")
    ws_dispatch_parent = _make_workspace_parent(cwd_default=None)
    ws_confirm_parent = _make_workspace_parent(cwd_default=None)
    telemetry_parent = _make_telemetry_parent()

    root = argparse.ArgumentParser(
        prog="handoff_cli.py",
        parents=[root_infra],
        description="Unified deterministic CLI for Antigravity-native context-handoff.",
    )
    sub = root.add_subparsers(dest="subcommand", required=True)

    # 1. assess
    p_assess = sub.add_parser("assess", parents=[sub_data, telemetry_parent], help="Classify context pressure and handoff readiness.")
    p_assess.add_argument("--conversation-id", default=None)
    p_assess.add_argument("--chain-id", default=None)
    p_assess.set_defaults(handler=_cmd_assess)

    # 2. prepare
    p_prep = sub.add_parser("prepare", parents=[sub_app, ws_parent], help="Auto-hydrate (or import --from-file) 9-section packet, write backup, init PREPARED state.")
    p_prep.add_argument("--handoff-id", default=None)
    p_prep.add_argument("--chain-id", default=None)
    p_prep.add_argument("--source-id", "--source-conversation-id", dest="source_id", default=None)
    p_prep.add_argument("--project-id", "--source-project-id", dest="project_id", default=None)
    p_prep.add_argument("--transcript", default=None)
    p_prep.add_argument("--goal", default=None)
    p_prep.add_argument("--reply-language", default=None)
    p_prep.add_argument("--locale", "--timezone", dest="locale", default=None)
    p_prep.add_argument("--archival-authorized", action="store_true")
    p_prep.add_argument("--from-file", default=None)
    p_prep.add_argument("--max-chars", type=int, default=12_000)
    p_prep.add_argument("--parent-handoff-id", default=None)
    p_prep.add_argument("--chain-hop", type=int, default=None)
    p_prep.add_argument("--output", default=None)
    p_prep.set_defaults(handler=_cmd_prepare)

    # 3. validate
    p_val = sub.add_parser("validate", parents=[sub_data], help="Validate a 9-section handoff packet.")
    p_val.add_argument("packet")
    p_val.add_argument("--max-chars", type=int, default=12_000)
    p_val.set_defaults(handler=_cmd_validate)

    # 4. dispatch
    p_disp = sub.add_parser("dispatch", parents=[sub_app_rpc, ws_dispatch_parent, telemetry_parent], help="Validate packet, preflight workspace, create conversation, verify visibility, and optionally await handshake.")
    p_disp.add_argument("packet_pos", nargs="?", default=None)
    p_disp.add_argument("--packet", dest="packet_opt", default=None)
    p_disp.add_argument("--handoff-id", default=None)
    p_disp.add_argument("--chain-id", default=None)
    p_disp.add_argument("--source-id", "--source-conversation-id", dest="source_id", default=None)
    p_disp.add_argument("--project-id", "--source-project-id", dest="project_id", default=None)
    p_disp.add_argument("--environment-id", default=None)
    p_disp.add_argument("--model", default=None)
    p_disp.add_argument("--title", default=None)
    p_disp.add_argument("--max-chars", type=int, default=12_000)
    p_disp.add_argument("--archival-authorized", action="store_true")
    p_disp.add_argument("--await", dest="await_handshake", action="store_true")
    p_disp.add_argument("--timeout", type=float, default=60.0)
    p_disp.add_argument("--poll-interval", type=float, default=2.0)
    p_disp.add_argument("--wait-transcript-sec", type=float, default=5.0)
    p_disp.set_defaults(handler=_cmd_dispatch)

    # 5. confirm
    p_conf = sub.add_parser("confirm", parents=[sub_data, ws_confirm_parent], help="Atomic destination workspace verification and handshake confirmation.")
    p_conf.add_argument("--handoff-id", required=True)
    p_conf.add_argument("--permissions-verified", action="store_true")
    p_conf.add_argument("--status", choices=HANDSHAKE_STATUSES, default=None)
    p_conf.add_argument("--reason", default=None)
    p_conf.set_defaults(handler=_cmd_confirm)

    # 6. await-handshake
    p_await = sub.add_parser("await-handshake", parents=[sub_app_rpc], help="Bounded zero-token wait for destination handshake.")
    p_await.add_argument("--handoff-id", required=True)
    p_await.add_argument("--destination-id", default=None)
    p_await.add_argument("--timeout", type=float, default=60.0)
    p_await.add_argument("--poll-interval", type=float, default=2.0)
    p_await.add_argument("--no-client", action="store_true")
    p_await.set_defaults(handler=_cmd_await_handshake)

    # 7. close-source
    p_close = sub.add_parser("close-source", parents=[sub_rpc], help="Evaluate 4 safety gates, archive source via UpdateConversation, and confirm read-back.")
    p_close.add_argument("--handoff-id", required=True)
    p_close.add_argument("--authorized", action="store_true")
    p_close.add_argument("--unsafe", action="append", default=[])
    p_close.set_defaults(handler=_cmd_close_source)

    # 8. snapshot
    p_snap = sub.add_parser("snapshot", parents=[sub_data], help="Capture fail-closed token, occupancy, and compaction snapshot of one transcript.")
    p_snap.add_argument("transcript")
    p_snap.add_argument("--conversation-id", default=None)
    p_snap.add_argument("--until", default=None)
    p_snap.add_argument("--output", default=None)
    p_snap.set_defaults(handler=_cmd_snapshot)

    # 9. usage
    p_usage = sub.add_parser("usage", parents=[sub_data], help="Aggregate honest token usage across distinct transcript.jsonl files.")
    p_usage.add_argument("transcripts", nargs="+")
    p_usage.add_argument("--output", default=None)
    p_usage.set_defaults(handler=_cmd_usage)

    # 10. status
    p_status = sub.add_parser("status", parents=[sub_data], help="Inspect persisted schema v2 transaction state.")
    p_status.add_argument("--handoff-id", required=True)
    p_status.set_defaults(handler=_cmd_status)

    return root


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
