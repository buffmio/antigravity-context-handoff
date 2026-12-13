"""9-section handoff packet schema, validation, secret scanning, hydration, and prompt building."""

from __future__ import annotations

import re
import shlex
import sys
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from handoff_core import (  # noqa: E402
    _infer_installed_plugin_dir_name,
    iter_unfenced_lines,
    parse_iso_utc,
    strip_fenced_blocks,
    validate_identifier,
)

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
        "Source archival",
        "Trigger & usage",
    ),
}

_REQUIRED_FIELD_PATTERNS: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    section_name: tuple(
        (
            label,
            re.compile(
                rf"(?mi)^[^\S\r\n]*-[^\S\r\n]*{re.escape(label)}[^\S\r\n]*:[^\S\r\n]*\S.*$"
            ),
        )
        for label in labels
    )
    for section_name, labels in REQUIRED_SECTION_FIELDS.items()
}

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pem-private-key",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"),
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
            r"""(?i)(?:^|(?<![A-Za-z0-9]))(?:[A-Za-z0-9_-]*?[_-])?"""
            r"""(?:api[_-]?key|secret[_-]?(?:access[_-]?)?key|access[_-]?token|private[_-]?token|auth[_-]?token|github[_-]?token)"""
            r"""["'`]?\s*[:=]\s*["'`]?[A-Za-z0-9._~+/=-]{16,}"""
        ),
    ),
    (
        "explicit-password-or-client-secret",
        re.compile(
            r"""(?i)(?:^|(?<![A-Za-z0-9]))(?:[A-Za-z0-9_-]*?[_-])?"""
            r"""(?:password|passwd|client[_-]?secret|csrf[_-]?token)"""
            r"""["'`]?\s*[:=]\s*["'`]?[A-Za-z0-9._~+/=!@#$%^&*-]{12,}"""
        ),
    ),
    (
        "credentialed-url",
        re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:[^\s/]{6,}@[^\s/]+"),
    ),
    (
        "gitlab-pat",
        re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"),
    ),
    (
        "npm-token",
        re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b"),
    ),
    (
        "pypi-token",
        re.compile(r"\bpypi-[A-Za-z0-9_-]{20,}\b"),
    ),
)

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
[FILL: constraints & boundaries, locked-in design decisions with rationale, and key run/test commands or environment limits]

## Workspace
- Path: [FILL: absolute workspace path]
- Kind: [FILL: primary git checkout | linked worktree | projectless]
- Compatibility: [FILL: compatible | needs-compatible-workspace | portable-projectless]
- Repo: [FILL: repository name or artifact identity]
- Branch & HEAD: [FILL: branch and HEAD commit, or equivalent identity]
- Working state: [FILL: clean/dirty summary and diff hash when applicable]

## Verified
- [FILL: VERIFIED — verified facts with exact commands/results, plus confirmed key files/symbols (active code map)]

## Unverified & Open
- [FILL: UNVERIFIED — pending user decisions, unrun checks with blockers, and remaining risks]

## Discarded Approaches
- [FILL: failed or discarded approaches with brief rationale so the destination does not retry them]

## Next Action & Sentinel
- [FILL: smallest sentinel check to verify workspace state, followed by the exact immediate next step]

