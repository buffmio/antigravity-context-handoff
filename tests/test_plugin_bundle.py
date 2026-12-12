from __future__ import annotations

import ast
import json
import os
import re
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_JSON = REPO_ROOT / "plugin.json"
HOOKS_JSON = REPO_ROOT / "hooks.json"
NESTED_HOOKS_JSON = REPO_ROOT / "hooks" / "hooks.json"
LOGO_SVG = REPO_ROOT / "assets" / "logo.svg"
SKILL_MD = REPO_ROOT / "skills" / "context-handoff" / "SKILL.md"
RULES_MD = REPO_ROOT / "rules" / "AGENTS.md"
README_MD = REPO_ROOT / "README.md"
README_ZH_MD = REPO_ROOT / "README.zh-CN.md"
LICENSE_FILE = REPO_ROOT / "LICENSE"
SCRIPTS_DIR = REPO_ROOT / "scripts"
SUPERPOWERS_DIR = REPO_ROOT / ".superpowers"

ALLOWED_PLUGIN_KEYS = frozenset(
    {
        "name",
        "displayName",
        "description",
        "version",
        "logo",
        "suggestedPrompts",
        "author",
        "homepage",
        "repository",
        "license",
        "keywords",
        "disabled",
    }
)
ALLOWED_HOOK_EVENTS = frozenset({"SessionStart", "PreInvocation"})
LOCAL_MODULES = frozenset(
    {
        "handoff_core",
        "handoff_packet",
        "handoff_workspace",
        "handoff_evidence",
        "handoff_state",
        "conversation_bridge",
        "handoff_cli",
    }
)


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _parse_number(raw: str | None) -> float | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if cleaned.endswith("%"):
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


