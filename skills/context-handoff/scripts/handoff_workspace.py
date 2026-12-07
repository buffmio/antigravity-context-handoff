"""Git and workspace fingerprinting, compatibility checks, and destination comparison."""

from __future__ import annotations

import hashlib
import os
import select
import subprocess
import time
from pathlib import Path
from typing import Any

GIT_TIMEOUT_SEC = 10.0


def run_git(cwd: Path, git_args: list[str]) -> subprocess.CompletedProcess[str] | None:
    """Run a bounded git command in cwd, returning None on missing directory or timeout/error."""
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
            timeout=GIT_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def hash_git_diff(repo_root: Path, *, unborn_head: bool) -> str | None:
    """Stream-hash `git diff HEAD` (or `--cached` for unborn HEAD) with a strict deadline."""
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
    deadline = time.monotonic() + GIT_TIMEOUT_SEC
    fd = proc.stdout.fileno()
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(diff_cmd, GIT_TIMEOUT_SEC)
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                raise subprocess.TimeoutExpired(diff_cmd, GIT_TIMEOUT_SEC)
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
    resolved_cwd = Path(cwd).expanduser().resolve()

    resolved_roots: list[Path] = []
    for root in workspace_roots or []:
        r_res = Path(root).expanduser().resolve()
        if r_res not in resolved_roots:
            resolved_roots.append(r_res)

    matching_roots = [r for r in resolved_roots if resolved_cwd.is_relative_to(r)]
    matched_root = (
        max(matching_roots, key=lambda p: len(p.parts)) if matching_roots else None
    )

    inside_proc = run_git(resolved_cwd, ["rev-parse", "--is-inside-work-tree"])
    in_work_tree = bool(
        inside_proc
        and inside_proc.returncode == 0
        and inside_proc.stdout.strip() == "true"
    )

    repo_root: Path | None = None
    repo_name: str | None = None
    branch: str | None = None
    head: str | None = None
    unborn_head = False
    dirty = False
    status_summary = "projectless"
    diff_sha256: str | None = None

    if in_work_tree:
        top_proc = run_git(resolved_cwd, ["rev-parse", "--show-toplevel"])
        gd_proc = run_git(resolved_cwd, ["rev-parse", "--git-dir"])
        gcd_proc = run_git(resolved_cwd, ["rev-parse", "--git-common-dir"])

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
                "linked worktree"
                if git_dir != git_common_dir
                else "primary git checkout"
            )

            head_proc = run_git(repo_root, ["rev-parse", "HEAD"])
            if head_proc and head_proc.returncode == 0:
                head = head_proc.stdout.strip()
            else:
                unborn_head = True

            branch_proc = run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
            if branch_proc and branch_proc.returncode == 0:
                branch = branch_proc.stdout.strip()
            else:
                sym_proc = run_git(repo_root, ["symbolic-ref", "--short", "HEAD"])
                if sym_proc and sym_proc.returncode == 0:
                    branch = sym_proc.stdout.strip()

            st_proc = run_git(repo_root, ["status", "--porcelain"])
            if st_proc and st_proc.returncode == 0:
                all_lines = [ln for ln in st_proc.stdout.splitlines() if ln.strip()]
                dirty = bool(all_lines)
                status_summary = (
                    f"dirty ({len(all_lines)} changed)" if dirty else "clean"
                )
            else:
                status_summary = "unknown"

            diff_sha256 = hash_git_diff(repo_root, unborn_head=unborn_head)
        else:
            workspace_kind = "projectless directory"
    else:
        workspace_kind = "projectless directory"

    if workspace_kind in {"primary git checkout", "linked worktree"}:
        compatible = matched_root is not None
    else:
        compatible = bool(portable_projectless and resolved_cwd.is_dir())

    subdirectory_of_root = bool(
        matched_root is not None and resolved_cwd != matched_root
    )
    relative_to_root = (
        str(resolved_cwd.relative_to(matched_root))
        if matched_root is not None
        else None
    )

    return {
        "cwd": str(resolved_cwd),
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
        "branch": branch,
        "head": head,
        "dirty": dirty,
        "status_summary": status_summary,
        "diff_sha256": diff_sha256,
    }