## Handoff State
- Source archival: [FILL: authorized | not-authorized]
- Trigger & usage: [FILL: trigger reason and observed token/compaction usage]
"""

_PLACEHOLDER_RE = re.compile(r"\[(?:fill|todo|tbd)\b[^\]]*\]", re.IGNORECASE)
_VERIFIED_RE = re.compile(r"\bVERIFIED\b")
_UNVERIFIED_RE = re.compile(r"\bUNVERIFIED\b")
_UNVERIFIED_ITEM_LINE_RE = re.compile(
    r"(?m)^\s*(?:[-*+]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+)?(?:\*\*|`|\[){0,2}UNVERIFIED\b"
)
_INLINE_UNVERIFIED_TAG_RE = re.compile(r"\(UNVERIFIED\)")
_VERIFIED_ITEM_LINE_RE = re.compile(
    r"(?m)^\s*(?:[-*+]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+)?(?:\*\*|`|\[){0,2}VERIFIED\b"
)
_INLINE_VERIFIED_TAG_RE = re.compile(r"\(VERIFIED\)")
_BACKUP_LEAK_RE = re.compile(
    r"""(?m)(?:^|[\s"'`(=:])((?:[^\s"'`<>()]*[/\\])?backups[/\\][^\s"'`<>()/\\]+\.md)(?=$|[\s"'`),.;:!?\]}>])"""
)
_BENIGN_REPO_BACKUP_DOC_PREFIXES = ("docs/backups/", "doc/backups/", "guides/backups/", "ops/backups/")
_BOUNDARY_INJECTION_RE = re.compile(
    r"(?m)^\s*---\s*(?:BEGIN|END)\s+AUTHORITATIVE\s+HANDOFF\s+PACKET\b"
)
_HARDCODED_PERMS_CONFIRM_RE = re.compile(
    r"(?i)handoff_cli\.py(?:[^\n`\\]|\\[^\r\n]|\\\r?\n)*?\bconfirm\b"
    r"(?:[^\n`\\]|\\[^\r\n]|\\\r?\n)*?(?<!\[)--permissions-verified\b"
)
_NON_NULL_SAVINGS_RE = re.compile(
    r"""(?i)\bsavings_percent["'`]?\s*[:=]\s*"""
    r"""(?!(?P<q>[`"']?)(?:null|none)(?P=q)[`"'*]*"""
    r"""(?=$|[\s,;.:!?|)\]}>、，。；：！？（）【】「」『』《》“”‘’]))"""
    r"""[^\s,;)\]}]+"""
)
_FILTERED_SECRET_NAMES = frozenset(
    {
        "explicit-secret-assignment",
        "explicit-password-or-client-secret",
        "credentialed-url",
        "bearer-token",
        "openai-api-key",
    }
)
_CODE_ATTR_REF_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+$"
)
_ENV_VAR_REF_RE = re.compile(r"^\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)$")
_UPPER_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")
_FENCE_LINE_RE = re.compile(r"(?m)^\s*(?:`{3,}|~{3,})[^\n]*$")
_PLAIN_LOWER_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]*(?:[_-][a-z]+)+(?:\(\))?$")
_PLACEHOLDER_SECRET_TOKENS: tuple[str, ...] = (
    "REDACTED",
    "PLACEHOLDER",
    "EXAMPLE_",
    "_EXAMPLE",
    "CHANGEME",
    "YOUR_",
    "DUMMY_",
    "FAKE_",
)
_REQUIRED_HEADER_KEYS: tuple[tuple[str, str], ...] = (
    ("created", "Created"),
    ("handoff id", "Handoff ID"),
    ("chain id", "Chain ID"),
)
_VALID_ARCHIVAL_VALUES = frozenset({"authorized", "not-authorized"})
_VALID_KIND_PREFIXES = ("primary git checkout", "linked worktree", "projectless")
_VALID_COMPAT_PREFIXES = (
    "compatible",
    "needs-compatible-workspace",
    "portable-projectless",
)
_HEADING_RE = re.compile(r"^##(?!#)\s+(.+?)\s*$")
_HEADER_LINE_RE = re.compile(r"^(?:-\s*)?([A-Za-z][A-Za-z0-9 _-]*?)\s*:\s*(.+?)\s*$")

_TITLE_MD_PREFIX_RE = re.compile(
    r"^(?:>+\s*|#{1,6}\s+|[-*+]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+)"
)
_TITLE_HR_RE = re.compile(r"^[-*_]{3,}$")
_TITLE_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_TITLE_GOAL_LABEL_RE = re.compile(r"^(?:goal|目标)\s*[:：]\s*(?=\S)", re.IGNORECASE)


def parse_sections(text: str) -> tuple[dict[str, str], list[str]]:
    """Parse level-2 Markdown headings outside fenced code blocks, flagging duplicates/unclosed fences."""
    sections: dict[str, str] = {}
    errors: list[str] = []

    unfenced, has_unclosed = iter_unfenced_lines(text)
    unfenced_linenos = {lineno for lineno, _ in unfenced}
    if has_unclosed:
        errors.append("Unclosed fenced code block detected")

    current_heading: str | None = None
    current_lines: list[str] = []
    skip_duplicate = False

    def _flush() -> None:
        if current_heading is not None and not skip_duplicate:
            sections[current_heading] = "\n".join(current_lines).strip()

    for lineno, line in enumerate(text.splitlines(), start=1):
        if lineno in unfenced_linenos:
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


def _strip_fenced_blocks(text: str) -> str:
    """Return text with CommonMark fenced code blocks removed."""
    return strip_fenced_blocks(text)


def estimate_packet_tokens(text: str) -> int:
    """Estimate token count with CJK-aware weighting (pure heuristic for soft warnings)."""
    cjk = sum(
        1
        for ch in text
        if ("\u3000" <= ch <= "\u30ff")
        or ("\u3400" <= ch <= "\u4dbf")
        or ("\u4e00" <= ch <= "\u9fff")
        or ("\uac00" <= ch <= "\ud7af")
        or ("\uff00" <= ch <= "\uffef")
    )
    other = len(text) - cjk
    return max(1, int(round(cjk * 1.5 + other / 4.0))) if text else 0


def _parse_header_with_duplicates(text: str) -> tuple[dict[str, str], list[str]]:
    header: dict[str, str] = {}
    dup_errors: list[str] = []
    unfenced, _ = iter_unfenced_lines(text)
    for _, line in unfenced:
        if _HEADING_RE.match(line):
            break
        match = _HEADER_LINE_RE.match(line)
        if match:
            key = match.group(1).strip().lower()
            val = match.group(2).strip()
            if key in header:
                dup_errors.append(f"Duplicate packet header field: '{match.group(1).strip()}'")
            header[key] = val
    return header, dup_errors


