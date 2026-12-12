"""Exercise the local installer entirely inside temporary directories."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import install


class Installation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / "host" / "skills"
        self.target = self.root / install.NAME
        self.source = self.home / "checkout" / install.NAME
        shutil.copytree(install.SOURCE, self.source)
        source = patch.object(install, "SOURCE", self.source)
        source.start()
        self.addCleanup(source.stop)

    def test_default_and_custom_cli(self):
        for args, dest in [
            ([], self.target),
            (
                ["--skills-dir", str(self.home / "custom")],
                self.home / "custom" / install.NAME,
            ),
        ]:
            subprocess.run(
                [sys.executable, "-B", str(TOOLS / "install.py"), *args],
                env=dict(os.environ, CODEX_HOME=str(self.root.parent)),
                capture_output=True,
                check=True,
            )
            self.assertTrue((dest / "scripts" / "discover.py").is_file())
            self.assertEqual(install.files(dest), install.bundle(self.source).keys())

    def test_idempotent_and_only_declared_files(self):
        guide = self.source / "SKILL.md"
        guide.write_text(guide.read_text() + "\n[More](references/more.md)")
        (self.source / "scripts" / "__pycache__").mkdir(exist_ok=True)
        for name in (
            "references/more.md",
            "references/personal.md",
            "scripts/__pycache__/x.pyc",
            "scripts/local.py",
            "private.json",
            ".env",
        ):
            (self.source / name).write_text("example")
        install.install(self.root)
        self.assertTrue((self.target / "references/more.md").exists())
        for name in (
            "references/personal.md",
            "scripts/__pycache__",
            "scripts/local.py",
            "private.json",
            ".env",
        ):
            self.assertFalse((self.target / name).exists())
        inode = self.target.stat().st_ino
        self.assertIn("Already installed", install.install(self.root, upgrade=True))
        self.assertEqual(inode, self.target.stat().st_ino)
        self.assertFalse((self.root.parent / ".mewstellation-backups").exists())

    @unittest.skipUnless(
        sys.platform in ("linux", "darwin"), "needs directory exchange"
    )
    def test_upgrade_saves_old_directory_outside_skill_root(self):
        self.target.mkdir(parents=True)
        (self.target / "previous.txt").write_text("keep")
        old = self.target.stat().st_ino
        with self.assertRaises(ValueError):
            install.install(self.root)
        install.install(self.root, upgrade=True)
        (backup,) = (self.root.parent / ".mewstellation-backups").iterdir()
        self.assertEqual((backup / "previous.txt").read_text(), "keep")
        self.assertEqual(old, backup.stat().st_ino)
        self.assertEqual(list(self.root.iterdir()), [self.target])
        self.assertTrue((self.target / "SKILL.md").is_file())

    def test_failed_swap_keeps_target_intact(self):
        self.target.mkdir(parents=True)
        (self.target / "previous.txt").write_text("keep")
        with patch.object(install, "exchange", side_effect=OSError("failed")):
            with self.assertRaises(OSError):
                install.install(self.root, upgrade=True)
        self.assertEqual((self.target / "previous.txt").read_text(), "keep")
        self.assertFalse(list((self.root.parent / ".mewstellation-backups").iterdir()))

    def test_broken_or_external_paths_are_rejected(self):
        with self.assertRaises(ValueError):
            install.install(self.root / "..")
        with self.assertRaises(ValueError):
            install.install(self.source / "nested")
        self.root.mkdir(parents=True)
        self.target.symlink_to(self.home / "missing")
        with self.assertRaises(ValueError):
            install.install(self.root, upgrade=True)
        (self.source / "references" / "linked").symlink_to(self.home)
        with self.assertRaises(ValueError):
            install.install(self.home / "separate")

    def test_invalid_icon_cannot_read_outside_bundle(self):
        (self.source / "agents/openai.yaml").write_text(
            'interface:\n  icon_small: "../outside.png"\n'
        )
        with self.assertRaises(ValueError):
            install.install(self.root)
        self.assertFalse(self.root.exists())

    def test_missing_runtime_file_refused_before_changes(self):
        (self.source / "scripts" / "discover.py").unlink()
        with self.assertRaises(ValueError):
            install.install(self.root)
        self.assertFalse(self.root.exists())


if __name__ == "__main__":
    unittest.main()
