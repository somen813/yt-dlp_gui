import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.binary_manager import (
    BinaryManager,
    extract_ffmpeg_version,
    is_update_available,
)
from core.cookie_helper import validate_cookie_settings
from core.downloader import build_yt_dlp_opts
from core.renamer import FileRenamer, sanitize_filename
from ui.trimming_dialog import hhmmss_to_seconds


class TestBinaryVersionComparison(unittest.TestCase):
    def test_extract_ffmpeg_version(self):
        out = (
            "ffmpeg version 2024-09-07-git-1234abcd Copyright (c) 2000-2024\n"
            "built with gcc 13.2.0\n"
        )
        self.assertEqual(extract_ffmpeg_version(out), "2024-09-07-git-1234abcd")
        self.assertIsNone(extract_ffmpeg_version(""))
        self.assertIsNone(extract_ffmpeg_version("ffmpeg unknown"))

    def test_is_update_available(self):
        self.assertTrue(is_update_available(None, "2025.01.01"))
        self.assertFalse(is_update_available("2025.01.01", ""))
        self.assertFalse(is_update_available("2025.01.01", "2025.01.01"))
        self.assertTrue(is_update_available("2024.12.01", "2025.01.01"))
        self.assertFalse(is_update_available("2025.02.01", "2025.01.01"))
        self.assertFalse(
            is_update_available(
                "2025.01.01", "2025.01.01", {"version": "2025.01.01", "release_tag": "2025.01.01"}
            )
        )
        self.assertFalse(
            is_update_available(
                "2025-01-01-git-abc", "latest",
                {"version": "2025-01-01-git-abc", "release_tag": "latest"},
            )
        )

    def test_list_backups_sorted_newest_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "ffmpeg"
            for name, created in (
                ("old", "2024-01-01T00:00:00"),
                ("new", "2025-01-01T00:00:00"),
                ("mid", "2024-06-01T00:00:00"),
            ):
                d = base / name
                d.mkdir(parents=True)
                (d / "backup.json").write_text(
                    f'{{"created_at": "{created}"}}', encoding="utf-8"
                )
            manager = BinaryManager.__new__(BinaryManager)
            with mock.patch.object(manager, "_state_dir", return_value=base):
                self.assertEqual(manager.list_backups("ffmpeg"), ["new", "mid", "old"])


class TestMiscHardening(unittest.TestCase):
    def test_trimming_time_validation(self):
        self.assertEqual(hhmmss_to_seconds("01:02:03"), 3723)
        self.assertEqual(hhmmss_to_seconds("02:03"), 123)
        self.assertEqual(hhmmss_to_seconds("42"), 42)
        self.assertIsNone(hhmmss_to_seconds(""))
        self.assertIsNone(hhmmss_to_seconds("abc"))
        self.assertIsNone(hhmmss_to_seconds("1:99"))
        self.assertIsNone(hhmmss_to_seconds("-1"))

    def test_validate_cookie_settings(self):
        self.assertIsNone(validate_cookie_settings({"cookie_mode": "none"}))
        self.assertIsNone(validate_cookie_settings({"cookie_mode": "browser", "cookie_browser": "Chrome"}))
        self.assertIsNotNone(validate_cookie_settings({"cookie_mode": "browser", "cookie_browser": ""}))
        self.assertIsNotNone(validate_cookie_settings({"cookie_mode": "file", "cookie_file_path": ""}))
        self.assertIsNotNone(
            validate_cookie_settings({"cookie_mode": "file", "cookie_file_path": os.path.join(tempfile.gettempdir(), "no_such_cookie.txt")})
        )
        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f:
            path = f.name
        try:
            self.assertIsNone(
                validate_cookie_settings({"cookie_mode": "file", "cookie_file_path": path})
            )
        finally:
            os.unlink(path)

    def test_sanitize_reserved_and_control(self):
        self.assertEqual(sanitize_filename("CON"), "_CON")
        self.assertEqual(sanitize_filename("a\x00b\tc"), "abc")
        self.assertLessEqual(len(sanitize_filename("a" * 500)), 200)

    def test_merge_metadata_keeps_existing_comment(self):
        merged = FileRenamer.merge_metadata_tags(
            {"comment": "existing comment", "title": "old"},
            file_id="dQw4w9WgXcQ",
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            title="New Title",
        )
        self.assertIn("existing comment", merged["comment"])
        self.assertIn("yt_id:dQw4w9WgXcQ", merged["comment"])
        self.assertEqual(merged["title"], "New Title")

    def test_build_yt_dlp_opts_defaults(self):
        with mock.patch("core.downloader.BIN_DIR", Path(tempfile.gettempdir())):
            opts = build_yt_dlp_opts(
                url="https://example.com/v",
                output_dir=tempfile.gettempdir(),
                mode="video",
                ext="mp4",
                height="1080",
                fps="60",
                audio_bitrate="",
            )
        self.assertTrue(opts["noplaylist"])
        self.assertTrue(opts["no_color"])
        self.assertTrue(any(pp.get("key") == "FFmpegMetadata" for pp in opts["postprocessors"]))
        self.assertIn("outtmpl", opts)


if __name__ == "__main__":
    unittest.main()