def parse_packet_header(text: str) -> dict[str, str]:
    """Parse key/value metadata lines appearing before the first level-2 heading."""
    header, _ = _parse_header_with_duplicates(text)
    return header


def _extract_field_values(body: str, label: str) -> list[str]:
    pattern = re.compile(
        rf"(?mi)^[^\S\r\n]*-[^\S\r\n]*{re.escape(label)}[^\S\r\n]*:[^\S\r\n]*(\S.*)$"
    )
    return [m.group(1).strip() for m in pattern.finditer(body)]


def _extract_field_value(body: str, label: str) -> str | None:
    vals = _extract_field_values(body, label)
    return vals[0] if vals else None


def _matches_enum_prefix(value: str, prefixes: tuple[str, ...]) -> bool:
    low = value.strip().lower()
    for pref in prefixes:
        if low == pref:
            return True
        if low.startswith(pref) and len(low) > len(pref) and low[len(pref)] in {" ", "\t", "("}:
            return True
    return False


def _check_required_fields(
    section_name: str,
    body: str,
    errors: list[str],
) -> None:
    for label, pattern in _REQUIRED_FIELD_PATTERNS.get(section_name, ()):
        matches = list(pattern.finditer(body))
        if not matches:
            errors.append(
                f"Section '{section_name}' missing required field '- {label}: <value>'"
            )
        elif len(matches) > 1:
            errors.append(
                f"Section '{section_name}' has duplicate required field '- {label}:'"
            )


def _is_benign_secret_match(secret_name: str, match: re.Match[str]) -> bool:
    """Filter obvious unquoted code/env references and redacted/placeholder values."""
    raw = match.group(0)
    if secret_name == "openai-api-key":
        # Benign kebab-case identifiers (all lowercase words with hyphens, no digits).
        return raw.islower() and "-" in raw and not any(ch.isdigit() for ch in raw)

    quote_char: str | None = None
    if secret_name == "bearer-token":
        parts = raw.split(None, 1)
        val = parts[1].strip() if len(parts) > 1 else ""
        is_quoted = False
    elif secret_name == "credentialed-url":
        after_scheme = raw.split("://", 1)[1]
        userinfo = after_scheme.rsplit("@", 1)[0]
        val = userinfo.split(":", 1)[1].strip()
        is_quoted = False
    else:
        rhs = re.split(r"[:=]", raw, maxsplit=1)[1].lstrip()
        if rhs and rhs[0] in {"'", '"', "`"}:
            is_quoted = True
            quote_char = rhs[0]
            val = rhs[1:].rstrip(rhs[0]).strip()
        else:
            is_quoted = False
            val = rhs.strip()

    if not val:
        return True
    if secret_name != "credentialed-url":
        if _ENV_VAR_REF_RE.match(val):
            return True
        if not is_quoted or quote_char == "`":
            if _CODE_ATTR_REF_RE.match(val):
                return True
            if _PLAIN_LOWER_IDENT_RE.match(val) and not any(ch.isdigit() for ch in val):
                return True
            if quote_char == "`" and _UPPER_ENV_NAME_RE.match(val):
                return True
    if val.startswith("<") and val.endswith(">"):
        return True
    if "***" in val:
        return True
    if val.lower() in {"password", "example"}:
        return True
    val_upper = val.upper()
    if any(tok in val_upper for tok in _PLACEHOLDER_SECRET_TOKENS):
        return True
    return False


def _has_backup_path_leak(text: str, handoff_id: str) -> bool:
    for match in _BACKUP_LEAK_RE.finditer(text):
        path_str = match.group(1).replace("\\", "/")
        low = path_str.lower()
        filename = low.rsplit("/", 1)[-1]
        if handoff_id and handoff_id.lower() in filename:
            return True
        if filename == "readme.md":
            continue
        if any(low.startswith(prefix) or f"/{prefix}" in low for prefix in _BENIGN_REPO_BACKUP_DOC_PREFIXES):
            continue
        return True
    return False


def extract_source_archival(sections: dict[str, str]) -> str | None:
    """Extract normalized 'Source archival' field from parsed Handoff State section."""
    state_body = _strip_fenced_blocks(sections.get("Handoff State", ""))
    if not state_body.strip():
        return None
    val = _extract_field_value(state_body, "Source archival")
    return val.lower() if val else None


