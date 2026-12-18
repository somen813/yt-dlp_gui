import unittest
from unittest import mock

from core import updater


class _FakeProc:
    def __init__(self, lines, returncode=0):
        self.stdout = iter(lines)
        self._returncode = returncode
        self.terminated = False

    def wait(self, timeout=None):
        return self._returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True


class TestYtDlpUpdater(unittest.TestCase):
    def test_normalize_version(self):
        self.assertEqual(updater.normalize_version("v2026.08.19"), "2026.08.19")
        self.assertEqual(updater.normalize_version(" 2026.08.19 "), "2026.08.19")
        self.assertEqual(updater.normalize_version(None), "")

    def test_fetch_latest_pypi(self):
        with mock.patch.object(updater, "_fetch_json", return_value={"info": {"version": "2026.12.01"}}):
            self.assertEqual(updater.fetch_latest_ytdlp_version(), "2026.12.01")

    def test_fetch_latest_falls_back_to_github(self):
        def fake_fetch(url, timeout=15):
            if "pypi.org" in url:
                raise OSError("network error")
            return {"tag_name": "2026.12.01"}

        with mock.patch.object(updater, "_fetch_json", side_effect=fake_fetch):
            self.assertEqual(updater.fetch_latest_ytdlp_version(), "2026.12.01")

    def test_fetch_latest_error(self):
        with mock.patch.object(updater, "_fetch_json", side_effect=OSError("offline")):
            with self.assertRaises(RuntimeError):
                updater.fetch_latest_ytdlp_version()

    def test_update_rejected_when_frozen(self):
        with mock.patch.object(updater, "is_frozen_app", return_value=True):
            with self.assertRaises(RuntimeError) as ctx:
                updater.update_ytdlp_library()
            self.assertIn("exe", str(ctx.exception))

    def test_update_success_runs_pip(self):
        fake_proc = _FakeProc([
            "Requirement already satisfied: yt-dlp\n",
            "Successfully installed yt-dlp-2026.12.01\n",
        ])
        progress = []
        with mock.patch.object(updater, "is_frozen_app", return_value=False), \
             mock.patch.object(updater, "fetch_latest_ytdlp_version", return_value="2026.12.01"), \
             mock.patch.object(updater, "get_ytdlp_installed_version", return_value="2026.12.01"), \
             mock.patch.object(updater.subprocess, "Popen", return_value=fake_proc) as popen:
            msg = updater.update_ytdlp_library(progress_cb=lambda p, m: progress.append((p, m)))

        cmd = popen.call_args[0][0]
        self.assertIn("pip", cmd)
        self.assertIn("yt-dlp==2026.12.01", cmd)
        self.assertIn("2026.12.01", msg)
        self.assertTrue(any(p == 100 for p, _ in progress))

    def test_update_failure_raises(self):
        fake_proc = _FakeProc(["ERROR: No matching distribution found for yt-dlp==9999.01.01\n"], returncode=1)
        with mock.patch.object(updater, "is_frozen_app", return_value=False), \
             mock.patch.object(updater, "fetch_latest_ytdlp_version", return_value="9999.01.01"), \
             mock.patch.object(updater.subprocess, "Popen", return_value=fake_proc):
            with self.assertRaises(RuntimeError) as ctx:
                updater.update_ytdlp_library()
            self.assertIn("exit=1", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
