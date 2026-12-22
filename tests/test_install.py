import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = pathlib.Path(self.temporary.name)
        self.home = root / "home"
        self.checkout = root / "checkout"
        (self.home / "moonraker/moonraker/components").mkdir(parents=True)
        (self.home / "moonraker/.git/info").mkdir(parents=True)
        (self.home / "moonraker/.git/info/exclude").touch()
        (self.home / "printer_data/config").mkdir(parents=True)
        (self.checkout / "config").mkdir(parents=True)
        shutil.copy(ROOT / "install.sh", self.checkout / "install.sh")
        shutil.copy(ROOT / "config/uboe_vaoc.cfg", self.checkout / "config/uboe_vaoc.cfg")
        (self.checkout / "uboe_vaoc.py").touch()

    def install(self):
        return subprocess.run(
            ["bash", str(self.checkout / "install.sh")],
            env={**os.environ, "HOME": str(self.home)},
            capture_output=True, text=True,
        )

    def set_destination(self, value):
        config = self.home / ".config/uboe-moonraker-plugins/vaoc-config-path"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(value, encoding="utf-8")

    def test_default_and_repeated_install(self):
        destination = self.home / "printer_data/config/uboe_vaoc.cfg"
        for _ in range(2):
            result = self.install()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(destination.is_symlink())
            self.assertEqual(destination.resolve(), self.checkout / "config/uboe_vaoc.cfg")
        self.assertFalse((destination.parent / "printer.cfg").exists())

    def test_configured_destination_preserves_existing_file_and_dangling_link(self):
        destination = self.home / "printer_data/config/custom vaoc.cfg"
        self.set_destination(f"{destination}\n")
        destination.write_text("custom", encoding="utf-8")
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(destination.read_text(encoding="utf-8"), "custom")
        self.assertIn("preserving existing", result.stderr)
        destination.unlink()
        destination.symlink_to(self.home / "missing")
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(os.readlink(destination), str(self.home / "missing"))
        self.assertIn("preserving existing", result.stderr)
        destination.unlink()
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(destination.resolve(), self.checkout / "config/uboe_vaoc.cfg")

    def test_removes_stale_renamed_component(self):
        components = self.home / "moonraker/moonraker/components"
        cache = components / "__pycache__"
        cache.mkdir()
        stale_link = components / "uboe_has_updates.py"
        stale_link.symlink_to(self.home / "missing.py")
        (cache / "uboe_has_updates.cpython-311.pyc").write_text("", encoding="utf-8")
        exclude = self.home / "moonraker/.git/info/exclude"
        exclude.write_text(
            "moonraker/components/uboe_has_updates.py\nmoonraker/components/keep.py\n",
            encoding="utf-8",
        )
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(stale_link.is_symlink())
        self.assertFalse((cache / "uboe_has_updates.cpython-311.pyc").exists())
        self.assertNotIn("uboe_has_updates", exclude.read_text(encoding="utf-8"))
        self.assertIn("moonraker/components/keep.py", exclude.read_text(encoding="utf-8"))
        self.assertTrue((components / "uboe_vaoc.py").is_symlink())

    def test_removed_component_is_unlinked(self):
        components = self.home / "moonraker/moonraker/components"
        (self.checkout / "uboe_has_updates.py").touch()
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((components / "uboe_has_updates.py").is_symlink())
        (self.checkout / "uboe_has_updates.py").unlink()
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((components / "uboe_has_updates.py").is_symlink())
        exclude = self.home / "moonraker/.git/info/exclude"
        self.assertNotIn("uboe_has_updates", exclude.read_text(encoding="utf-8"))
        self.assertIn("moonraker/components/uboe_vaoc.py", exclude.read_text(encoding="utf-8"))

    def test_regular_file_at_stale_name_is_not_removed(self):
        components = self.home / "moonraker/moonraker/components"
        regular = components / "uboe_has_updates.py"
        regular.write_text("# user copy\n", encoding="utf-8")
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(regular.read_text(encoding="utf-8"), "# user copy\n")

    def test_invalid_or_missing_destination_directory_fails(self):
        for value in ("relative.cfg\n", "/one\n/two\n", f"{self.home}/missing/vaoc.cfg\n"):
            with self.subTest(value=value):
                self.set_destination(value)
                result = self.install()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Error:", result.stderr)
                self.assertFalse((self.home / "moonraker/moonraker/components/uboe_vaoc.py").exists())


if __name__ == "__main__":
    unittest.main()