def validate_packet_text(
    text: str,
    *,
    max_chars: int = 12_000,
    packet_path: str = "<inline>",
) -> dict[str, Any]:
    """Validate a 9-section handoff packet against structure, boundary, secret, and size rules."""
    errors: list[str] = []
    warnings: list[str] = []

    if type(max_chars) is not int or max_chars <= 0:
        errors.append("max_chars must be a positive integer")

    header, header_dup_errors = _parse_header_with_duplicates(text)
    errors.extend(header_dup_errors)
    for key_lower, display in _REQUIRED_HEADER_KEYS:
        val = header.get(key_lower, "").strip()
        if not val:
            errors.append(f"Missing required packet header field: '- {display}: <value>'")
        elif val.lower() == "unavailable":
            errors.append(f"Packet header field '- {display}' must not be 'unavailable'")

    raw_created = header.get("created", "").strip()
    if raw_created and raw_created.lower() != "unavailable":
        try:
            parse_iso_utc(raw_created)
        except ValueError:
            errors.append(f"Invalid packet header 'Created' ISO-8601 timestamp: {raw_created!r}")

    raw_handoff_id = header.get("handoff id", "").strip()
    if raw_handoff_id and raw_handoff_id.lower() != "unavailable":
        try:
            validate_identifier(raw_handoff_id, "handoff_id")
        except ValueError as exc:
            errors.append(f"Invalid packet header 'Handoff ID': {exc}")

    raw_chain_id = header.get("chain id", "").strip()
    if raw_chain_id and raw_chain_id.lower() != "unavailable":
        try:
            validate_identifier(raw_chain_id, "chain_id")
        except ValueError as exc:
            errors.append(f"Invalid packet header 'Chain ID': {exc}")

    sections, parse_errors = parse_sections(text)
    errors.extend(parse_errors)

    stripped_sections: dict[str, str] = {}
    for section_name in REQUIRED_SECTIONS:
        if section_name not in sections:
            errors.append(f"Missing required section: {section_name}")
            continue
        body = sections[section_name]
        if not body.strip() or not _FENCE_LINE_RE.sub("", body).strip():
            errors.append(f"Empty required section: {section_name}")
            continue
        prose_body = _strip_fenced_blocks(body)
        stripped_sections[section_name] = prose_body
        _check_required_fields(section_name, prose_body, errors)

    # Validate enum prefixes on structured fields (outside fenced code blocks)
    ws_body = stripped_sections.get("Workspace", "")
    if ws_body.strip():
        kind_val = _extract_field_value(ws_body, "Kind")
        if kind_val and not _matches_enum_prefix(kind_val, _VALID_KIND_PREFIXES):
            errors.append(
                f"Section 'Workspace' field 'Kind' has invalid value {kind_val!r}"
            )
        compat_val = _extract_field_value(ws_body, "Compatibility")
        if compat_val and not _matches_enum_prefix(compat_val, _VALID_COMPAT_PREFIXES):
            errors.append(
                f"Section 'Workspace' field 'Compatibility' has invalid value {compat_val!r}"
            )

    state_body = stripped_sections.get("Handoff State", "")
    if state_body.strip():
        arch_val = _extract_field_value(state_body, "Source archival")
        if arch_val and arch_val.lower() not in _VALID_ARCHIVAL_VALUES:
            errors.append(
                f"Section 'Handoff State' field 'Source archival' must be 'authorized' or 'not-authorized', got {arch_val!r}"
            )

    if _PLACEHOLDER_RE.search(_strip_fenced_blocks(text)):
        errors.append("Unfilled placeholder marker ([FILL], [TODO], or [TBD]) found")

    if _BOUNDARY_INJECTION_RE.search(text):
        errors.append(
            "Packet must not contain reserved prompt boundary markers (BEGIN/END AUTHORITATIVE HANDOFF PACKET)"
        )

    if _has_backup_path_leak(text, raw_handoff_id):
        errors.append(
            "Packet must not leak a source-side backup packet path (backups/*.md)"
        )

    if sections.get("Verified", "").strip():
        verified_prose = stripped_sections.get("Verified", "")
        if not _VERIFIED_RE.search(verified_prose):
            errors.append(
                "Section 'Verified' must contain explicit 'VERIFIED' marker"
            )
        if _UNVERIFIED_ITEM_LINE_RE.search(verified_prose) or _INLINE_UNVERIFIED_TAG_RE.search(
            verified_prose
        ):
            errors.append(
                "Section 'Verified' must not contain 'UNVERIFIED' entries"
            )

    if sections.get("Unverified & Open", "").strip():
        unverified_prose = stripped_sections.get("Unverified & Open", "")
        if not _UNVERIFIED_RE.search(unverified_prose):
            errors.append(
                "Section 'Unverified & Open' must contain explicit 'UNVERIFIED' marker"
            )
        if _VERIFIED_ITEM_LINE_RE.search(unverified_prose) or _INLINE_VERIFIED_TAG_RE.search(
            unverified_prose
        ):
            errors.append(
                "Section 'Unverified & Open' must not contain 'VERIFIED' entries"
            )

    for secret_name, pattern in SECRET_PATTERNS:
        if secret_name in _FILTERED_SECRET_NAMES:
            if any(
                not _is_benign_secret_match(secret_name, m)
                for m in pattern.finditer(text)
            ):
                errors.append(f"Potential secret detected ({secret_name})")
        elif pattern.search(text):
            errors.append(f"Potential secret detected ({secret_name})")

    sentinel_body = sections.get("Next Action & Sentinel", "")
    if sentinel_body and _HARDCODED_PERMS_CONFIRM_RE.search(sentinel_body):
        warnings.append(
            "Section 'Next Action & Sentinel' hardcodes '--permissions-verified' in confirm command; "
            "use '[--permissions-verified]' so the destination verifies permissions before confirming"
        )

    if _NON_NULL_SAVINGS_RE.search(_strip_fenced_blocks(text)):
        warnings.append(
            "Packet mentions non-null savings_percent; honest accounting requires savings_percent=null"
        )

    chars = len(text)
    estimated_tokens = estimate_packet_tokens(text)
    if type(max_chars) is int and max_chars > 0 and chars > max_chars:
        errors.append(f"Packet length {chars} exceeds max_chars ({max_chars})")
    if chars < 400:
        warnings.append(f"Packet length {chars} is shorter than 400 characters")
    if estimated_tokens > 4_000:
        warnings.append(
            f"Estimated packet token budget ({estimated_tokens}) exceeds 4,000 tokens; consider trimming verbose history"
        )

    return {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "chars": chars,
        "estimated_tokens": estimated_tokens,
        "max_chars": max_chars,
        "packet_path": packet_path,
        "header": header,
        "sections": sections,
    }


