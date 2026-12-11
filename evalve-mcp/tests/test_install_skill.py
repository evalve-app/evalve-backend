"""The skill installer updates one file in the selected coding-agent directory."""

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evalve_mcp.install_skill import install, main


class InstallSkillTest(unittest.TestCase):
    def test_existing_project_can_install_and_upgrade_without_changing_mcp_configuration(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            bundle = root / "bundle"
            source = bundle / "skills" / "evalve-investigation" / "SKILL.md"
            source.parent.mkdir(parents=True)
            source.write_text("version one")
            reference = source.parent / "references/evaluator-authoring.md"
            reference.parent.mkdir()
            reference.write_text("original reference")
            mcp = root / ".mcp.json"
            mcp.write_text('{"mcpServers":{"kitaru":{},"evalve":{}}}')
            with patch("evalve_mcp.install_skill.files", return_value=bundle):
                target = install(root, "codex")
                self.assertEqual(target, root / ".agents/skills/evalve-investigation/SKILL.md")
                self.assertEqual(target.read_text(), "version one")
                installed_reference = target.parent / "references/evaluator-authoring.md"
                self.assertEqual(installed_reference.read_text(), "original reference")
                source.write_text("version two")
                reference.write_text("updated reference")
                self.assertEqual(install(root, "codex"), target)
                self.assertEqual(target.read_text(), "version two")
                self.assertEqual(installed_reference.read_text(), "updated reference")
                self.assertEqual(install(root, "claude"), root / ".claude/skills/evalve-investigation/SKILL.md")
            self.assertEqual(mcp.read_text(), '{"mcpServers":{"kitaru":{},"evalve":{}}}')

    def test_upgrade_removes_references_the_bundle_no_longer_has(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            bundle = root / "bundle"
            source = bundle / "skills/evalve-investigation/SKILL.md"
            (source.parent / "references").mkdir(parents=True)
            source.write_text("bundled")
            (source.parent / "references/evaluator-authoring.md").write_text("kept")
            (source.parent / "references/kitaru-operations.md").write_text("old")
            with patch("evalve_mcp.install_skill.files", return_value=bundle):
                target = install(root, "codex")
                installed = target.parent / "references"
                (installed / "notes.txt").write_text("not a reference")
                (source.parent / "references/kitaru-operations.md").unlink()
                install(root, "codex")
            self.assertEqual((installed / "evaluator-authoring.md").read_text(), "kept")
            self.assertFalse((installed / "kitaru-operations.md").exists())
            self.assertEqual((installed / "notes.txt").read_text(), "not a reference")

    def test_installed_files_are_readable_like_any_new_file(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            bundle = root / "bundle"
            source = bundle / "skills/evalve-investigation/SKILL.md"
            (source.parent / "references").mkdir(parents=True)
            source.write_text("bundled")
            (source.parent / "references/evaluator-authoring.md").write_text("reference")
            previous = os.umask(0o022)
            try:
                with patch("evalve_mcp.install_skill.files", return_value=bundle):
                    target = install(root, "claude")
            finally:
                os.umask(previous)
            for installed in (target, target.parent / "references/evaluator-authoring.md"):
                self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o644)

    def test_install_refuses_a_skill_file_symlink(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            bundle = root / "bundle"
            source = bundle / "skills/evalve-investigation/SKILL.md"
            source.parent.mkdir(parents=True)
            source.write_text("bundled")
            target = root / ".agents/skills/evalve-investigation/SKILL.md"
            target.parent.mkdir(parents=True)
            original = root / "original"
            original.write_text("keep")
            target.symlink_to(original)
            with patch("evalve_mcp.install_skill.files", return_value=bundle):
                with self.assertRaises(OSError):
                    install(root, "codex")
            self.assertEqual(original.read_text(), "keep")

    def test_default_command_installs_once_in_each_supported_location(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            bundle = root / "bundle"
            source = bundle / "skills/evalve-investigation/SKILL.md"
            source.parent.mkdir(parents=True)
            source.write_text("bundled")
            with (
                patch("evalve_mcp.install_skill.files", return_value=bundle),
                patch("evalve_mcp.install_skill.Path.cwd", return_value=root),
                patch("evalve_mcp.install_skill.install", wraps=install) as writes,
            ):
                main([])
            self.assertEqual(writes.call_count, 3)
            for directory in (".agents", ".claude", ".github"):
                self.assertEqual((root / directory / "skills/evalve-investigation/SKILL.md").read_text(), "bundled")