def format_workspace_compatibility_desc(ws_info: dict[str, Any]) -> str:
    """Format a concise workspace compatibility summary for the handoff packet."""
    kind = ws_info.get("workspace_kind")
    if ws_info.get("compatible"):
        if ws_info.get("portable_projectless"):
            return "portable-projectless"
        if ws_info.get("subdirectory_of_root"):
            return f"compatible ({kind} subdirectory: {ws_info.get('relative_to_root')})"
        return "compatible"
    if kind == "linked worktree":
        return "needs-compatible-workspace (linked worktree outside declared workspace roots)"
    if kind == "projectless directory":
        return (
            "needs-compatible-workspace "
            "(projectless; pass --portable-projectless only if input is self-contained)"
        )
    return "needs-compatible-workspace (outside declared workspace roots)"


def compare_workspace(
    expected_ws: dict[str, Any],
    observed_ws: dict[str, Any],
    *,
    portable: bool,
) -> list[str]:
    """Compare observed destination workspace against persisted source expectations.

    Fails closed when not portable and expected_ws carries no verifiable expectations.
    """
    mismatches: list[str] = []
    observed_cwd = Path(observed_ws["cwd"]).expanduser().resolve()

    if portable:
        if not isinstance(expected_ws, dict) or not expected_ws:
            return [
                "portable_workspace_mismatch: expected workspace metadata is missing or empty"
            ]
        expected_kind = expected_ws.get("workspace_kind")
        if expected_kind != "projectless directory":
            return [
                "portable_workspace_mismatch: portable projectless mode requires expected "
                f"'projectless directory', got {expected_kind!r}"
            ]
        if observed_ws.get("workspace_kind") != "projectless directory":
            mismatches.append(
                "portable_workspace_kind_mismatch: expected 'projectless directory', "
                f"got {observed_ws.get('workspace_kind')!r}"
            )
        if not observed_cwd.is_dir():
            mismatches.append(f"destination_directory_missing: {observed_cwd}")
        return mismatches

    if not isinstance(expected_ws, dict):
        return ["missing_workspace_expectations: expected workspace metadata is missing"]

    expected_path_raw = expected_ws.get("cwd")
    expected_kind = expected_ws.get("workspace_kind")
    expected_branch = expected_ws.get("branch")
    expected_head = expected_ws.get("head")
    expected_diff = expected_ws.get("diff_sha256")
    expected_repo_root = expected_ws.get("repo_root")

    has_expectation = any(
        val not in (None, "")
        for val in (
            expected_path_raw,
            expected_kind,
            expected_branch,
            expected_head,
            expected_diff,
        )
    )
    if not has_expectation:
        return ["missing_workspace_expectations: expected workspace metadata is empty"]

    if expected_kind and observed_ws.get("workspace_kind") != expected_kind:
        mismatches.append(
            f"workspace_kind_mismatch: expected {expected_kind!r}, "
            f"got {observed_ws.get('workspace_kind')!r}"
        )

    if expected_path_raw:
        exp_resolved = Path(expected_path_raw).expanduser().resolve()
        if observed_cwd != exp_resolved:
            matched_root_str = observed_ws.get("matched_root")
            subdir_ok = (
                observed_ws.get("workspace_kind")
                in {"primary git checkout", "linked worktree"}
                and bool(observed_ws.get("compatible"))
                and matched_root_str is not None
                and exp_resolved.is_relative_to(Path(matched_root_str))
                and exp_resolved.exists()
                and (
                    expected_repo_root is None
                    or observed_ws.get("repo_root")
                    == str(Path(expected_repo_root).resolve())
                )
            )
            if not subdir_ok:
                mismatches.append(
                    f"path_mismatch: expected {exp_resolved}, got {observed_cwd}"
                )

    if expected_branch is not None and observed_ws.get("branch") != expected_branch:
        mismatches.append(
            f"branch_mismatch: expected {expected_branch!r}, "
            f"got {observed_ws.get('branch')!r}"
        )
    if expected_head is not None and observed_ws.get("head") != expected_head:
        mismatches.append(
            f"head_mismatch: expected {expected_head!r}, "
            f"got {observed_ws.get('head')!r}"
        )
    elif (
        expected_kind in {"primary git checkout", "linked worktree"}
        and "head" in expected_ws
        and expected_head is None
        and observed_ws.get("head") is not None
    ):
        mismatches.append(
            f"head_mismatch: expected unborn HEAD (None), got {observed_ws.get('head')!r}"
        )
    if expected_diff is not None and observed_ws.get("diff_sha256") != expected_diff:
        mismatches.append(
            f"diff_sha256_mismatch: expected {expected_diff!r}, "
            f"got {observed_ws.get('diff_sha256')!r}"
        )

    return mismatches