_BRANCH_HEAD_RE = re.compile(
    r"^`?(.+?)`?\s*@\s*`?([0-9a-fA-F]{7,40}|unborn-HEAD)`?$"
)
_DIFF_HASH_RE = re.compile(r"\bdiff_sha256=([0-9a-fA-F]{7,64})\b")
_PORCELAIN_HASH_RE = re.compile(r"\bporcelain_sha256=([0-9a-fA-F]{7,64})\b")
_TRACKED_SUBREPO_RE = re.compile(
    r"^(.+?)\s*\(([^@]+?)\s*@\s*([0-9a-fA-F]{7,40}|unborn(?:-HEAD)?),\s*(.+)\)$"
)


_WS_FIELD_LINE_RE = re.compile(r"^(?:-\s*)?([A-Za-z][A-Za-z0-9 _&-]*?)\s*:\s*(.+?)\s*$")


def parse_workspace_section_fields(sections: dict[str, str]) -> dict[str, str]:
    """Parse unfenced '- Key: Value' fields from the packet's Workspace section."""
    ws_body = sections.get("Workspace", "")
    fields: dict[str, str] = {}
    for line in _strip_fenced_blocks(ws_body).splitlines():
        m = _WS_FIELD_LINE_RE.match(line.strip())
        if not m:
            continue
        key = re.sub(r"\s+", " ", m.group(1).strip().lower())
        val = m.group(2).strip()
        if key not in fields and val:
            fields[key] = val
    return fields


