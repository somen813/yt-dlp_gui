"""yt-dlp 実行ファイル（bin/yt-dlp.exe）をサブプロセスとして実行するランナー。

Qt 非依存。ソース実行時で bin/yt-dlp.exe が無い場合のみ、
pip 版 yt-dlp（``python -m yt_dlp``）へフォールバックする（移行期の安全網）。
"""
import os
import re
import sys
import json
import shutil
import logging
import subprocess
import threading
import queue
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.paths import BIN_DIR

logger = logging.getLogger(__name__)


class YtDlpCliError(RuntimeError):
    """yt-dlp CLI の実行失敗（終了コード異常など）"""


class YtDlpCancelled(Exception):
    """ユーザーによるキャンセルでプロセスを停止したことを示す"""


def ytdlp_exe_filename() -> str:
    return "yt-dlp.exe" if sys.platform == "win32" else "yt-dlp"


def is_frozen_app() -> bool:
    return bool(getattr(sys, "_frozen", False) or getattr(sys, "frozen", False))


def resolve_ytdlp_command(bin_dir: Optional[str] = None) -> Optional[List[str]]:
    """yt-dlp の実行コマンドを返す。見つからなければ None。"""
    base = Path(bin_dir) if bin_dir else BIN_DIR
    exe = base / ytdlp_exe_filename()
    if exe.exists():
        return [str(exe)]
    which = shutil.which("yt-dlp")
    if which:
        return [which]
    # ソース実行時のみ pip 版へフォールバック（exe版には同梱されない）
    if not is_frozen_app():
        try:
            import importlib.util
            if importlib.util.find_spec("yt_dlp") is not None:
                return [sys.executable, "-m", "yt_dlp"]
        except Exception:
            pass
    return None


def _subprocess_kwargs() -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kwargs


def _terminate_process_tree(proc: subprocess.Popen):
    """子プロセス（ffmpeg等）ごと安全に終了させる"""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                timeout=10,
            )
            proc.wait(timeout=5)
            return
        except Exception:
            pass
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


class CliResult:
    def __init__(self, returncode: int, cancelled: bool = False, timed_out: bool = False,
                 stdout_lines: Optional[List[str]] = None, stderr_lines: Optional[List[str]] = None):
        self.returncode = returncode
        self.cancelled = cancelled
        self.timed_out = timed_out
        self.stdout_lines = stdout_lines or []
        self.stderr_lines = stderr_lines or []

    @property
    def stdout_text(self) -> str:
        return "".join(self.stdout_lines)

    @property
    def stderr_text(self) -> str:
        return "".join(self.stderr_lines)


def run_cli_process(
    command: List[str],
    on_line: Optional[Callable[[str, str], None]] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
    timeout: Optional[float] = None,
) -> CliResult:
    """CLIプロセスを実行し、stdout/stderrを行単位でコールバックへ流す。

    キャンセル／タイムアウト時はプロセスツリーを終了させる。
    on_line(source, line): source は 'stdout' / 'stderr'。
    """
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    try:
        proc = subprocess.Popen(command, env=env, **_subprocess_kwargs())
    except FileNotFoundError as e:
        raise YtDlpCliError(f"yt-dlp 実行ファイルが見つかりません: {command[0]}") from e
    except Exception as e:
        raise YtDlpCliError(f"yt-dlp の起動に失敗しました: {e}") from e

    out_q: "queue.Queue[Tuple[Optional[str], str]]" = queue.Queue()

    def reader(stream, source):
        try:
            for line in stream:
                out_q.put((source, line))
        except Exception:
            pass
        finally:
            out_q.put((None, ""))

    threads = []
    for stream, source in ((proc.stdout, "stdout"), (proc.stderr, "stderr")):
        if stream is not None:
            t = threading.Thread(target=reader, args=(stream, source), daemon=True)
            t.start()
            threads.append(t)

    stdout_lines: List[str] = []
    stderr_lines: List[str] = []
    cancelled = False
    timed_out = False
    finished_streams = 0

    import time as _time
    start = _time.monotonic()

    try:
        while finished_streams < len(threads):
            if is_cancelled and is_cancelled():
                cancelled = True
                _terminate_process_tree(proc)
                break
            if timeout is not None and (_time.monotonic() - start) > timeout:
                timed_out = True
                _terminate_process_tree(proc)
                break
            try:
                source, line = out_q.get(timeout=0.2)
            except queue.Empty:
                continue
            if source is None:
                finished_streams += 1
                continue
            if source == "stdout":
                stdout_lines.append(line)
            else:
                stderr_lines.append(line)
            if on_line:
                try:
                    on_line(source, line)
                except YtDlpCancelled:
                    cancelled = True
                    _terminate_process_tree(proc)
                    break

        try:
            returncode = proc.wait(timeout=10)
        except Exception:
            _terminate_process_tree(proc)
            try:
                returncode = proc.wait(timeout=5)
            except Exception:
                returncode = proc.returncode if proc.returncode is not None else -1

        # 残りの出力（終了直後の行）を取り切る
        try:
            while True:
                source, line = out_q.get_nowait()
                if source is None:
                    continue
                if source == "stdout":
                    stdout_lines.append(line)
                else:
                    stderr_lines.append(line)
                if on_line and not cancelled:
                    try:
                        on_line(source, line)
                    except YtDlpCancelled:
                        cancelled = True
        except queue.Empty:
            pass

        return CliResult(returncode, cancelled=cancelled, timed_out=timed_out,
                         stdout_lines=stdout_lines, stderr_lines=stderr_lines)
    finally:
        # 例外時（コールバック例外等）もプロセスとストリームを必ず後始末する
        if proc.poll() is None:
            _terminate_process_tree(proc)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass


