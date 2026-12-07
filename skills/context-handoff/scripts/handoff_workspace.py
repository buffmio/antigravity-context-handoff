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
MAX_UNTRACKED_FILES_HASHED = 256
MAX_UNTRACKED_FILE_BYTES = 1_048_576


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
    """Stream-hash `git diff HEAD` (or `--cached` + worktree diff for unborn HEAD) with a strict deadline."""
    if not repo_root.is_dir():
        return None
    diff_cmds = (
        [
            ["git", "diff", "--cached", "--no-ext-diff", "--no-textconv"],
            ["git", "diff", "--no-ext-diff", "--no-textconv"],
        ]
        if unborn_head
        else [["git", "diff", "--no-ext-diff", "--no-textconv", "HEAD"]]
    )
    hasher = hashlib.sha256()
    deadline = time.monotonic() + GIT_TIMEOUT_SEC

    for idx, diff_cmd in enumerate(diff_cmds):
        if idx > 0:
            hasher.update(b"\x00WORKTREE_DIFF\x00")
        try:
            proc = subprocess.Popen(
                diff_cmd,
                cwd=str(repo_root),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            return None

        assert proc.stdout is not None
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

        if rc != 0:
            return None

    return hasher.hexdigest()


def hash_git_porcelain(repo_root: Path) -> str | None:
    """Hash `git status --porcelain -z -uall` plus bounded untracked file/symlink contents."""
    if not repo_root.is_dir():
        return None
    proc = run_git(repo_root, ["status", "--porcelain", "-z", "-uall"])
    if not proc or proc.returncode != 0:
        return None
    raw = proc.stdout
    hasher = hashlib.sha256()
    hasher.update(raw.encode("utf-8", errors="replace"))

    untracked_hashed = 0
    entries = raw.split("\x00")
    idx = 0
    while idx < len(entries):
        entry = entries[idx]
        idx += 1
        if not entry or len(entry) < 4:
            continue
        code = entry[:2]
        rel_path = entry[3:]
        # Rename/copy entries consume an extra NUL-separated source path token.
        if code[0] in {"R", "C"} or code[1] in {"R", "C"}:
            idx += 1
            continue
        if code != "??" or untracked_hashed >= MAX_UNTRACKED_FILES_HASHED:
            continue
        candidate = repo_root / rel_path
        hasher.update(b"\x00UNTRACKED:" + rel_path.encode("utf-8", errors="replace") + b":")
        try:
            if candidate.is_symlink():
                hasher.update(
                    b"symlink:" + os.readlink(candidate).encode("utf-8", errors="replace")
                )
                untracked_hashed += 1
            elif candidate.is_file():
                size = candidate.stat().st_size
                if size <= MAX_UNTRACKED_FILE_BYTES:
                    hasher.update(candidate.read_bytes())
                else:
                    hasher.update(f"oversize:{size}".encode("ascii"))
                untracked_hashed += 1
        except OSError:
            hasher.update(b"unreadable")
    return hasher.hexdigest()


def _probe_tracked_repo(base_cwd: Path, raw_path: Path) -> dict[str, Any]:
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = base_cwd / candidate
    resolved = candidate.resolve()
    if not resolved.is_dir():
        return {
            "path": str(resolved),
            "exists": False,
            "workspace_kind": "missing",
            "repo_root": None,
            "repo_name": None,
            "branch": None,
            "head": None,
            "dirty": False,
            "status_summary": "missing",
            "diff_sha256": None,
            "porcelain_sha256": None,
        }
    info = detect_workspace_info(resolved, [resolved])
    return {
        "path": str(resolved),
        "exists": True,
        "workspace_kind": info["workspace_kind"],
        "repo_root": info["repo_root"],
        "repo_name": info["repo_name"],
        "branch": info["branch"],
        "head": info["head"],
        "dirty": info["dirty"],
        "status_summary": info["status_summary"],
        "diff_sha256": info["diff_sha256"],
        "porcelain_sha256": info["porcelain_sha256"],
    }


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
    track_repos: list[Path] | None = None,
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
    dirty_summary: str | None = None
    diff_sha256: str | None = None
    porcelain_sha256: str | None = None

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

            st_proc = run_git(repo_root, ["status", "--porcelain", "-uall"])
            if st_proc and st_proc.returncode == 0:
                all_lines = [ln for ln in st_proc.stdout.splitlines() if ln.strip()]
                dirty = bool(all_lines)
                status_summary = (
                    f"dirty ({len(all_lines)} changed)" if dirty else "clean"
                )
                if dirty:
                    preview = [ln.strip() for ln in all_lines[:8]]
                    if len(all_lines) > 8:
                        preview.append(f"...(+{len(all_lines) - 8} more)")
                    dirty_summary = "; ".join(preview)
            else:
                status_summary = "unknown"

            diff_sha256 = hash_git_diff(repo_root, unborn_head=unborn_head)
            porcelain_sha256 = hash_git_porcelain(repo_root)
        else:
            workspace_kind = "projectless directory"
    else:
        workspace_kind = "projectless directory"

    tracked_repos: list[dict[str, Any]] = []
    seen_tracked: set[str] = set()
    for raw_repo in track_repos or []:
        probed = _probe_tracked_repo(resolved_cwd, raw_repo)
        if probed["path"] not in seen_tracked:
            seen_tracked.add(probed["path"])
            tracked_repos.append(probed)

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

    result: dict[str, Any] = {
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
        "porcelain_sha256": porcelain_sha256,
    }
    if dirty_summary is not None:
        result["dirty_summary"] = dirty_summary
    if tracked_repos:
        result["tracked_repos"] = tracked_repos
    return result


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


_GIT_WORKSPACE_KINDS = frozenset({"primary git checkout", "linked worktree"})


def _compare_git_fingerprints(
    expected: dict[str, Any],
    observed: dict[str, Any],
    *,
    tracked_path: str | None = None,
) -> list[str]:
    """Compare git branch/head/diff/porcelain fingerprints; fail closed on missing git digests."""
    mismatches: list[str] = []
    is_git = expected.get("workspace_kind") in _GIT_WORKSPACE_KINDS

    def _fmt(field: str, detail: str) -> str:
        if tracked_path is not None:
            return f"tracked_repo_mismatch: {tracked_path} {field} {detail}"
        return f"{field}_mismatch: {detail}"

    exp_branch = expected.get("branch")
    if exp_branch is not None and observed.get("branch") != exp_branch:
        mismatches.append(_fmt("branch", f"expected {exp_branch!r}, got {observed.get('branch')!r}"))

    exp_head = expected.get("head")
    if exp_head is not None and observed.get("head") != exp_head:
        mismatches.append(_fmt("head", f"expected {exp_head!r}, got {observed.get('head')!r}"))
    elif (
        is_git
        and "head" in expected
        and exp_head is None
        and observed.get("head") is not None
    ):
        mismatches.append(
            _fmt("head", f"expected unborn HEAD (None), got {observed.get('head')!r}")
        )

    for digest_field in ("diff_sha256", "porcelain_sha256"):
        exp_digest = expected.get(digest_field)
        obs_digest = observed.get(digest_field)
        if exp_digest is not None:
            if obs_digest != exp_digest:
                mismatches.append(
                    _fmt(digest_field, f"expected {exp_digest!r}, got {obs_digest!r}")
                )
        elif is_git and digest_field in expected:
            mismatches.append(
                _fmt(
                    digest_field,
                    f"source fingerprint unavailable (None; observed {obs_digest!r})",
                )
            )

    return mismatches


def _compare_tracked_repos(
    expected_ws: dict[str, Any],
    observed_ws: dict[str, Any],
    observed_cwd: Path,
) -> list[str]:
    expected_list = expected_ws.get("tracked_repos")
    if not isinstance(expected_list, list) or not expected_list:
        return []
    observed_map: dict[str, dict[str, Any]] = {}
    raw_obs = observed_ws.get("tracked_repos")
    if isinstance(raw_obs, list):
        for item in raw_obs:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                observed_map[str(Path(item["path"]).expanduser().resolve())] = item

    mismatches: list[str] = []
    for exp in expected_list:
        if not isinstance(exp, dict) or not isinstance(exp.get("path"), str):
            continue
        exp_path = str(Path(exp["path"]).expanduser().resolve())
        obs = observed_map.get(exp_path) or _probe_tracked_repo(observed_cwd, Path(exp_path))
        if exp.get("exists") is True and obs.get("exists") is not True:
            mismatches.append(f"tracked_repo_mismatch: {exp_path} is missing")
            continue
        exp_kind = exp.get("workspace_kind")
        if exp_kind is not None and obs.get("workspace_kind") != exp_kind:
            mismatches.append(
                f"tracked_repo_mismatch: {exp_path} workspace_kind expected {exp_kind!r}, got {obs.get('workspace_kind')!r}"
            )
        mismatches.extend(_compare_git_fingerprints(exp, obs, tracked_path=exp_path))
    return mismatches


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
        mismatches.extend(_compare_tracked_repos(expected_ws, observed_ws, observed_cwd))
        return mismatches

    if not isinstance(expected_ws, dict):
        return ["missing_workspace_expectations: expected workspace metadata is missing"]

    expected_path_raw = expected_ws.get("cwd")
    expected_kind = expected_ws.get("workspace_kind")
    expected_branch = expected_ws.get("branch")
    expected_head = expected_ws.get("head")
    expected_diff = expected_ws.get("diff_sha256")
    expected_porcelain = expected_ws.get("porcelain_sha256")
    expected_repo_root = expected_ws.get("repo_root")

    has_expectation = any(
        val not in (None, "")
        for val in (
            expected_path_raw,
            expected_kind,
            expected_branch,
            expected_head,
            expected_diff,
            expected_porcelain,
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
                    == str(Path(expected_repo_root).expanduser().resolve())
                )
            )
            if not subdir_ok:
                mismatches.append(
                    f"path_mismatch: expected {exp_resolved}, got {observed_cwd}"
                )

    mismatches.extend(_compare_git_fingerprints(expected_ws, observed_ws))
    mismatches.extend(_compare_tracked_repos(expected_ws, observed_ws, observed_cwd))

    return mismatches