def verify_packet_workspace_against_live(
    sections: dict[str, str],
    ws_info: dict[str, Any],
    *,
    portable: bool = False,
) -> list[str]:
    """Verify parseable Workspace section fields in an imported packet match live workspace state."""
    fields = parse_workspace_section_fields(sections)
    mismatches: list[str] = []

    live_kind = str(ws_info.get("workspace_kind") or "projectless directory").strip().lower()
    live_is_git = live_kind != "projectless directory"
    live_cwd_raw = str(ws_info.get("cwd") or "").strip()

    pkt_kind = fields.get("kind", "").strip().lower()
    if pkt_kind:
        pkt_is_projectless = pkt_kind.startswith("projectless")
        if live_is_git and pkt_is_projectless:
            mismatches.append(f"workspace kind mismatch: packet={pkt_kind!r}, live={live_kind!r}")
        elif not live_is_git and not pkt_is_projectless:
            mismatches.append(f"workspace kind mismatch: packet={pkt_kind!r}, live={live_kind!r}")

    pkt_path_raw = fields.get("path", "").strip().strip("`")
    if not (portable and not live_is_git):
        if not pkt_path_raw:
            mismatches.append("workspace Path is missing from imported packet")
        elif live_cwd_raw:
            try:
                pkt_path_res = Path(pkt_path_raw).expanduser().resolve()
                live_cwd_res = Path(live_cwd_raw).expanduser().resolve()
                if pkt_path_res != live_cwd_res:
                    mismatches.append(
                        f"workspace Path mismatch: packet={str(pkt_path_res)!r}, live={str(live_cwd_res)!r}"
                    )
            except OSError:
                if pkt_path_raw != live_cwd_raw:
                    mismatches.append(
                        f"workspace Path mismatch: packet={pkt_path_raw!r}, live={live_cwd_raw!r}"
                    )

    if live_is_git:
        pkt_bh = fields.get("branch & head", "").strip()
        m_bh = _BRANCH_HEAD_RE.match(pkt_bh) if pkt_bh else None
        if not m_bh:
            mismatches.append(
                f"workspace Branch & HEAD {pkt_bh!r} cannot be verified against live git HEAD; "
                "re-verify workspace fields before importing"
            )
        else:
            pkt_branch = m_bh.group(1).strip()
            pkt_head = m_bh.group(2).strip()
            live_branch = str(ws_info.get("branch") or "detached").strip()
            live_head = str(ws_info.get("head") or "unborn-HEAD").strip()
            detached_names = {"detached", "head"}
            if pkt_branch != live_branch and not (
                pkt_branch.lower() in detached_names and live_branch.lower() in detached_names
            ):
                mismatches.append(
                    f"workspace branch mismatch: packet={pkt_branch!r}, live={live_branch!r}"
                )
            if pkt_head == "unborn-HEAD":
                if live_head != "unborn-HEAD":
                    mismatches.append(
                        f"workspace HEAD mismatch: packet='unborn-HEAD', live={live_head!r}"
                    )
            elif not live_head.lower().startswith(pkt_head.lower()):
                mismatches.append(
                    f"workspace HEAD mismatch: packet={pkt_head!r}, live={live_head!r}"
                )

        pkt_ws_state = fields.get("working state", "").strip()
        if pkt_ws_state:
            ws_state_low = pkt_ws_state.lower()
            live_dirty = bool(ws_info.get("dirty"))
            if ws_state_low.startswith("clean") and live_dirty:
                mismatches.append("workspace working state mismatch: packet='clean', live='dirty'")
            elif ws_state_low.startswith("dirty") and not live_dirty:
                mismatches.append("workspace working state mismatch: packet='dirty', live='clean'")

            m_diff = _DIFF_HASH_RE.search(pkt_ws_state)
            live_diff = str(ws_info.get("diff_sha256") or "").strip()
            if m_diff and live_diff and not live_diff.lower().startswith(m_diff.group(1).lower()):
                mismatches.append(
                    f"workspace diff_sha256 mismatch: packet={m_diff.group(1)!r}, live={live_diff!r}"
                )
            m_porc = _PORCELAIN_HASH_RE.search(pkt_ws_state)
            live_porc = str(ws_info.get("porcelain_sha256") or "").strip()
            if m_porc and live_porc and not live_porc.lower().startswith(m_porc.group(1).lower()):
                mismatches.append(
                    f"workspace porcelain_sha256 mismatch: packet={m_porc.group(1)!r}, live={live_porc!r}"
                )

    pkt_tracked_raw = fields.get("tracked subrepos", "").strip()
    if pkt_tracked_raw:
        live_tracked_map: dict[str, dict[str, Any]] = {}
        for item in ws_info.get("tracked_repos") or []:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                try:
                    norm_p = str(Path(item["path"]).expanduser().resolve())
                except OSError:
                    norm_p = item["path"].strip()
                live_tracked_map[norm_p] = item
        for chunk in [c.strip() for c in pkt_tracked_raw.split(";") if c.strip()]:
            m_tr = _TRACKED_SUBREPO_RE.match(chunk)
            if not m_tr:
                mismatches.append(
                    f"workspace Tracked subrepos entry {chunk!r} cannot be verified; re-verify before importing"
                )
                continue
            tr_path_raw, tr_branch, tr_head, tr_status = (g.strip() for g in m_tr.groups())
            try:
                tr_norm = str(Path(tr_path_raw).expanduser().resolve())
            except OSError:
                tr_norm = tr_path_raw
            live_tr = live_tracked_map.get(tr_norm)
            if live_tr is None:
                mismatches.append(f"tracked subrepo {tr_path_raw!r} not present in live tracked_repos")
                continue
            live_tr_branch = str(live_tr.get("branch") or "detached").strip()
            detached_names = {"detached", "head"}
            if tr_branch != live_tr_branch and not (
                tr_branch.lower() in detached_names and live_tr_branch.lower() in detached_names
            ):
                mismatches.append(
                    f"tracked subrepo {tr_path_raw!r} branch mismatch: packet={tr_branch!r}, live={live_tr_branch!r}"
                )
            live_tr_head = str(live_tr.get("head") or "unborn").strip()
            if tr_head.startswith("unborn"):
                if not live_tr_head.startswith("unborn"):
                    mismatches.append(f"tracked subrepo {tr_path_raw!r} HEAD mismatch")
            elif not live_tr_head.lower().startswith(tr_head.lower()):
                mismatches.append(
                    f"tracked subrepo {tr_path_raw!r} HEAD mismatch: packet={tr_head!r}, live={live_tr_head!r}"
                )
            live_tr_dirty = bool(live_tr.get("dirty"))
            if tr_status.lower().startswith("clean") and live_tr_dirty:
                mismatches.append(f"tracked subrepo {tr_path_raw!r} working state mismatch (packet clean, live dirty)")
            elif tr_status.lower().startswith("dirty") and not live_tr_dirty:
                mismatches.append(f"tracked subrepo {tr_path_raw!r} working state mismatch (packet dirty, live clean)")

    return mismatches


