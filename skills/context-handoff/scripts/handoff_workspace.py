"""Git and workspace fingerprinting, compatibility checks, and destination comparison."""

from __future__ import annotations

import hashlib
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

GIT_TIMEOUT_SEC = 10.0
MAX_UNTRACKED_FILES_HASHED = 256
MAX_UNTRACKED_FILE_BYTES = 16 * 1024 * 1024
_GIT_ENV_STRIP_KEYS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
    }
)
_GIT_WORKSPACE_KINDS = frozenset({"primary git checkout", "linked worktree"})


def _clean_git_env() -> dict[str, str]:
    """Return process env with git repo-override variables stripped and C locale enforced."""
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP_KEYS}
    env["LC_ALL"] = "C"
    return env


def _safe_resolve(raw: str | Path) -> Path | None:
    try:
        return Path(raw).expanduser().resolve()
    except OSError:
        return None


def run_git(cwd: Path, git_args: list[str]) -> subprocess.CompletedProcess[str] | None:
    """Run a bounded git command in cwd, returning None on missing directory or timeout/error."""
    if not cwd.is_dir():
        return None
    try:
        return subprocess.run(
            ["git", *git_args],
            cwd=str(cwd),
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _run_git_bytes(cwd: Path, git_args: list[str]) -> subprocess.CompletedProcess[bytes] | None:
    if not cwd.is_dir():
        return None
    try:
        return subprocess.run(
            ["git", *git_args],
            cwd=str(cwd),
            env=_clean_git_env(),
            capture_output=True,
            timeout=GIT_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def hash_git_diff(repo_root: Path, *, unborn_head: bool) -> str | None:
    """Stream-hash index (`--cached`) and worktree diffs separately so index-only changes are caught."""
    del unborn_head  # `git diff --cached` + `git diff` works uniformly for both unborn and committed HEAD
    if not repo_root.is_dir():
        return None
    diff_cmds = (
        ["git", "diff", "--cached", "--no-ext-diff", "--no-textconv"],
        ["git", "diff", "--no-ext-diff", "--no-textconv"],
    )
    deadline = time.monotonic() + GIT_TIMEOUT_SEC
    clean_env = _clean_git_env()
    part_digests: list[tuple[bytes, int]] = []

    for diff_cmd in diff_cmds:
        part_hasher = hashlib.sha256()
        part_bytes = [0]
        try:
            proc = subprocess.Popen(
                diff_cmd,
                cwd=str(repo_root),
                env=clean_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            return None

        assert proc.stdout is not None
        read_error: list[BaseException] = []

        def _drain(stream: Any, h: Any = part_hasher, counter: list[int] = part_bytes) -> None:
            try:
                while True:
                    chunk = stream.read(65_536)
                    if not chunk:
                        break
                    counter[0] += len(chunk)
                    h.update(chunk)
            except BaseException as exc:  # pragma: no cover - defensive pipe cleanup
                read_error.append(exc)

        reader = threading.Thread(target=_drain, args=(proc.stdout,), daemon=True)
        reader.start()
        try:
            remaining = max(0.0, deadline - time.monotonic())
            rc = proc.wait(timeout=remaining)
            join_remaining = max(0.05, deadline - time.monotonic())
            reader.join(timeout=join_remaining)
            if reader.is_alive():
                raise subprocess.TimeoutExpired(diff_cmd, GIT_TIMEOUT_SEC)
        except (OSError, subprocess.SubprocessError):
            proc.kill()
            proc.wait()
            reader.join(timeout=0.5)
            return None
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass

        if rc != 0 or read_error:
            return None
        part_digests.append((part_hasher.digest(), part_bytes[0]))

    if part_digests[0][1] == 0 and part_digests[1][1] == 0:
        return hashlib.sha256(b"").hexdigest()
    combined = hashlib.sha256()
    combined.update(b"CACHED:")
    combined.update(part_digests[0][0])
    combined.update(b"\x00WORKTREE:")
    combined.update(part_digests[1][0])
    return combined.hexdigest()


def _scan_git_status_and_porcelain(
    repo_root: Path,
) -> tuple[bool, str, str | None, str | None, bool]:
    """Run one `git status --porcelain -z -uall` to compute dirty summary, digest, and coverage flag."""
    proc = _run_git_bytes(
        repo_root, ["-c", "core.quotepath=false", "status", "--porcelain", "-z", "-uall"]
    )
    if not proc or proc.returncode != 0:
        return False, "unknown", None, None, False

    raw = proc.stdout
    hasher = hashlib.sha256()
    hasher.update(raw)
    deadline = time.monotonic() + GIT_TIMEOUT_SEC

    display_lines: list[str] = []
    untracked_hashed = 0
    untracked_truncated = 0
    coverage_incomplete = False
    entries = raw.split(b"\x00")
    idx = 0
    while idx < len(entries):
        entry = entries[idx]
        idx += 1
        if not entry or len(entry) < 4:
            continue
        code = entry[:2].decode("ascii", errors="replace")
        rel_bytes = entry[3:]
        rel_display = rel_bytes.decode("utf-8", errors="replace")

        if code[0] in {"R", "C"} or code[1] in {"R", "C"}:
            src_display = ""
            if idx < len(entries):
                src_display = entries[idx].decode("utf-8", errors="replace")
                idx += 1
            display_lines.append(f"{code} {src_display} -> {rel_display}" if src_display else f"{code} {rel_display}")
            continue

        display_lines.append(f"{code} {rel_display}")
        if code != "??":
            continue
        if untracked_hashed >= MAX_UNTRACKED_FILES_HASHED or time.monotonic() >= deadline:
            untracked_truncated += 1
            coverage_incomplete = True
            continue

        try:
            rel_fs = os.fsdecode(rel_bytes)
            candidate = repo_root / rel_fs
        except (ValueError, OSError):
            hasher.update(b"\x00UNTRACKED:" + rel_bytes + b":unreadable")
            untracked_hashed += 1
            coverage_incomplete = True
            continue

        hasher.update(b"\x00UNTRACKED:" + rel_bytes + b":")
        try:
            if candidate.is_symlink():
                target_bytes = os.fsencode(os.readlink(candidate))
                hasher.update(b"symlink:" + target_bytes)
                untracked_hashed += 1
            elif candidate.is_file():
                size = candidate.stat().st_size
                if size <= MAX_UNTRACKED_FILE_BYTES:
                    file_hasher = hashlib.sha256()
                    total_read = 0
                    timed_out = False
                    with open(candidate, "rb") as fh:
                        while True:
                            if time.monotonic() >= deadline:
                                timed_out = True
                                break
                            chunk = fh.read(65_536)
                            if not chunk:
                                break
                            total_read += len(chunk)
                            file_hasher.update(chunk)
                    if timed_out:
                        coverage_incomplete = True
                        hasher.update(f"timeout:{total_read}:{size}".encode("ascii"))
                    else:
                        hasher.update(
                            f"file:{total_read}:".encode("ascii") + file_hasher.digest()
                        )
                else:
                    coverage_incomplete = True
                    hasher.update(f"oversize:{size}".encode("ascii"))
                untracked_hashed += 1
        except OSError:
            coverage_incomplete = True
            hasher.update(b"unreadable")

    if untracked_truncated > 0:
        hasher.update(f"\x00UNTRACKED_TRUNCATED:{untracked_truncated}".encode("ascii"))

    dirty = bool(display_lines)
    status_summary = f"dirty ({len(display_lines)} changed)" if dirty else "clean"
    dirty_summary: str | None = None
    if dirty:
        preview = [ln.rstrip() for ln in display_lines[:8]]
        if len(display_lines) > 8:
            preview.append(f"...(+{len(display_lines) - 8} more)")
        dirty_summary = "; ".join(preview)

    return dirty, status_summary, dirty_summary, hasher.hexdigest(), coverage_incomplete


def hash_git_porcelain(repo_root: Path) -> str | None:
    """Hash `git status --porcelain -z -uall` plus bounded untracked file/symlink contents."""
    if not repo_root.is_dir():
        return None
    _, _, _, digest, _ = _scan_git_status_and_porcelain(repo_root)
    return digest


def _probe_tracked_repo(base_cwd: Path, raw_path: Path) -> dict[str, Any]:
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = base_cwd / candidate
    resolved = _safe_resolve(candidate)
    if resolved is None or not resolved.is_dir():
        return {
            "path": str(resolved or candidate),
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
        **({"coverage_incomplete": True} if info.get("coverage_incomplete") else {}),
    }


def _resolve_git_path(base: Path, raw: str) -> Path:
    candidate = Path(raw.strip())
    if not candidate.is_absolute():
        candidate = base / candidate
    return _safe_resolve(candidate) or candidate


def detect_workspace_info(
    cwd: Path,
    workspace_roots: list[Path] | None = None,
    *,
    portable_projectless: bool = False,
    track_repos: list[Path] | None = None,
) -> dict[str, Any]:
    """Detect workspace kind, resolved paths, git identity/diff hash, and compatibility."""
    resolved_cwd = _safe_resolve(cwd) or Path(cwd).expanduser()

    resolved_roots: list[Path] = []
    for root in workspace_roots or []:
        r_res = _safe_resolve(root)
        if r_res is not None and r_res not in resolved_roots:
            resolved_roots.append(r_res)

    matching_roots = [r for r in resolved_roots if resolved_cwd.is_relative_to(r)]
    matched_root = (
        max(matching_roots, key=lambda p: len(p.parts)) if matching_roots else None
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
    coverage_incomplete = False
    git_error: str | None = None

    if not resolved_cwd.is_dir():
        workspace_kind = "projectless directory"
    else:
        inside_proc = run_git(resolved_cwd, ["rev-parse", "--is-inside-work-tree"])
        if inside_proc is None:
            workspace_kind = "git error"
            status_summary = "git unavailable or timed out"
            git_error = "git unavailable or timed out"
        elif inside_proc.returncode == 0 and inside_proc.stdout.strip() == "true":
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
                repo_root = _safe_resolve(top_proc.stdout.strip()) or Path(top_proc.stdout.strip())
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

                dirty, status_summary, dirty_summary, porcelain_sha256, coverage_incomplete = (
                    _scan_git_status_and_porcelain(repo_root)
                )
                diff_sha256 = hash_git_diff(repo_root, unborn_head=unborn_head)
            else:
                workspace_kind = "git error"
                status_summary = "git metadata probe failed"
                git_error = "git metadata probe failed"
        elif inside_proc.returncode == 0 and inside_proc.stdout.strip() == "false":
            workspace_kind = "bare git repository"
            status_summary = "bare or .git directory"
            git_error = "inside bare repository or .git directory"
        else:
            stderr_low = (inside_proc.stderr or "").lower()
            if "not a git repository" in stderr_low:
                workspace_kind = "projectless directory"
            elif "dubious ownership" in stderr_low:
                workspace_kind = "git error"
                status_summary = "git dubious ownership (configure safe.directory)"
                git_error = inside_proc.stderr.strip() or "dubious ownership"
            else:
                workspace_kind = "git error"
                status_summary = "git rev-parse failed"
                git_error = inside_proc.stderr.strip() or f"git exited {inside_proc.returncode}"

    tracked_repos: list[dict[str, Any]] = []
    seen_tracked: set[str] = set()
    for raw_repo in track_repos or []:
        probed = _probe_tracked_repo(resolved_cwd, raw_repo)
        if probed["path"] not in seen_tracked:
            seen_tracked.add(probed["path"])
            tracked_repos.append(probed)

    tracked_valid = all(
        item.get("exists") is True and item.get("workspace_kind") in _GIT_WORKSPACE_KINDS
        for item in tracked_repos
    )
    if workspace_kind in _GIT_WORKSPACE_KINDS:
        compatible = matched_root is not None and tracked_valid
    elif workspace_kind == "projectless directory":
        compatible = bool(portable_projectless and resolved_cwd.is_dir() and tracked_valid)
    else:
        compatible = False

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
    if coverage_incomplete:
        result["coverage_incomplete"] = True
    if git_error is not None:
        result["git_error"] = git_error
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
    if kind == "git error":
        return f"needs-compatible-workspace ({ws_info.get('status_summary') or 'git error'})"
    if kind == "bare git repository":
        return "needs-compatible-workspace (bare repository or .git directory)"
    if kind == "linked worktree":
        return "needs-compatible-workspace (linked worktree outside declared workspace roots)"
    if kind == "projectless directory":
        return (
            "needs-compatible-workspace "
            "(projectless; pass --portable-projectless only if input is self-contained)"
        )
    return "needs-compatible-workspace (outside declared workspace roots)"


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

    if expected.get("coverage_incomplete") is True or observed.get("coverage_incomplete") is True:
        mismatches.append(
            _fmt(
                "workspace_coverage",
                "incomplete untracked file scan (exceeded file count, size, or time budget); cannot guarantee full parity",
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
                res = _safe_resolve(item["path"])
                if res is not None:
                    observed_map[str(res)] = item

    mismatches: list[str] = []
    for exp in expected_list:
        if not isinstance(exp, dict) or not isinstance(exp.get("path"), str) or not exp["path"].strip():
            mismatches.append("tracked_repo_mismatch: malformed tracked repository entry")
            continue
        exp_resolved = _safe_resolve(exp["path"])
        if exp_resolved is None:
            mismatches.append(f"tracked_repo_mismatch: unresolvable path {exp['path']!r}")
            continue
        exp_path = str(exp_resolved)
        if exp.get("exists") is not True:
            mismatches.append(f"tracked_repo_mismatch: {exp_path} source repo is missing or invalid")
            continue
        obs = observed_map.get(exp_path) or _probe_tracked_repo(observed_cwd, exp_resolved)
        if obs.get("exists") is not True:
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
    observed_cwd = _safe_resolve(observed_ws.get("cwd", ""))
    if observed_cwd is None:
        return [f"destination_directory_unresolvable: {observed_ws.get('cwd')!r}"]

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

    if not observed_cwd.is_dir():
        mismatches.append(f"destination_directory_missing: {observed_cwd}")

    if expected_kind and observed_ws.get("workspace_kind") != expected_kind:
        mismatches.append(
            f"workspace_kind_mismatch: expected {expected_kind!r}, "
            f"got {observed_ws.get('workspace_kind')!r}"
        )

    if (
        expected_ws.get("compatible") is True
        and observed_ws.get("workspace_roots")
        and observed_ws.get("compatible") is False
    ):
        mismatches.append(
            "workspace_compatibility_mismatch: observed workspace is outside declared workspace roots"
        )

    if expected_path_raw:
        exp_resolved = _safe_resolve(expected_path_raw)
        if exp_resolved is None:
            mismatches.append(f"expected_path_unresolvable: {expected_path_raw!r}")
        elif observed_cwd != exp_resolved:
            matched_root_str = observed_ws.get("matched_root")
            exp_repo_res = _safe_resolve(expected_repo_root) if expected_repo_root else None
            subdir_ok = (
                observed_ws.get("workspace_kind") in _GIT_WORKSPACE_KINDS
                and bool(observed_ws.get("compatible"))
                and matched_root_str is not None
                and exp_resolved.is_relative_to(Path(matched_root_str))
                and exp_resolved.exists()
                and (
                    expected_repo_root is None
                    or (exp_repo_res is not None and observed_ws.get("repo_root") == str(exp_repo_res))
                )
            )
            if not subdir_ok:
                mismatches.append(
                    f"path_mismatch: expected {exp_resolved}, got {observed_cwd}"
                )

    mismatches.extend(_compare_git_fingerprints(expected_ws, observed_ws))
    mismatches.extend(_compare_tracked_repos(expected_ws, observed_ws, observed_cwd))

    return mismatches