def cookie_opts_to_args(cookie_opts: Optional[Dict[str, Any]]) -> List[str]:
    """get_cookie_ydl_opts() が返す辞書をCLI引数へ変換する"""
    if not cookie_opts:
        return []
    args: List[str] = []
    browser_opt = cookie_opts.get("cookiesfrombrowser")
    if browser_opt:
        if isinstance(browser_opt, (tuple, list)):
            browser = str(browser_opt[0]) if browser_opt else ""
            profile = browser_opt[1] if len(browser_opt) > 1 else None
        else:
            browser, profile = str(browser_opt), None
        if browser:
            value = browser
            if profile:
                value = f"{browser}:{profile}"
            args += ["--cookies-from-browser", value]
    cookie_file = cookie_opts.get("cookiefile")
    if cookie_file:
        args += ["--cookies", str(cookie_file)]
    return args


def common_extract_args(
    lang: Optional[str] = None,
    site_type: Optional[str] = None,
    cookie_opts: Optional[Dict[str, Any]] = None,
    ffmpeg_location: Optional[str] = None,
    accept_language_header: Optional[str] = None,
) -> List[str]:
    """解析・タイトル取得・接続テスト共通のCLI引数を構築する"""
    args: List[str] = ["--no-warnings", "--skip-download"]
    args += cookie_opts_to_args(cookie_opts)
    if lang and lang.strip():
        lang_code = lang.strip()
        if accept_language_header:
            args += ["--add-header", accept_language_header]
        if site_type == "youtube":
            args += ["--extractor-args", f"youtube:lang={lang_code}"]
    if ffmpeg_location:
        args += ["--ffmpeg-location", ffmpeg_location]
    return args


def dump_json(
    url: str,
    extra_args: Optional[List[str]] = None,
    bin_dir: Optional[str] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
    timeout: float = 300,
) -> Dict[str, Any]:
    """``--dump-single-json`` で情報取得し dict を返す。失敗時は YtDlpCliError。"""
    command = resolve_ytdlp_command(bin_dir)
    if command is None:
        raise YtDlpCliError(
            "yt-dlp 実行ファイルが見つかりません。設定の『バイナリ管理』から yt-dlp を取得してください。"
        )
    cmd = command + ["--dump-single-json", "--no-warnings", "--skip-download"]
    if extra_args:
        cmd += list(extra_args)
    cmd.append(url)

    result = run_cli_process(cmd, is_cancelled=is_cancelled, timeout=timeout)
    if result.cancelled:
        raise YtDlpCancelled("処理がキャンセルされました。")
    text = result.stdout_text.strip()
    if result.returncode != 0 or not text:
        detail = (result.stderr_text or result.stdout_text).strip()
        msg = detail if detail else f"yt-dlp がエラーコード {result.returncode} で終了しました。"
        raise YtDlpCliError(msg)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise YtDlpCliError(f"yt-dlp の出力（JSON）を解釈できませんでした: {e}") from e
    if not isinstance(data, dict):
        raise YtDlpCliError("yt-dlp の出力（JSON）が不正な形式でした。")
    return data


_VERSION_RE = re.compile(r"\d{4}\.\d{1,2}\.\d{1,2}")


def get_ytdlp_version(bin_dir: Optional[str] = None, timeout: float = 15) -> Optional[str]:
    """現在の yt-dlp バージョンを取得する（exe優先、無ければpip版メタデータ）"""
    command = resolve_ytdlp_command(bin_dir)
    # exe がある場合のみ --version を実行する
    base = Path(bin_dir) if bin_dir else BIN_DIR
    exe = base / ytdlp_exe_filename()
    if exe.exists():
        try:
            result = run_cli_process([str(exe), "--version"], timeout=timeout)
            out = result.stdout_text.strip()
            for line in out.splitlines():
                m = _VERSION_RE.search(line)
                if m:
                    return m.group(0)
            if out:
                return out.splitlines()[0].strip()
        except Exception as e:
            logger.debug(f"yt-dlp --version 失敗: {e}")
    # pip版フォールバックのバージョン表示
    if command is not None and not is_frozen_app():
        try:
            from importlib import metadata
            return metadata.version("yt-dlp")
        except Exception:
            pass
    return None


_PROGRESS_TEMPLATE_RE = re.compile(r"^YTDLP_PROGRESS:(.*?)\|(.*?)\|(.*?)\|(.*)$")
_PROGRESS_DEFAULT_RE = re.compile(
    r"\[download\]\s+(\d+(?:\.\d+)?)%\s+of\s+.*?\bat\s+(\S+)\s+ETA\s+(\S+)"
)
_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")


def parse_progress_line(line: str) -> Optional[Dict[str, Any]]:
    """進捗テンプレート行・デフォルト進捗行を既存progress_cb形式へ変換する"""
    text = line.strip()
    m = _PROGRESS_TEMPLATE_RE.match(text)
    if m:
        pct_str, speed, eta, filename = m.groups()
        pm = _PERCENT_RE.search(pct_str)
        percent = float(pm.group(1)) if pm else 0.0
        return {
            "status": "downloading",
            "percent": percent,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "speed": speed.strip() or "N/A",
            "eta": eta.strip() or "不明",
            "filename": os.path.basename(filename.strip()),
            "raw": {},
        }
    m = _PROGRESS_DEFAULT_RE.search(text)
    if m:
        return {
            "status": "downloading",
            "percent": float(m.group(1)),
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "speed": m.group(2),
            "eta": m.group(3),
            "filename": "",
            "raw": {},
        }
    return None