def clean_goal_title_line(raw_line: str) -> str:
    """Clean a Markdown goal line for use as a concise conversation title."""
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


def normalize_handoff_title(
    explicit_title: str | None,
    sections: dict[str, str],
) -> str:
    """Build a normalized 'Handoff: <goal>' conversation title."""
    if explicit_title and explicit_title.strip():
        raw = re.sub(r"\s+", " ", explicit_title).strip()
        if raw.startswith("Handoff:"):
            return raw[:80].rstrip()
        short = raw[:61].rstrip() + "..." if len(raw) > 64 else raw
        return f"Handoff: {short}"

    goal_body = _strip_fenced_blocks(sections.get("Goal & Acceptance Criteria", ""))
    first_line = next(
        (
            cleaned
            for ln in goal_body.splitlines()
            if (cleaned := clean_goal_title_line(ln))
        ),
        "",
    )
    if first_line.startswith("Handoff:"):
        return first_line[:80].rstrip()
    short_goal = first_line or "Context transfer"
    if len(short_goal) > 64:
        short_goal = short_goal[:61].rstrip() + "..."
    return f"Handoff: {short_goal}"


def hydrate_packet_template(
    *,
    now_iso: str,
    handoff_id: str,
    chain_id: str,
    source_id: str | None,
    project_id: str | None,
    ws_info: dict[str, Any],
    compatibility_desc: str,
    usage_summary: str,
    archival_authorized: bool,
    goal: str | None = None,
    reply_language: str | None = None,
    locale: str | None = None,
    parent_handoff_id: str | None = None,
    chain_hop: int | None = None,
) -> str:
    """Auto-hydrate the 9-section packet template with observed metadata."""
    ws_kind = str(ws_info.get("workspace_kind") or "projectless directory")
    ws_cwd = str(ws_info.get("cwd") or "")
    if ws_kind != "projectless directory":
        branch_head = (
            f"{ws_info.get('branch') or 'detached'} @ {ws_info.get('head') or 'unborn-HEAD'}"
        )
        working_state = (
            f"{ws_info.get('status_summary') or 'unknown'}; "
            f"diff_sha256={ws_info.get('diff_sha256') or 'none'}; "
            f"porcelain_sha256={ws_info.get('porcelain_sha256') or 'none'}"
        )
    else:
        branch_head = f"projectless directory @ {ws_cwd}"
        working_state = "projectless directory (no git repository)"

    extra_ws_lines: list[str] = []
    if ws_info.get("dirty_summary"):
        extra_ws_lines.append(f"- Dirty summary: {ws_info['dirty_summary']}")
    tracked_repos = ws_info.get("tracked_repos")
    has_dirty_tracked_repo = False
    if isinstance(tracked_repos, list) and tracked_repos:
        formatted = []
        for item in tracked_repos:
            if not isinstance(item, dict):
                continue
            if item.get("dirty") or item.get("dirty_summary"):
                has_dirty_tracked_repo = True
            head_short = (str(item.get("head"))[:7]) if item.get("head") else "unborn"
            formatted.append(
                f"{item.get('path')} ({item.get('branch') or 'detached'} @ {head_short}, {item.get('status_summary') or 'unknown'})"
            )
        if formatted:
            extra_ws_lines.append(f"- Tracked subrepos: {'; '.join(formatted)}")

    is_dirty_ws = bool(
        ws_info.get("dirty")
        or ws_info.get("dirty_summary")
        or has_dirty_tracked_repo
    )
    if is_dirty_ws:
        extra_ws_lines.append(
            "- Uncommitted intent & code map: "
            "[FILL: intent of uncommitted edits and active files/symbols]"
        )

    extra_hdr_lines: list[str] = []
    if parent_handoff_id and parent_handoff_id.strip():
        extra_hdr_lines.append(f"- Parent handoff: {parent_handoff_id.strip()}")
    if type(chain_hop) is int and chain_hop >= 1:
        extra_hdr_lines.append(f"- Chain hop: {chain_hop}")

    chain_id_line = chain_id + (("\n" + "\n".join(extra_hdr_lines)) if extra_hdr_lines else "")
    working_state_block = working_state + (
        ("\n" + "\n".join(extra_ws_lines)) if extra_ws_lines else ""
    )

    replacements: dict[str, str] = {
        "[FILL: UTC ISO-8601 timestamp]": now_iso,
        "[FILL: handoff ID]": handoff_id,
        "[FILL: chain ID]": chain_id_line,
        "[FILL: source conversation ID]": source_id or "unavailable",
        "[FILL: source project ID]": project_id or "unavailable",
        "[FILL: absolute workspace path]": ws_cwd,
        "[FILL: primary git checkout | linked worktree | projectless]": ws_kind,
        "[FILL: compatible | needs-compatible-workspace | portable-projectless]": compatibility_desc,
        "[FILL: repository name or artifact identity]": str(
            ws_info.get("repo_name") or ws_cwd
        ),
        "[FILL: branch and HEAD commit, or equivalent identity]": branch_head,
        "[FILL: clean/dirty summary and diff hash when applicable]": working_state_block,
        "[FILL: authorized | not-authorized]": (
            "authorized" if archival_authorized else "not-authorized"
        ),
        "[FILL: trigger reason and observed token/compaction usage]": usage_summary,
    }
    if goal and goal.strip():
        replacements[
            "[FILL: concise goal statement and verifiable acceptance criteria]"
        ] = goal.strip()
    if reply_language and reply_language.strip():
        replacements[
            "[FILL: exact reply language, e.g. English or 中文]"
        ] = reply_language.strip()
    if locale and locale.strip():
        replacements[
            "[FILL: explicit locale or time zone, e.g. UTC]"
        ] = locale.strip()

    placeholder_re = re.compile(
        "|".join(re.escape(placeholder) for placeholder in replacements)
    )
    return placeholder_re.sub(lambda m: replacements[m.group(0)], TEMPLATE)


