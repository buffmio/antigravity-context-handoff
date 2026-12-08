"""Sole owner of schema v2 handoff transaction state (handoffs/<id>.json) and 4-gate closure."""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from handoff_core import (  # noqa: E402
    HANDSHAKE_STATUSES,
    LIFECYCLE_STATES,
    format_utc_z,
    locked_update_json,
    parse_iso_utc,
    utc_now_iso,
)

STATE_SCHEMA_VERSION = 2


def _default_destination() -> dict[str, Any]:
    return {
        "id": None,
        "title": None,
        "model": None,
        "transcript_path": None,
        "visibility_verified": False,
        "visibility_blockers": [],
        "dispatched_at": None,
    }


def _default_handshake() -> dict[str, Any]:
    return {
        "status": None,
        "permissions_verified": False,
        "source": None,
        "checked_at": None,
        "reported_at": None,
        "mismatches": [],
        "reason": None,
    }


def _default_closure() -> dict[str, Any]:
    return {
        "archived_confirmed": False,
        "archived_at": None,
        "blockers": [],
        "error": None,
    }


def _ensure_v2_scaffold(
    current: dict[str, Any],
    now_iso: str,
) -> dict[str, Any]:
    """Return a clean schema v2 state dict preserving existing valid fields."""
    dest = _default_destination()
    raw_dest = current.get("destination")
    if isinstance(raw_dest, dict):
        for key in dest:
            if key in raw_dest:
                dest[key] = list(raw_dest[key]) if key == "visibility_blockers" and isinstance(raw_dest[key], list) else raw_dest[key]

    handshake = _default_handshake()
    raw_hs = current.get("handshake")
    if isinstance(raw_hs, dict):
        for key in handshake:
            if key in raw_hs:
                handshake[key] = list(raw_hs[key]) if key == "mismatches" and isinstance(raw_hs[key], list) else raw_hs[key]

    closure = _default_closure()
    raw_cl = current.get("closure")
    if isinstance(raw_cl, dict):
        for key in closure:
            if key in raw_cl:
                closure[key] = list(raw_cl[key]) if key == "blockers" and isinstance(raw_cl[key], list) else raw_cl[key]

    lifecycle = current.get("lifecycle_state")
    if lifecycle not in LIFECYCLE_STATES:
        lifecycle = "PREPARED"

    base: dict[str, Any] = {
        "schema_version": STATE_SCHEMA_VERSION,
        "handoff_id": current.get("handoff_id"),
        "chain_id": current.get("chain_id"),
        "created_at": current.get("created_at") or now_iso,
        "updated_at": now_iso,
        "lifecycle_state": lifecycle,
        "block_reason": current.get("block_reason"),
        "source_id": current.get("source_id"),
        "project_id": current.get("project_id"),
        "backup_packet_path": current.get("backup_packet_path"),
        "archival_authorized": bool(current.get("archival_authorized", False)),
        "usage_snapshot": current.get("usage_snapshot"),
        "workspace": dict(current["workspace"]) if isinstance(current.get("workspace"), dict) else {},
        "destination": dest,
        "handshake": handshake,
        "closure": closure,
    }
    if isinstance(current.get("parent_handoff_id"), str) and current["parent_handoff_id"].strip():
        base["parent_handoff_id"] = current["parent_handoff_id"].strip()
    if type(current.get("chain_hop")) is int and current["chain_hop"] >= 1:
        base["chain_hop"] = current["chain_hop"]
    if isinstance(current.get("dispatch_lease"), dict):
        base["dispatch_lease"] = dict(current["dispatch_lease"])
    if "blockers" in current and isinstance(current["blockers"], list):
        base["blockers"] = list(current["blockers"])
    return base