class TestPluginBundle(unittest.TestCase):
    def test_plugin_json_strict_whitelist_v040_and_svg_logo(self) -> None:
        self.assertTrue(PLUGIN_JSON.is_file(), "plugin.json must exist at plugin root")
        data = json.loads(PLUGIN_JSON.read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict)

        unknown_keys = set(data.keys()) - ALLOWED_PLUGIN_KEYS
        self.assertEqual(unknown_keys, set(), f"Disallowed top-level keys: {unknown_keys}")

        self.assertNotIn("$schema", data)
        self.assertEqual(data.get("name"), "context-handoff")
        self.assertIsInstance(data.get("displayName"), str)
        self.assertTrue(data["displayName"].strip())
        self.assertIsInstance(data.get("description"), str)
        self.assertTrue(data["description"].strip())
        self.assertEqual(data.get("version"), "1.1.0")
        self.assertEqual(data.get("license"), "MIT")
        keywords = data.get("keywords")
        self.assertIsInstance(keywords, list)
        self.assertTrue(keywords)
        for keyword in keywords:
            self.assertIsInstance(keyword, str)
            self.assertRegex(keyword, r"^[a-z0-9]+(-[a-z0-9]+)*$")

        prompts = data.get("suggestedPrompts")
        self.assertIsInstance(prompts, list)
        self.assertEqual(len(prompts), 3)
        for prompt in prompts:
            self.assertIsInstance(prompt, str)
            self.assertTrue(prompt.strip())

        self.assertEqual(data.get("logo"), "assets/logo.svg")
        self.assertTrue(LOGO_SVG.is_file(), "assets/logo.svg must exist")

        svg_text = LOGO_SVG.read_text(encoding="utf-8")
        root = ET.fromstring(svg_text)
        self.assertEqual(_strip_ns(root.tag), "svg")

        view_box = root.attrib.get("viewBox", "")
        parts = view_box.replace(",", " ").split()
        self.assertEqual(len(parts), 4, f"Invalid viewBox: {view_box!r}")
        vb_x, vb_y, vb_w, vb_h = (float(p) for p in parts)
        self.assertEqual(vb_x, 0.0)
        self.assertEqual(vb_y, 0.0)
        self.assertEqual(vb_w, vb_h)
        self.assertGreaterEqual(vb_w, 128.0)

        rect_count = 0
        arrow_count = 0
        for elem in root.iter():
            tag = _strip_ns(elem.tag)
            if tag == "rect":
                rect_count += 1
                w = _parse_number(elem.attrib.get("width"))
                h = _parse_number(elem.attrib.get("height"))
                fill = elem.attrib.get("fill", "").strip().lower()
                width_attr = elem.attrib.get("width", "").strip()
                height_attr = elem.attrib.get("height", "").strip()
                is_full_bleed = (
                    (width_attr == "100%" and height_attr == "100%")
                    or (w is not None and h is not None and w >= vb_w * 0.9 and h >= vb_h * 0.9)
                )
                is_transparent = fill in {"none", "transparent", ""} or fill.startswith("rgba(")
                self.assertFalse(
                    is_full_bleed and not is_transparent,
                    "SVG must have a transparent background with no full-bleed opaque rect",
                )
            elif tag in {"path", "line", "polyline", "polygon"}:
                arrow_count += 1

        self.assertGreaterEqual(rect_count, 2, "Expected left and right paper shapes")
        self.assertGreaterEqual(arrow_count, 1, "Expected arrow/detail vector elements")

    def test_hooks_json_at_plugin_root_and_valid_contract(self) -> None:
        self.assertTrue(HOOKS_JSON.is_file(), "hooks.json must exist at plugin root")
        self.assertFalse(NESTED_HOOKS_JSON.exists(), "hooks/hooks.json must not exist")

        data = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict)
        self.assertTrue(data, "hooks.json must define at least one hook group")

        for group_name, events in data.items():
            self.assertIsInstance(events, dict, f"Hook group {group_name!r} must be a dict")
            self.assertNotIn("Stop", events, "hooks.json must not register Stop")
            for event_name, handlers in events.items():
                self.assertIn(event_name, ALLOWED_HOOK_EVENTS)
                self.assertIsInstance(handlers, list)
                self.assertTrue(handlers)
                for handler in handlers:
                    self.assertEqual(handler.get("type"), "command")
                    timeout = handler.get("timeout")
                    self.assertIsInstance(timeout, int)
                    self.assertGreaterEqual(timeout, 3)
                    self.assertLessEqual(timeout, 5)
                    cmd = handler.get("command", "")
                    self.assertIn("hooks/context_health.py", cmd)
                    script_path = REPO_ROOT / "hooks" / "context_health.py"
                    self.assertTrue(script_path.is_file())
                    self.assertTrue(os.access(script_path, os.X_OK))

    def test_skill_md_preserves_all_v04_non_negotiable_guarantees(self) -> None:
        self.assertTrue(SKILL_MD.is_file(), "skills/context-handoff/SKILL.md must exist")
        text = SKILL_MD.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 95, f"SKILL.md too long: {len(lines)} lines")

        fm_match = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
        self.assertIsNotNone(fm_match, "SKILL.md must start with YAML frontmatter")
        frontmatter = fm_match.group(1)
        self.assertRegex(frontmatter, r"(?m)^name:\s*context-handoff\s*$")
        self.assertRegex(frontmatter, r"(?m)^description:\s*\S+")

        required_phrases = (
            "VERIFIED",
            "UNVERIFIED",
            "HANDOFF NEEDS COMPATIBLE WORKSPACE",
            "Handoff:",
            "HANDOFF_VISIBILITY_UNVERIFIED",
            "HANDOFF VERIFIED",
            "HANDOFF REGRESSION",
            "HANDOFF NEEDS COMPATIBLE PERMISSIONS",
            "SOURCE_ARCHIVED_CONFIRMED",
            "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE",
            "source-archival-blocked",
            "handoff_cli.py",
            "assess",
            "prepare",
            "--from-file",
            "validate",
            "dispatch",
            "--await",
            "await-handshake",
            "confirm",
            "--permissions-verified",
            "close-source",
            "snapshot",
            "usage",
            "status",
            "--degradation-signals",
            "--track-repo",
            "--chain-id",
            "--parent-handoff-id",
            "--chain-hop",
            "--cwd",
            "--data-dir",
            "--conversation-id",
            "l1_degradation_l2",
            "long_trajectory",
            "tool_thrashing",
            "redundant_reads",
            "output_noise_pressure",
            "rewind_churn",
            "soft_trim_loss",
            "UpdateConversation(archived=true)",
            "DeleteConversation",
        )
        for phrase in required_phrases:
            self.assertIn(phrase, text, f"Missing required v0.4 guarantee/command in SKILL.md: {phrase}")

        lowered = text.lower()
        self.assertRegex(lowered, r"\b9[- ]sections?\b")
        self.assertRegex(lowered, r"\b4[- ]gate\b|\b4 (?:safety|archival) gates\b")
        self.assertRegex(lowered, r"full[- ]history.*fork|fork.*full[- ]history")
        self.assertIn("reply language", lowered)
        self.assertRegex(lowered, r"locale|time\s*zone")
        self.assertRegex(lowered, r"pin(?:ning)?")
        self.assertRegex(lowered, r"text.*not.*grant|not.*grant")
        self.assertRegex(lowered, r"unproven.*savings|never claim.*savings")

        forbidden_stale_terms = (
            "verify-destination",
            "report-handshake",
            "handoff goal unverified",
            "--goal-status",
            "5-gate",
            "5 safety gates",
            "handoff_evidence.py",
            "15-section",
            "8-gate",
            "--wait-source-archive",
            "--standing-preference",
            "cooldown",
            "agy_handoff_context_window",
            "archive-plan",
            "archive-result",
        )
        for term in forbidden_stale_terms:
            self.assertNotIn(term, lowered, f"Stale v0.1/v0.2 reference in SKILL.md: {term}")

    def test_docs_present_bilingual_v04_accurate_and_clean_repo_hygiene(self) -> None:
        self.assertTrue(README_MD.is_file(), "README.md must exist")
        self.assertTrue(README_ZH_MD.is_file(), "README.zh-CN.md must exist")
        self.assertTrue(LICENSE_FILE.is_file(), "LICENSE must exist")
        self.assertFalse(SCRIPTS_DIR.exists(), "redundant scripts/ directory should not be shipped")
        self.assertFalse(SUPERPOWERS_DIR.exists(), "leftover .superpowers/ directory must be removed")

        readme_text = README_MD.read_text(encoding="utf-8")
        readme_zh_text = README_ZH_MD.read_text(encoding="utf-8")
        for label, text in (("README.md", readme_text), ("README.zh-CN.md", readme_zh_text)):
            self.assertIn(
                "agy plugin install https://github.com/buffmio/antigravity-context-handoff",
                text,
                f"{label} missing agy plugin install command",
            )
            self.assertIn("~/.gemini/config/plugins/context-handoff", text)
            for mod_name in sorted(LOCAL_MODULES):
                self.assertIn(f"{mod_name}.py", text, f"{label} missing {mod_name}.py in project tree")
            self.assertIn("confirm", text)
            self.assertIn("snapshot", text)
            self.assertIn("usage", text)
            self.assertIn("quality_check_tokens", text)
            self.assertIn("quality_check_steps", text)
            self.assertIn("handoff_retention_days", text)
            self.assertIn("--track-repo", text)
            self.assertIn("porcelain_sha256", text)
            self.assertIn("200,000", text)
            self.assertIn("stale_exploration_phase", text)
            self.assertIn("l1_degradation_l2", text)
            for signal in (
                "long_trajectory",
                "tool_thrashing",
                "redundant_reads",
                "output_noise_pressure",
                "rewind_churn",
                "soft_trim_loss",
            ):
                self.assertIn(signal, text, f"{label} missing objective signal {signal!r}")
            self.assertIn("rules/AGENTS.md", text)
            self.assertNotIn("install_local.sh", text)
            self.assertNotIn(".devcontainer", text)
            self.assertNotIn("handoff_evidence.py\" snapshot", text)
            self.assertNotIn("handoff_evidence.py snapshot", text)

        self.assertIn("README.zh-CN.md", readme_text)
        self.assertIn("README.md", readme_zh_text)
        self.assertIn("15 secret patterns", readme_text)
        self.assertIn("15 类", readme_zh_text)
        self.assertIn("max(recent_max_delta, pending_est)", readme_text)
        self.assertIn("input_tokens + cache_read_tokens + output_tokens", readme_text)
        self.assertIn("max(近期最大单步增幅, 待发送估算)", readme_zh_text)
        self.assertIn("input_tokens + cache_read_tokens + output_tokens", readme_zh_text)
        self.assertNotIn("while occupancy `< 80%`", readme_text)
        self.assertNotIn("且当前占用 `< 80%`", readme_zh_text)

        readme_lower = readme_text.lower()
        self.assertRegex(readme_lower, r"\b9-section\b")
        self.assertRegex(readme_lower, r"\b4 (?:safety|archival) gates\b|\b4-gate\b")
        self.assertRegex(readme_lower, r"\b10 (?:deterministic )?subcommands\b|\b10-subcommand\b")

        self.assertIn("9 节", readme_zh_text)
        self.assertRegex(readme_zh_text, r"4 项(?:安全)?(?:检查|门禁|条件)")
        self.assertIn("10 个子命令", readme_zh_text)

        stale_terms = (
            "5-gate",
            "5 safety gates",
            "5 项安全",
            "5 项检查",
            "verify-destination",
            "report-handshake",
            "15-section",
            "15 节",
            "8-gate",
            "8 门禁",
            "13 deterministic",
            "13 个",
            "--wait-source-archive",
            "--standing-preference",
            "agy_handoff_context_window",
            "archive-plan",
            "archive-result",
            "cooldown",
            "冷却",
            "snapshot/interval",
        )
        for label, text in (("README.md", readme_text), ("README.zh-CN.md", readme_zh_text)):
            lowered = text.lower()
            for term in stale_terms:
                self.assertNotIn(term, lowered, f"Stale v0.1/v0.2 reference in {label}: {term}")

    def test_rules_agents_md_present_compact_plain_markdown_and_references_skill(self) -> None:
        self.assertTrue(RULES_MD.is_file(), "rules/AGENTS.md must exist")
        text = RULES_MD.read_text(encoding="utf-8")
        self.assertFalse(text.lstrip().startswith("---"), "rules/AGENTS.md must not have YAML frontmatter")
        self.assertLessEqual(len(text.splitlines()), 5, "rules/AGENTS.md must stay <= 5 lines")
        self.assertLessEqual(len(text), 600, "rules/AGENTS.md must stay under 600 chars")
        self.assertIn("context-handoff", text)
        self.assertIn("handoff_cli.py assess --from-state", text)
        self.assertIn("--conversation-id", text)
        self.assertIn("--degradation-signals", text)
        self.assertIn("VERIFIED", text)
        self.assertIn("UNVERIFIED", text)
        lowered = text.lower()
        self.assertIn("plain language", lowered)
        self.assertIn("internal codes", lowered)

    def test_skill_md_includes_plain_language_alert_rule_and_packet_section_mapping(self) -> None:
        text = SKILL_MD.read_text(encoding="utf-8")
        lowered = text.lower()
        self.assertIn("plain natural language", lowered)
        self.assertIn("internal codes", lowered)
        self.assertIn("planner_steps", text)
        self.assertIn("Uncommitted intent & code map", text)
        self.assertIn("Discarded Approaches", text)

    def test_no_third_party_imports_and_hook_does_not_import_evidence(self) -> None:
        py_files = sorted(
            list((REPO_ROOT / "hooks").rglob("*.py"))
            + list((REPO_ROOT / "skills").rglob("*.py"))
        )
        self.assertEqual(len(py_files), 8, f"Expected exactly 8 runtime Python files, found: {py_files}")

        allowed = sys.stdlib_module_names | LOCAL_MODULES
        for py_file in py_files:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            imported_top: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top_level = alias.name.split(".", 1)[0]
                        imported_top.add(top_level)
                        self.assertIn(
                            top_level,
                            allowed,
                            f"{py_file}: disallowed third-party import {alias.name!r}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and node.module:
                        top_level = node.module.split(".", 1)[0]
                        imported_top.add(top_level)
                        self.assertIn(
                            top_level,
                            allowed,
                            f"{py_file}: disallowed third-party import from {node.module!r}",
                        )
            if py_file.name == "context_health.py":
                self.assertNotIn(
                    "handoff_evidence",
                    imported_top,
                    "hooks/context_health.py must NOT import handoff_evidence",
                )


if __name__ == "__main__":
    unittest.main()