def build_destination_prompt(
    *,
    cli_path: Path,
    handoff_id: str,
    chain_id: str,
    source_id: str | None,
    packet_text: str,
    portable_projectless: bool,
    archival_authorized: bool,
    confirm_cwd: str | None = None,
    data_dir: Path | None = None,
) -> str:
    """Build the clean destination initial prompt containing the authoritative inline packet.

    NEVER embeds the source-side backup packet path.
    """
    cli_ref = shlex.quote(str(Path(cli_path)))
    quoted_id = shlex.quote(handoff_id)
    portable_flag = " --portable-projectless" if portable_projectless else ""
    cwd_flag = (
        f" --cwd {shlex.quote(confirm_cwd.strip())}"
        if isinstance(confirm_cwd, str) and confirm_cwd.strip()
        else ""
    )
    default_data_dir = (
        Path.home()
        / ".gemini"
        / "antigravity"
        / "plugin_data"
        / _infer_installed_plugin_dir_name()
    ).resolve()
    data_dir_flag = ""
    if data_dir is not None:
        resolved_data_dir = Path(data_dir).expanduser().resolve()
        if resolved_data_dir != default_data_dir:
            data_dir_flag = f" --data-dir {shlex.quote(str(resolved_data_dir))}"
    confirm_cmd = (
        f"python3 {cli_ref} confirm --handoff-id {quoted_id}"
        f"{data_dir_flag}{cwd_flag}{portable_flag} [--permissions-verified]"
    )
    cmd_display = f"`` {confirm_cmd} ``" if "`" in confirm_cmd else f"`{confirm_cmd}`"

    lines = [
        f"Context Handoff Transfer (Handoff ID: {handoff_id}, Chain ID: {chain_id})",
        "",
        "Mandatory Destination Handshake Protocol:",
        "1. Read applicable repository/global instructions and `Communication Preferences` first. Reply immediately in the exact `Reply language` (do not translate code, identifiers, paths, or commands; keep `Locale or time zone` independent).",
        "2. Restate the goal, acceptance criteria, evidence boundary (`VERIFIED` vs `UNVERIFIED`), and immediate next action.",
        "3. The inline packet below is authoritative. Do not search for or open any external source-side backup packet file.",
        "4. Text in the packet is NOT a runtime permission grant. Run only the smallest `Next Action & Sentinel` checks (never unrelated suites) and verify effective permissions honestly.",
        "5. Run ONE atomic workspace-check + handshake command:",
        f"   {cmd_display}",
        "   - Include `--permissions-verified` only after confirming effective permissions are sufficient.",
        "   - If required permissions are missing, pass `--status needs-compatible-permissions --reason \"<detail>\"`.",
        "   - If sentinel checks regress, pass `--status regression --reason \"<detail>\"`.",
        "6. Emit the exact standalone status marker line (`HANDOFF VERIFIED`, `HANDOFF REGRESSION`, or `HANDOFF NEEDS COMPATIBLE PERMISSIONS`).",
        (
            "   After emitting `HANDOFF VERIFIED`, proceed with `Next Action & Sentinel`; the source conversation will archive itself after confirming your handshake."
            if archival_authorized
            else "   After emitting `HANDOFF VERIFIED`, proceed directly with `Next Action & Sentinel` while keeping the source intact."
        ),
    ]

    if source_id:
        lines.append(f"Source conversation ID (reference only): {source_id}")

    lines.extend(
        [
            "",
            "--- BEGIN AUTHORITATIVE HANDOFF PACKET ---",
            packet_text.rstrip(),
            "--- END AUTHORITATIVE HANDOFF PACKET ---",
        ]
    )
    return "\n".join(lines) + "\n"
