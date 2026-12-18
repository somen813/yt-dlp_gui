import os
import tempfile
import unittest
from unittest import mock

from core.downloader import parse_time_to_seconds
from core.renamer import (
    FileRenamer,
    build_accept_language_header,
    detect_site_from_url_or_id,
    extract_media_id_from_url,
    parse_media_info_from_tags,
    sanitize_filename,
)


class TestTimeParsing(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(parse_time_to_seconds("01:02:03"), 3723.0)
        self.assertEqual(parse_time_to_seconds("02:03"), 123.0)
        self.assertEqual(parse_time_to_seconds("42"), 42.0)
        self.assertIsNone(parse_time_to_seconds(""))
        self.assertIsNone(parse_time_to_seconds("invalid"))


class TestAcceptLanguage(unittest.TestCase):
    def test_languages(self):
        self.assertTrue(build_accept_language_header("ja").startswith("ja"))
        self.assertTrue(build_accept_language_header("en").startswith("en-US"))
        self.assertTrue(build_accept_language_header("ko").startswith("ko-KR"))
        self.assertTrue(build_accept_language_header("zh-TW").startswith("zh-TW"))
        self.assertTrue(build_accept_language_header("").startswith("ja"))


class TestSiteDetection(unittest.TestCase):
    def test_urls_and_ids(self):
        site, url = detect_site_from_url_or_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertEqual(site, "youtube")
        self.assertEqual(url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

        site, url = detect_site_from_url_or_id("dQw4w9WgXcQ")
        self.assertEqual(site, "youtube")
        self.assertEqual(url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

        site, url = detect_site_from_url_or_id("sm9")
        self.assertEqual(site, "niconico")
        self.assertEqual(url, "https://www.nicovideo.jp/watch/sm9")

        site, url = detect_site_from_url_or_id("BV1xx411c7mD")
        self.assertEqual(site, "bilibili")
        self.assertEqual(url, "https://www.bilibili.com/video/BV1xx411c7mD")

        site, _ = detect_site_from_url_or_id("https://example.com/video")
        self.assertEqual(site, "general")


class TestMediaIdExtraction(unittest.TestCase):
    def test_extract_id_from_url(self):
        self.assertEqual(
            extract_media_id_from_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
            "dQw4w9WgXcQ",
        )
        self.assertEqual(
            extract_media_id_from_url("https://youtu.be/dQw4w9WgXcQ?t=10"),
            "dQw4w9WgXcQ",
        )
        self.assertEqual(
            extract_media_id_from_url("https://www.youtube.com/shorts/dQw4w9WgXcQ"),
            "dQw4w9WgXcQ",
        )
        self.assertEqual(
            extract_media_id_from_url("https://www.nicovideo.jp/watch/sm12345"),
            "sm12345",
        )
        self.assertEqual(
            extract_media_id_from_url("https://www.bilibili.com/video/BV1xx411c7mD?p=1"),
            "BV1xx411c7mD",
        )
        self.assertIsNone(extract_media_id_from_url("https://example.com/video"))

    def test_parse_tags_youtube(self):
        tags = {
            "comment": "yt_id:dQw4w9WgXcQ | https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "purl": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        }
        file_id, url = parse_media_info_from_tags(tags)
        self.assertEqual(file_id, "dQw4w9WgXcQ")
        self.assertEqual(url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_parse_tags_non_youtube_ids_are_not_truncated(self):
        file_id, _ = parse_media_info_from_tags(
            {"comment": "yt_id:BV1xx411c7mD | https://www.bilibili.com/video/BV1xx411c7mD"}
        )
        self.assertEqual(file_id, "BV1xx411c7mD")

        file_id, _ = parse_media_info_from_tags(
            {"comment": "yt_id:sm12345 | https://www.nicovideo.jp/watch/sm12345"}
        )
        self.assertEqual(file_id, "sm12345")

    def test_parse_tags_fallback_to_url(self):
        tags = {"purl": "https://www.bilibili.com/video/BV1xx411c7mD"}
        file_id, url = parse_media_info_from_tags(tags)
        self.assertEqual(file_id, "BV1xx411c7mD")
        self.assertEqual(url, "https://www.bilibili.com/video/BV1xx411c7mD")

    def test_parse_tags_uppercase_keys(self):
        tags = {"COMMENT": "yt_id:dQw4w9WgXcQ"}
        file_id, _ = parse_media_info_from_tags(tags)
        self.assertEqual(file_id, "dQw4w9WgXcQ")


class TestFilenameSanitize(unittest.TestCase):
    def test_sanitize(self):
        self.assertEqual(sanitize_filename('a/b:c*d?e"f<g>h|i'), "a_b_c_d_e_f_g_h_i")
        self.assertEqual(sanitize_filename("  .title.  "), "title")


class TestMetadataWriteAtomic(unittest.TestCase):
    def test_success_replaces_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sample.mp4")
            with open(path, "wb") as f:
                f.write(b"original")

            def fake_run(cmd, **kwargs):
                temp_out = cmd[-1]
                with open(temp_out, "wb") as f:
                    f.write(b"updated")
                return mock.Mock(returncode=0)

            with mock.patch("core.renamer.subprocess.run", side_effect=fake_run):
                ok = FileRenamer.write_metadata_to_file(path, file_id="dQw4w9WgXcQ",
                                                        url="https://youtu.be/dQw4w9WgXcQ",
                                                        title="T")
            self.assertTrue(ok)
            with open(path, "rb") as f:
                self.assertEqual(f.read(), b"updated")
            # 一時ファイルが残らない
            self.assertEqual(os.listdir(tmp), ["sample.mp4"])

    def test_failure_keeps_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sample.mp4")
            with open(path, "wb") as f:
                f.write(b"original")

            def fake_run(cmd, **kwargs):
                temp_out = cmd[-1]
                with open(temp_out, "wb") as f:
                    f.write(b"broken")
                return mock.Mock(returncode=1)

            with mock.patch("core.renamer.subprocess.run", side_effect=fake_run):
                ok = FileRenamer.write_metadata_to_file(path, file_id="dQw4w9WgXcQ")
            self.assertFalse(ok)
            with open(path, "rb") as f:
                self.assertEqual(f.read(), b"original")
            self.assertEqual(os.listdir(tmp), ["sample.mp4"])


class TestRenameFile(unittest.TestCase):
    def test_duplicate_name_gets_counter(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "old [dQw4w9WgXcQ].mp4")
            existing = os.path.join(tmp, "Title [dQw4w9WgXcQ].mp4")
            for p in (src, existing):
                with open(p, "wb") as f:
                    f.write(b"x")

            with mock.patch.object(FileRenamer, "write_metadata_to_file", return_value=True):
                ok, new_path, _ = FileRenamer.rename_file(
                    src, "Title", file_id="dQw4w9WgXcQ"
                )
            self.assertTrue(ok)
            self.assertEqual(os.path.basename(new_path), "Title (1) [dQw4w9WgXcQ].mp4")
            self.assertTrue(os.path.exists(existing))
            self.assertTrue(os.path.exists(new_path))


if __name__ == "__main__":
    unittest.main()
