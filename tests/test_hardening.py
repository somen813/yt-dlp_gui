import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core.binary_manager import (
    BinaryManager,
    YtDlpSpec,
    extract_ffmpeg_version,
    is_update_available,
    yt_dlp_asset_name,
)
from core.cookie_helper import validate_cookie_settings
from core.downloader import build_yt_dlp_opts, opts_to_cli_args, execute_download
from core import downloader as downloader_module
from core.parser import VideoMetadataParser, UrlExpansionCancelled
from core import ytdlp_cli
from core.ytdlp_cli import (
    parse_progress_line,
    cookie_opts_to_args,
    run_cli_process,
    YtDlpCliError,
    YtDlpCancelled,
)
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
        args = opts_to_cli_args(opts)
        self.assertIn("--no-playlist", args)
        self.assertIn("--embed-metadata", args)
        self.assertIn("--merge-output-format", args)


class TestYtDlpCliMigration(unittest.TestCase):
    def test_opts_to_args_audio_sections_cookies(self):
        opts = build_yt_dlp_opts(
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            output_dir=tempfile.gettempdir(),
            mode="audio",
            ext="mp3",
            audio_bitrate="128k",
            section_start="00:00:05",
            section_end="00:00:10",
            lang="ja",
            cookie_opts={"cookiesfrombrowser": ("chrome", None, None, None)},
        )
        args = opts_to_cli_args(opts)
        self.assertIn("--extract-audio", args)
        self.assertIn("128K", args)
        self.assertIn("*5-10", args)
        self.assertIn("--force-keyframes-at-cuts", args)
        self.assertIn("--cookies-from-browser", args)
        self.assertTrue(any(a.startswith("Accept-Language:") for a in args))
        self.assertTrue(any("youtube:lang=ja" in a for a in args))

    def test_parse_progress_line(self):
        parsed = parse_progress_line(
            "YTDLP_PROGRESS: 42.3%|1.23MiB/s|00:05|/tmp/Some File [abc].mp4"
        )
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed["percent"], 42.3)
        self.assertEqual(parsed["speed"], "1.23MiB/s")
        fallback = parse_progress_line("[download]  10.0% of ~1.00MiB at 512.00KiB/s ETA 00:03")
        self.assertIsNotNone(fallback)
        self.assertAlmostEqual(fallback["percent"], 10.0)

    def test_ytdlp_spec_asset_and_extract(self):
        self.assertIn(yt_dlp_asset_name(), ("yt-dlp.exe", "yt-dlp_macos", "yt-dlp_linux", "yt-dlp_linux_aarch64", "yt-dlp_arm64.exe", "yt-dlp_x86.exe"))
        spec = YtDlpSpec()
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "downloaded.bin"
            src.write_bytes(b"fake-exe")
            out_dir = Path(tmp) / "extracted"
            paths = spec.extract(src, out_dir)
            self.assertEqual(paths[0].name, spec.files[0])
            self.assertEqual(paths[0].read_bytes(), b"fake-exe")

    def test_dump_json_with_fake_cli(self):
        import sys as _sys
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "fake_ytdlp.py"
            script.write_text(
                "import json,sys\n"
                "print(json.dumps({'id':'abc123','title':'Fake','entries':None}))\n",
                encoding="utf-8",
            )
            with mock.patch.object(
                ytdlp_cli, "resolve_ytdlp_command",
                return_value=[_sys.executable, str(script)],
            ):
                info = ytdlp_cli.dump_json("https://example.com/v")
            self.assertEqual(info["title"], "Fake")

    def test_expand_cancelled_before_start(self):
        with self.assertRaises(UrlExpansionCancelled):
            VideoMetadataParser.expand_urls(
                ["https://example.com/v"], is_cancelled=lambda: True
            )

    def test_execute_download_with_fake_cli(self):
        import sys as _sys
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "fake_dl.py"
            script.write_text(
                "import os,sys\n"
                "args=sys.argv[1:]\n"
                "outtmpl=args[args.index('-o')+1]\n"
                "outdir=os.path.dirname(outtmpl)\n"
                "path=os.path.join(outdir,'Fake Title [abc123].mp3')\n"
                "os.makedirs(outdir,exist_ok=True)\n"
                "open(path,'wb').write(b'x')\n"
                "print('YTDLP_INFO:abc123|https://example.com/v|Generic')\n"
                "print('YTDLP_PROGRESS: 50.0%|1.00MiB/s|00:01|'+path)\n"
                "print('[download] Destination: '+path)\n"
                "print('YTDLP_FILE:'+path)\n",
                encoding="utf-8",
            )
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            progress = []
            with mock.patch.object(
                downloader_module, "resolve_ytdlp_command",
                return_value=[_sys.executable, str(script)],
            ), mock.patch.object(
                downloader_module.FileRenamer, "write_metadata_to_file", return_value=True
            ):
                result = execute_download(
                    url="https://example.com/v",
                    output_dir=str(out_dir),
                    mode="audio",
                    ext="mp3",
                    bin_dir=tmp,
                    progress_cb=progress.append,
                )
            self.assertTrue(result.success, result.message)
            self.assertTrue(os.path.exists(result.file_path))
            self.assertTrue(any(abs(p.get("percent", 0) - 50.0) < 0.01 for p in progress))

    def test_execute_download_cancelled(self):
        import sys as _sys
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "slow_dl.py"
            script.write_text(
                "import time\n"
                "print('YTDLP_PROGRESS: 10.0%|1.00MiB/s|00:09|/tmp/x.mp3', flush=True)\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            calls = {"n": 0}

            def is_cancelled():
                calls["n"] += 1
                return calls["n"] > 3

            with mock.patch.object(
                downloader_module, "resolve_ytdlp_command",
                return_value=[_sys.executable, str(script)],
            ):
                result = execute_download(
                    url="https://example.com/v",
                    output_dir=tmp,
                    mode="audio",
                    ext="mp3",
                    bin_dir=tmp,
                    is_cancelled=is_cancelled,
                )
            self.assertTrue(result.cancelled)


    def test_merge_rejects_na_id_and_url(self):
        merged = FileRenamer.merge_metadata_tags(
            {"comment": "existing"},
            file_id="NA",
            url="NA",
            title="T",
        )
        self.assertEqual(merged["comment"], "existing")
        self.assertNotIn("purl", {k.lower() for k in merged})
        self.assertNotIn("description", {k.lower() for k in merged})

        merged2 = FileRenamer.merge_metadata_tags(
            {},
            file_id="dQw4w9WgXcQ",
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        )
        self.assertIn("yt_id:dQw4w9WgXcQ", merged2["comment"])
        self.assertEqual(merged2["purl"], "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_cookie_profile_args(self):
        args = cookie_opts_to_args({"cookiesfrombrowser": ("chrome", "Default", None, None)})
        self.assertEqual(args, ["--cookies-from-browser", "chrome:Default"])

    def test_aria2c_args(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "aria2c.exe").write_bytes(b"")
            opts = build_yt_dlp_opts(
                url="https://example.com/v",
                output_dir=tmp,
                mode="video",
                ext="mp4",
                bin_dir=tmp,
                concurrent_fragments=4,
            )
            args = opts_to_cli_args(opts)
        self.assertIn("--external-downloader", args)
        self.assertTrue(any(a.startswith("aria2c:-s") for a in args))

    def test_ytdlp_spec_remote_and_asset(self):
        asset = yt_dlp_asset_name()
        fake_releases = [
            {
                "tag_name": "2026.12.12", "name": "yt-dlp 2026.12.12",
                "prerelease": False, "draft": False, "published_at": "2026-12-12T00:00:00Z",
                "assets": [
                    {"name": asset, "browser_download_url": f"https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.12/{asset}"},
                    {"name": "SHA2-256SUMS", "browser_download_url": "https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.12/SHA2-256SUMS"},
                ],
            },
            {"tag_name": "nightly", "name": "nightly", "prerelease": True, "draft": False, "published_at": "", "assets": []},
        ]
        spec = YtDlpSpec()
        with mock.patch("core.binary_manager._fetch_json_with_cache", return_value=fake_releases):
            remotes = spec.list_remote(include_prerelease=False)
        self.assertEqual(len(remotes), 1)
        info = spec.get_asset_info(remotes[0])
        self.assertEqual(info["name"], asset)
        self.assertTrue(info["checksum_url"].endswith("SHA2-256SUMS"))

    def test_dump_json_timeout(self):
        import sys as _sys
        import time as _time
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "slow.py"
            script.write_text(
                "import time\nprint('working', flush=True)\ntime.sleep(30)\n",
                encoding="utf-8",
            )
            start = _time.monotonic()
            with mock.patch.object(
                ytdlp_cli, "resolve_ytdlp_command",
                return_value=[_sys.executable, str(script)],
            ), self.assertRaises(YtDlpCliError):
                ytdlp_cli.dump_json("https://example.com/v", timeout=1)
            self.assertLess(_time.monotonic() - start, 15)

    def test_run_cli_on_line_exception_kills_process(self):
        import sys as _sys
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "pid.txt"
            script = Path(tmp) / "slow2.py"
            script.write_text(
                "import os,sys,time\n"
                "open(sys.argv[1],'w').write(str(os.getpid()))\n"
                "print('hello', flush=True)\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )

            def boom(source, line):
                raise RuntimeError("boom")

            with self.assertRaises(RuntimeError):
                run_cli_process([_sys.executable, str(script), str(pidfile)], on_line=boom)

            pid = int(pidfile.read_text(encoding="utf-8").strip())
            try:
                os.kill(pid, 0)
            except OSError:
                pass  # プロセスは終了している
            else:
                # 後始末して失敗させる
                raise AssertionError(f"child process {pid} still alive after on_line exception")

    def test_parse_url_fake_and_cancel(self):
        import sys as _sys
        import time as _time
        with tempfile.TemporaryDirectory() as tmp:
            ok_script = Path(tmp) / "fake_parse.py"
            ok_script.write_text(
                "import json\n"
                "print(json.dumps({'id':'abc123','title':'Fake Title','uploader':'Uploader','duration':65,'thumbnail':'','extractor_key':'Generic','formats':[{'vcodec':'avc','acodec':'mp4a','height':720,'fps':30,'abr':128,'url':'https://example.com/v','ext':'mp4','protocol':'https'}]}))\n",
                encoding="utf-8",
            )
            with mock.patch.object(
                ytdlp_cli, "resolve_ytdlp_command",
                return_value=[_sys.executable, str(ok_script)],
            ):
                summary = VideoMetadataParser.parse_url("https://example.com/watch/abc")
            self.assertEqual(summary["title"], "Fake Title")
            self.assertEqual(summary["duration_str"], "01:05")

            slow_script = Path(tmp) / "slow_parse.py"
            slow_script.write_text(
                "import time\nprint('working', flush=True)\ntime.sleep(30)\n",
                encoding="utf-8",
            )
            start = _time.monotonic()
            with mock.patch.object(
                ytdlp_cli, "resolve_ytdlp_command",
                return_value=[_sys.executable, str(slow_script)],
            ), self.assertRaises(YtDlpCancelled):
                VideoMetadataParser.parse_url(
                    "https://example.com/watch/abc",
                    is_cancelled=lambda: (_time.monotonic() - start) > 0.6,
                )
            self.assertLess(_time.monotonic() - start, 15)

    def test_fetch_title_cancel(self):
        import sys as _sys
        import time as _time
        with tempfile.TemporaryDirectory() as tmp:
            slow_script = Path(tmp) / "slow_title.py"
            slow_script.write_text(
                "import time\nprint('working', flush=True)\ntime.sleep(30)\n",
                encoding="utf-8",
            )
            start = _time.monotonic()
            with mock.patch.object(
                ytdlp_cli, "resolve_ytdlp_command",
                return_value=[_sys.executable, str(slow_script)],
            ):
                title = FileRenamer.fetch_title_for_id(
                    file_id="abc",
                    source_url="https://example.com/watch/abc",
                    bin_dir=tmp,
                    is_cancelled=lambda: (_time.monotonic() - start) > 0.6,
                )
            self.assertIsNone(title)
            self.assertLess(_time.monotonic() - start, 15)


    def test_execute_download_unresolved_file_is_failure(self):
        import sys as _sys
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "fake_nofile.py"
            script.write_text(
                "print('YTDLP_INFO:abc123|https://example.com/v|Generic')\n"
                "print('YTDLP_PROGRESS: 100.0%|1.00MiB/s|00:00|/tmp/x.mp3')\n",
                encoding="utf-8",
            )
            with mock.patch.object(
                downloader_module, "resolve_ytdlp_command",
                return_value=[_sys.executable, str(script)],
            ):
                result = execute_download(
                    url="https://example.com/v",
                    output_dir=tmp,
                    mode="audio",
                    ext="mp3",
                    bin_dir=tmp,
                )
            self.assertFalse(result.success)
            self.assertIn("特定できませんでした", result.message)

    def test_resolve_file_requires_id_for_fallback_scan(self):
        from core.downloader import _resolve_downloaded_file
        with tempfile.TemporaryDirectory() as tmp:
            existing = Path(tmp) / "Unrelated [other].mp3"
            existing.write_bytes(b"x")
            self.assertIsNone(
                _resolve_downloaded_file({"id": None}, [], tmp, "mp3", "audio")
            )
            self.assertIsNone(
                _resolve_downloaded_file({"id": "NA"}, [], tmp, "mp3", "audio")
            )
            resolved = _resolve_downloaded_file({"id": "other"}, [], tmp, "mp3", "audio")
            self.assertEqual(resolved, str(existing))

    def test_expand_recurses_into_bare_playlist_id(self):
        from core import parser as parser_module

        def fake_dump(url, extra_args=None, bin_dir=None, is_cancelled=None, timeout=300):
            if url == "https://example.com/playlists":
                return {
                    "title": "Playlists",
                    "entries": [
                        {"_type": "playlist", "url": "PLbare123", "title": "Sub"},
                    ],
                }
            if url == "PLbare123":
                return {
                    "title": "Sub",
                    "entries": [
                        {"url": "https://example.com/v1", "title": "V1", "id": "v1"},
                    ],
                }
            raise AssertionError(f"unexpected url: {url}")

        with mock.patch.object(parser_module, "dump_json", side_effect=fake_dump):
            items = VideoMetadataParser.expand_urls(["https://example.com/playlists"])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["url"], "https://example.com/v1")


if __name__ == "__main__":
    unittest.main()
