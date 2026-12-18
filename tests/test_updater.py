import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import updater


class TestLegacyMigration(unittest.TestCase):
    def test_is_frozen_app_false_in_source(self):
        self.assertFalse(updater.is_frozen_app())

    def test_migrate_noop_without_legacy_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            backup_dir = app_dir / "bin_versions"
            with mock.patch.object(updater, "APP_DIR", app_dir), \
                 mock.patch.object(updater, "BACKUP_DIR", backup_dir):
                updater.migrate_legacy_directories()
            self.assertFalse((app_dir / "yt-dlp_versions").exists())

    def test_migrate_moves_legacy_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            backup_dir = app_dir / "bin_versions"
            legacy = app_dir / "yt-dlp_versions" / "2024.01.01"
            legacy.mkdir(parents=True)
            (legacy / "yt-dlp.exe").write_bytes(b"fake")
            with mock.patch.object(updater, "APP_DIR", app_dir), \
                 mock.patch.object(updater, "BACKUP_DIR", backup_dir):
                updater.migrate_legacy_directories()
            self.assertTrue((backup_dir / "yt-dlp" / "2024.01.01" / "yt-dlp.exe").exists())
            self.assertFalse((app_dir / "yt-dlp_versions").exists())


if __name__ == "__main__":
    unittest.main()