def init_prepared_state(
    state_path: Path,
    *,
    handoff_id: str,
    chain_id: str,
    source_id: str | None,
    project_id: str | None,
    backup_packet_path: str,
    archival_authorized: bool,
    workspace: dict[str, Any],
    usage_snapshot: dict[str, Any] | None = None,
    created_at: str | None = None,
    parent_handoff_id: str | None = None,
    chain_hop: int | None = None,
) -> dict[str, Any]:
    """Initialize a new schema v2 PREPARED transaction state, refusing overwrite if it exists."""
    now_iso = created_at or utc_now_iso()

    def _init(current: dict[str, Any]) -> dict[str, Any]:
        if current or state_path.exists():
            raise ValueError(f"Transaction already exists for {handoff_id!r}")
        state_obj: dict[str, Any] = {
            "schema_version": STATE_SCHEMA_VERSION,
            "handoff_id": handoff_id,
            "chain_id": chain_id,
            "created_at": now_iso,
            "updated_at": now_iso,
            "lifecycle_state": "PREPARED",
            "block_reason": None,
            "source_id": source_id,
            "project_id": project_id,
            "backup_packet_path": backup_packet_path,
            "archival_authorized": bool(archival_authorized),
            "usage_snapshot": usage_snapshot,
            "workspace": dict(workspace),
            "destination": _default_destination(),
            "handshake": _default_handshake(),
            "closure": _default_closure(),
        }
        if isinstance(parent_handoff_id, str) and parent_handoff_id.strip():
            state_obj["parent_handoff_id"] = parent_handoff_id.strip()
        if type(chain_hop) is int and chain_hop >= 1:
            state_obj["chain_hop"] = chain_hop
        return state_obj

    return locked_update_json(state_path, _init)


def _is_active_lease(lease: Any, now_dt: datetime) -> bool:
    if not isinstance(lease, dict):
        return False
    exp_raw = lease.get("expires_at")
    if not isinstance(exp_raw, str) or not exp_raw.strip():
        return False
    try:
        return parse_iso_utc(exp_raw) > now_dt
    except ValueError:
        return False


def acquire_dispatch_lease(
    state_path: Path,
    *,
    handoff_id: str,
    lease_sec: float = 60.0,
) -> dict[str, Any]:
    """Atomically reserve destination allocation so concurrent dispatches cannot double-create."""
    now_dt = datetime.now(timezone.utc)
    now_iso = format_utc_z(now_dt)
    exp_iso = format_utc_z(now_dt + timedelta(seconds=max(5.0, float(lease_sec))))
    owner_pid = os.getpid()

    def _acquire(current: dict[str, Any]) -> dict[str, Any]:
        allowed, deny_reason = can_allocate_destination(current)
        if not allowed:
            raise ValueError(deny_reason or f"Cannot dispatch handoff_id={handoff_id!r}")
        existing_lease = current.get("dispatch_lease")
        if _is_active_lease(existing_lease, now_dt):
            raise ValueError(
                f"Concurrent dispatch already in progress for handoff_id={handoff_id!r} "
                f"(pid={existing_lease.get('pid')}, expires_at={existing_lease.get('expires_at')})"
            )
        updated = _ensure_v2_scaffold(current, now_iso)
        if not updated.get("handoff_id"):
            updated["handoff_id"] = handoff_id
        updated["dispatch_lease"] = {
            "pid": owner_pid,
            "acquired_at": now_iso,
            "expires_at": exp_iso,
        }
        updated["updated_at"] = now_iso
        return updated

    return locked_update_json(state_path, _acquire)


def release_dispatch_lease(state_path: Path) -> None:
    """Clear an active dispatch lease after CreateConversation fails without allocating."""
    if not state_path.exists():
        return
    now_iso = utc_now_iso()

    def _release(current: dict[str, Any]) -> dict[str, Any]:
        if not current or "dispatch_lease" not in current:
            return current
        updated = dict(current)
        updated.pop("dispatch_lease", None)
        updated["updated_at"] = now_iso
        return updated

    try:
        locked_update_json(state_path, _release)
    except OSError:
        pass


