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
README_MD = REPO_ROOT / "README.md"
LICENSE_FILE = REPO_ROOT / "LICENSE"
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "install_local.sh"

ALLOWED_PLUGIN_KEYS = frozenset(
    {
        "$schema",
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
        "handoff_evidence",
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
    def test_plugin_json_strict_whitelist_and_metadata(self) -> None:
        self.assertTrue(PLUGIN_JSON.is_file(), "plugin.json must exist at plugin root")
        data = json.loads(PLUGIN_JSON.read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict)

        unknown_keys = set(data.keys()) - ALLOWED_PLUGIN_KEYS
        self.assertEqual(unknown_keys, set(), f"Disallowed top-level keys: {unknown_keys}")

        self.assertEqual(data.get("$schema"), "https://antigravity.google/schemas/v1/plugin.json")
        self.assertEqual(data.get("name"), "context-handoff")
        self.assertIsInstance(data.get("displayName"), str)
        self.assertTrue(data["displayName"].strip())
        self.assertIsInstance(data.get("description"), str)
        self.assertTrue(data["description"].strip())
        self.assertIsInstance(data.get("version"), str)
        self.assertRegex(data["version"], r"^\d+\.\d+\.\d+")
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

    def test_skill_md_preserves_all_non_negotiable_guarantees(self) -> None:
        self.assertTrue(SKILL_MD.is_file(), "skills/context-handoff/SKILL.md must exist")
        text = SKILL_MD.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 130, f"SKILL.md too long: {len(lines)} lines")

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
            "HANDOFF REGRESSION",
            "HANDOFF VERIFIED",
            "HANDOFF GOAL UNVERIFIED",
            "HANDOFF_NEEDS_COMPATIBLE_PERMISSIONS",
            "SOURCE_ARCHIVED_CONFIRMED",
            "HANDOFF_VERIFIED_WITH_SOURCE_STILL_ACTIVE",
            "handoff_cli.py",
            "handoff_evidence.py",
            "assess --from-state",
            "prepare",
            "validate",
            "dispatch",
            "await-handshake",
            "verify-destination",
            "report-handshake",
            "close-source",
        )
        for phrase in required_phrases:
            self.assertIn(phrase, text, f"Missing required guarantee/command in SKILL.md: {phrase}")

        lowered = text.lower()
        self.assertRegex(lowered, r"full[- ]history.*fork|fork.*full[- ]history")
        self.assertIn("reply language", lowered)
        self.assertRegex(lowered, r"locale|time\s*zone")
        self.assertRegex(lowered, r"pin(?:ning)?")
        self.assertRegex(lowered, r"text.*not.*grant|not.*grant")
        self.assertRegex(lowered, r"unproven.*savings|never claim.*savings")

    def test_docs_and_installer_present_and_executable(self) -> None:
        self.assertTrue(README_MD.is_file(), "README.md must exist")
        self.assertTrue(LICENSE_FILE.is_file(), "LICENSE must exist")
        self.assertTrue(INSTALL_SCRIPT.is_file(), "scripts/install_local.sh must exist")
        self.assertTrue(os.access(INSTALL_SCRIPT, os.X_OK), "install_local.sh must be executable")

        readme_text = README_MD.read_text(encoding="utf-8")
        self.assertIn(
            "agy plugin install https://github.com/buffmio/antigravity-context-handoff",
            readme_text,
        )
        self.assertIn("install_local.sh", readme_text)
        self.assertIn("~/.gemini/config/plugins/context-handoff/", readme_text)
        self.assertIn("handoff_cli.py", readme_text)
        self.assertIn("handoff_evidence.py", readme_text)

    def test_no_third_party_imports_across_all_scripts(self) -> None:
        py_files = sorted(
            list((REPO_ROOT / "hooks").rglob("*.py"))
            + list((REPO_ROOT / "skills").rglob("*.py"))
        )
        self.assertTrue(py_files, "Expected Python scripts under hooks/ and skills/")

        allowed = sys.stdlib_module_names | LOCAL_MODULES
        for py_file in py_files:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top_level = alias.name.split(".", 1)[0]
                        self.assertIn(
                            top_level,
                            allowed,
                            f"{py_file}: disallowed third-party import {alias.name!r}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and node.module:
                        top_level = node.module.split(".", 1)[0]
                        self.assertIn(
                            top_level,
                            allowed,
                            f"{py_file}: disallowed third-party import from {node.module!r}",
                        )


if __name__ == "__main__":
    unittest.main()