def record_blocked(
    state_path: Path,
    *,
    block_reason: str,
    blockers: list[str] | None = None,
    extra_top: dict[str, Any] | None = None,
    extra_dest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically transition a handoff transaction to BLOCKED with a structured reason."""
    now_iso = utc_now_iso()

    def _updater(current: dict[str, Any]) -> dict[str, Any]:
        cur_state = current.get("lifecycle_state")
        if cur_state in {"VERIFIED", "ARCHIVED"}:
            raise ValueError(
                f"Cannot transition {cur_state} handoff transaction to BLOCKED"
            )
        updated = _ensure_v2_scaffold(current, now_iso)
        updated.pop("dispatch_lease", None)
        if extra_top:
            for key, value in extra_top.items():
                if key in {"destination", "handshake", "closure"} and isinstance(value, dict):
                    updated[key].update(value)
                else:
                    updated[key] = value
        if extra_dest:
            updated["destination"].update(extra_dest)

        updated["lifecycle_state"] = "BLOCKED"
        updated["block_reason"] = block_reason

        if blockers is not None:
            blocker_list = [str(item) for item in blockers]
            if block_reason == "visibility":
                updated["destination"]["visibility_verified"] = False
                updated["destination"]["visibility_blockers"] = blocker_list
            else:
                updated["blockers"] = blocker_list
                if block_reason == "permissions" and blocker_list:
                    updated["handshake"]["reason"] = "; ".join(blocker_list)
                elif block_reason == "regression" and blocker_list:
                    updated["handshake"]["mismatches"] = blocker_list

        updated["updated_at"] = now_iso
        return updated

    return locked_update_json(state_path, _updater)


_DISPATCH_NON_ALLOCATABLE_STATES = frozenset(
    {"DISPATCHED", "VISIBLE", "VERIFIED", "ARCHIVED"}
)


def can_allocate_destination(state: dict[str, Any]) -> tuple[bool, str | None]:
    """Return (allowed, reason) for creating a new destination conversation on a transaction.

    Allows fresh/PREPARED state or BLOCKED state ONLY when no destination.id has been allocated yet.
    """
    existing_lifecycle = state.get("lifecycle_state")
    if existing_lifecycle in _DISPATCH_NON_ALLOCATABLE_STATES:
        return (
            False,
            f"Cannot dispatch handoff_id={state.get('handoff_id')!r} from lifecycle_state={existing_lifecycle!r}",
        )
    dest = state.get("destination")
    existing_dest_id = (
        dest.get("id").strip()
        if isinstance(dest, dict) and isinstance(dest.get("id"), str) and dest.get("id").strip()
        else None
    )
    if existing_dest_id is not None:
        return (
            False,
            f"Cannot allocate a second destination for handoff_id={state.get('handoff_id')!r}: "
            f"destination {existing_dest_id!r} already exists (lifecycle_state={existing_lifecycle!r}); "
            "create a new handoff_id instead",
        )
    return True, None


def record_dispatched(
    state_path: Path,
    *,
    destination_id: str,
    title: str,
    model: str | None,
    archival_authorized: bool,
    workspace: dict[str, Any],
    backup_packet_path: str | None,
    source_id: str | None,
    project_id: str | None,
    chain_id: str,
    handoff_id: str,
) -> dict[str, Any]:
    """Atomically record conversation creation and transition to DISPATCHED."""
    now_iso = utc_now_iso()

    def _updater(current: dict[str, Any]) -> dict[str, Any]:
        allowed, deny_reason = can_allocate_destination(current)
        if not allowed:
            raise ValueError(deny_reason or f"Cannot dispatch handoff_id={handoff_id!r}")
        updated = _ensure_v2_scaffold(current, now_iso)
        updated["handoff_id"] = handoff_id
        updated["chain_id"] = chain_id
        updated["source_id"] = source_id
        updated["project_id"] = project_id
        updated["backup_packet_path"] = backup_packet_path
        updated["archival_authorized"] = bool(archival_authorized)
        updated["workspace"] = dict(workspace)
        updated["lifecycle_state"] = "DISPATCHED"
        updated["block_reason"] = None
        updated.pop("blockers", None)
        updated.pop("dispatch_lease", None)
        updated["destination"] = {
            "id": destination_id,
            "title": title,
            "model": model,
            "transcript_path": None,
            "visibility_verified": False,
            "visibility_blockers": [],
            "dispatched_at": now_iso,
        }
        updated["handshake"] = _default_handshake()
        updated["closure"] = _default_closure()
        updated["updated_at"] = now_iso
        return updated

    return locked_update_json(state_path, _updater)


def record_visibility(
    state_path: Path,
    *,
    visibility_verified: bool,
    transcript_path: str | None,
    blockers: list[str],
) -> dict[str, Any]:
    """Atomically record post-create visibility verification -> VISIBLE or BLOCKED."""
    now_iso = utc_now_iso()
    verified = bool(visibility_verified)

    def _updater(current: dict[str, Any]) -> dict[str, Any]:
        updated = _ensure_v2_scaffold(current, now_iso)
        updated["destination"]["visibility_verified"] = verified
        updated["destination"]["transcript_path"] = transcript_path
        updated["destination"]["visibility_blockers"] = [] if verified else [str(b) for b in blockers]
        if verified:
            can_promote_visible = (
                updated.get("lifecycle_state") in {"PREPARED", "DISPATCHED"}
                or (
                    updated.get("lifecycle_state") == "BLOCKED"
                    and updated.get("block_reason") in {"visibility", "permissions"}
                )
            )
            if can_promote_visible and updated["handshake"].get("status") is None:
                updated["lifecycle_state"] = "VISIBLE"
                updated["block_reason"] = None
                updated.pop("blockers", None)
        else:
            cur_lc = updated.get("lifecycle_state")
            if cur_lc == "ARCHIVED":
                raise ValueError(
                    "Cannot downgrade lifecycle_state='ARCHIVED' on failed visibility check"
                )
            if cur_lc == "VERIFIED":
                # Keep VERIFIED intact while recording visibility_blockers for Gate 2 visibility.
                pass
            elif cur_lc == "BLOCKED" and updated.get("block_reason") in {"regression", "permissions"}:
                # Preserve existing higher-priority block_reason while updating visibility_blockers.
                pass
            else:
                updated["lifecycle_state"] = "BLOCKED"
                updated["block_reason"] = "visibility"
        updated["updated_at"] = now_iso
        return updated

    return locked_update_json(state_path, _updater)


def record_handshake(
    state_path: Path,
    *,
    status: str,
    permissions_verified: bool,
    source: str,
    mismatches: list[str] | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Atomically record a destination handshake result -> VERIFIED or BLOCKED.

    Does NOT clobber an existing persisted handshake when source == 'persisted_state'.
    """
    if status not in HANDSHAKE_STATUSES:
        raise ValueError(
            f"Invalid handshake status {status!r}; expected one of: {', '.join(HANDSHAKE_STATUSES)}"
        )

    now_iso = utc_now_iso()
    clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else None

    def _updater(current: dict[str, Any]) -> dict[str, Any]:
        if current.get("lifecycle_state") == "ARCHIVED":
            raise ValueError("Cannot record handshake on ARCHIVED handoff transaction")
        updated = _ensure_v2_scaffold(current, now_iso)
        existing_status = updated["handshake"].get("status")
        existing_source = updated["handshake"].get("source")
        if source == "persisted_state" and existing_status in HANDSHAKE_STATUSES:
            return current if current else updated
        # Deterministic direct confirm output must never be downgraded or wiped by prose/transcript scans.
        if (
            source in {"planner_response", "transcript_confirm"}
            and existing_source == "confirm"
            and existing_status in HANDSHAKE_STATUSES
        ):
            return current if current else updated

        perms_ok = bool(permissions_verified) and status == "verified"
        updated["handshake"] = {
            "status": status,
            "permissions_verified": perms_ok,
            "source": source,
            "checked_at": now_iso,
            "reported_at": now_iso,
            "mismatches": [str(m) for m in mismatches] if mismatches is not None else [],
            "reason": clean_reason,
        }

        if status == "verified":
            updated["lifecycle_state"] = "VERIFIED"
            updated["block_reason"] = None
            updated.pop("blockers", None)
        elif status == "regression":
            updated["lifecycle_state"] = "BLOCKED"
            updated["block_reason"] = "regression"
        else:
            updated["lifecycle_state"] = "BLOCKED"
            updated["block_reason"] = "permissions"

        updated["updated_at"] = now_iso
        return updated

    return locked_update_json(state_path, _updater)


def evaluate_closure_gates(
    state: dict[str, Any],
    *,
    authorized_flag: bool,
    unsafe_reasons: list[str] | None = None,
) -> tuple[bool, list[str], list[str]]:
    """Evaluate the 4 source-archival safety gates.

    Returns (handshake_ok, pre_blockers, auth_blockers):
    - Gate 1: lifecycle in {VERIFIED, ARCHIVED} (or BLOCKED/archive_failed with verified handshake),
      handshake.status == 'verified', and handshake.permissions_verified is True.
    - Gate 2: destination.id present, destination.visibility_verified is True, and source_id present.
    - Gate 3: backup_packet_path exists on disk and is UTF-8 readable.
    - Gate 4: no unsafe_reasons (pre_blockers); archival authorized via flag or persisted state (auth_blockers).
    """
    pre_blockers: list[str] = []
    auth_blockers: list[str] = []

    if not isinstance(state, dict) or not state:
        return False, ["persisted transaction state is missing"], auth_blockers

    lifecycle = state.get("lifecycle_state")
    block_reason = state.get("block_reason")
    handshake = state.get("handshake") if isinstance(state.get("handshake"), dict) else {}
    destination = state.get("destination") if isinstance(state.get("destination"), dict) else {}

    hs_status = handshake.get("status")
    perms_ok = handshake.get("permissions_verified") is True
    lifecycle_ok = lifecycle in {"VERIFIED", "ARCHIVED"}
    handshake_ok = bool(lifecycle_ok and hs_status == "verified" and perms_ok)

    # Gate 1: Verified handshake + permissions
    if hs_status == "regression":
        pre_blockers.append("destination reported HANDOFF REGRESSION")
    elif hs_status == "needs-compatible-permissions":
        pre_blockers.append("destination reported HANDOFF NEEDS COMPATIBLE PERMISSIONS")
    elif not lifecycle_ok or hs_status != "verified":
        pre_blockers.append("destination handshake is not verified (expected VERIFIED)")
    if not perms_ok:
        pre_blockers.append("required destination permissions are unverified")

    # Gate 2: Destination ID, visibility, and source ID (never self-archive)
    dest_id = str(destination.get("id") or "").strip()
    source_id = str(state.get("source_id") or "").strip()
    if not dest_id:
        pre_blockers.append("destination conversation identifier is required")
    if destination.get("visibility_verified") is not True:
        pre_blockers.append("destination visibility is unverified")
    if not source_id:
        pre_blockers.append("source conversation identifier is required")
    if dest_id and source_id and dest_id == source_id:
        pre_blockers.append("destination_id must differ from source_id (refusing self-archival)")

    # Gate 3: Backup packet exists and is readable
    backup_raw = state.get("backup_packet_path")
    backup_readable = False
    if isinstance(backup_raw, str) and backup_raw.strip():
        bp = Path(backup_raw)
        if bp.is_file():
            try:
                backup_readable = bool(bp.read_text(encoding="utf-8").strip())
            except (OSError, UnicodeDecodeError):
                backup_readable = False
    if not backup_readable:
        pre_blockers.append("source backup packet is missing or unreadable")

    # Gate 4: Safety & authorization
    for reason in unsafe_reasons or []:
        if isinstance(reason, str) and reason.strip():
            pre_blockers.append(f"unsafe state: {reason.strip()}")

    is_authorized = bool(authorized_flag or state.get("archival_authorized") is True)
    if not is_authorized:
        auth_blockers.append(
            "source archival is not authorized (pass --authorized or enable --archival-authorized)"
        )

    return handshake_ok, pre_blockers, auth_blockers


def record_archived(
    state_path: Path,
    *,
    already_archived: bool = False,
    enforce_gates: bool = False,
) -> dict[str, Any]:
    """Atomically transition a handoff transaction to ARCHIVED after read-back confirmation."""
    del already_archived  # kept for call-site compatibility
    now_iso = utc_now_iso()

    def _updater(current: dict[str, Any]) -> dict[str, Any]:
        cur_lc = current.get("lifecycle_state")
        if cur_lc == "BLOCKED":
            raise ValueError(
                f"Cannot archive BLOCKED handoff transaction (block_reason={current.get('block_reason')!r})"
            )
        updated = _ensure_v2_scaffold(current, now_iso)
        if enforce_gates:
            hs = updated["handshake"]
            dest = updated["destination"]
            src_id = str(updated.get("source_id") or "").strip()
            dst_id = str(dest.get("id") or "").strip()
            if (
                cur_lc not in {"VERIFIED", "ARCHIVED"}
                or hs.get("status") != "verified"
                or hs.get("permissions_verified") is not True
                or dest.get("visibility_verified") is not True
                or not src_id
                or not dst_id
                or src_id == dst_id
            ):
                raise ValueError(
                    "Refusing to record ARCHIVED: transaction no longer satisfies archival gates"
                )
        existing_archived_at = updated["closure"].get("archived_at")
        updated["lifecycle_state"] = "ARCHIVED"
        updated["block_reason"] = None
        updated.pop("blockers", None)
        updated.pop("dispatch_lease", None)
        updated["closure"] = {
            "archived_confirmed": True,
            "archived_at": existing_archived_at if existing_archived_at else now_iso,
            "blockers": [],
            "error": None,
        }
        updated["updated_at"] = now_iso
        return updated

    return locked_update_json(state_path, _updater)


def record_archive_blocked(
    state_path: Path,
    *,
    handshake_ok: bool,
    blockers: list[str],
    error: str | None = None,
) -> dict[str, Any]:
    """Atomically record a blocked or failed source-archival attempt without washing away regressions."""
    now_iso = utc_now_iso()

    def _updater(current: dict[str, Any]) -> dict[str, Any]:
        raw_closure = current.get("closure")
        if (
            current.get("lifecycle_state") == "ARCHIVED"
            or (isinstance(raw_closure, dict) and raw_closure.get("archived_confirmed") is True)
        ):
            return current
        updated = _ensure_v2_scaffold(current, now_iso)
        updated["closure"] = {
            "archived_confirmed": False,
            "archived_at": None,
            "blockers": [str(b) for b in blockers],
            "error": error,
        }
        hs = updated["handshake"]
        locked_hs_ok = (
            updated.get("lifecycle_state") == "VERIFIED"
            and hs.get("status") == "verified"
            and hs.get("permissions_verified") is True
        )
        if handshake_ok and locked_hs_ok:
            updated["lifecycle_state"] = "VERIFIED"
            updated["block_reason"] = None
        updated["updated_at"] = now_iso
        return updated

    return locked_update_json(state_path, _updater)


def extract_persisted_handshake(state: dict[str, Any]) -> dict[str, Any] | None:
    """Extract a persisted schema v2 handshake result, or None if not yet recorded."""
    if not isinstance(state, dict):
        return None
    hs = state.get("handshake")
    if not isinstance(hs, dict):
        return None
    status = hs.get("status")
    if not isinstance(status, str) or status not in HANDSHAKE_STATUSES:
        return None
    return {
        "status": status,
        "permissions_verified": bool(hs.get("permissions_verified", False)),
        "source": "persisted_state",
    }
