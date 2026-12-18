import json
import os
import shutil
import sys
import subprocess
import logging
import urllib.request
from datetime import datetime
from typing import Callable, List, Optional

from core.paths import APP_DIR, BACKUP_DIR, get_app_version

logger = logging.getLogger(__name__)

PYPI_YTDLP_JSON_URL = "https://pypi.org/pypi/yt-dlp/json"
GITHUB_YTDLP_LATEST_API = "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest"


def get_ytdlp_library_version() -> str:
    """実行エンジンとして利用している yt-dlp Python パッケージのバージョンを取得する"""
    try:
        import yt_dlp.version
        return yt_dlp.version.__version__
    except Exception:
        return "不明"


def get_ytdlp_installed_version() -> str:
    """ディスク上にインストールされている yt-dlp パッケージのバージョンを取得する"""
    try:
        from importlib import metadata
        return metadata.version("yt-dlp")
    except Exception:
        return get_ytdlp_library_version()


def is_frozen_app() -> bool:
    """PyInstaller 等のフリーズ実行（exe）かどうか"""
    return bool(getattr(sys, "frozen", False))


def normalize_version(version: Optional[str]) -> str:
    return (version or "").strip().lstrip("vV")


def _fetch_json(url: str, timeout: int = 15):
    headers = {"User-Agent": f"YtdlpGUI/{get_app_version()}"}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def fetch_latest_ytdlp_version() -> str:
    """PyPI（失敗時は GitHub Releases）から yt-dlp の最新バージョンを取得する"""
    errors: List[str] = []
    try:
        data = _fetch_json(PYPI_YTDLP_JSON_URL)
        ver = normalize_version(data.get("info", {}).get("version"))
        if ver:
            return ver
    except Exception as e:
        errors.append(f"PyPI: {e}")

    try:
        data = _fetch_json(GITHUB_YTDLP_LATEST_API)
        ver = normalize_version(data.get("tag_name"))
        if ver:
            return ver
    except Exception as e:
        errors.append(f"GitHub: {e}")

    raise RuntimeError("yt-dlp の最新バージョン情報を取得できませんでした: " + " / ".join(errors))


def update_ytdlp_library(
    progress_cb: Optional[Callable[[int, str], None]] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> str:
    """
    pip を使って yt-dlp パッケージを最新版へ更新する。
    更新後のコードはプロセス再起動後に有効になる。
    戻り値: 完了メッセージ
    """
    if is_frozen_app():
        raise RuntimeError(
            "実行ファイル(exe)版では yt-dlp ライブラリを直接更新できません。\n"
            "ソースから実行する場合は pip で更新できます。exe版はアプリを再ビルドしてください。"
        )

    def emit(pct: int, msg: str):
        if progress_cb:
            progress_cb(pct, msg)

    emit(5, "yt-dlp の最新バージョンを確認中...")
    try:
        latest = fetch_latest_ytdlp_version()
        package_spec = f"yt-dlp=={latest}"
    except Exception as e:
        logger.warning(f"最新バージョン取得に失敗したため単純アップグレードを実行します: {e}")
        latest = ""
        package_spec = "yt-dlp"

    if is_cancelled and is_cancelled():
        raise RuntimeError("更新がキャンセルされました。")

    emit(15, f"{package_spec} を pip でインストール中...")
    cmd = [
        sys.executable, "-m", "pip", "install",
        "--upgrade", "--disable-pip-version-check", "--no-input",
        package_spec,
    ]
    kwargs = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    tail: List[str] = []
    pct = 20
    try:
        proc = subprocess.Popen(cmd, **kwargs)
    except Exception as e:
        raise RuntimeError(f"pip の起動に失敗しました: {e}") from e

    try:
        # pip 実行中は強制終了させない（パッケージ環境破損を防ぐ）。
        # キャンセルは pip 起動前の事前チェックのみで扱う。
        assert proc.stdout is not None
        for line in proc.stdout:
            text = line.strip()
            if text:
                tail.append(text)
                if len(tail) > 20:
                    tail.pop(0)
                pct = min(90, pct + 3)
                emit(pct, text)
        returncode = proc.wait()
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f"pip 実行中にエラーが発生しました: {e}") from e

    if returncode != 0:
        detail = "\n".join(tail[-10:])
        raise RuntimeError(f"pip による yt-dlp の更新に失敗しました (exit={returncode}):\n{detail}")

    installed = get_ytdlp_installed_version()
    emit(100, "yt-dlp の更新が完了しました。")
    return f"yt-dlp を {installed} に更新しました。\n反映にはアプリの再起動が必要です。"


def migrate_legacy_directories():
    """
    起動時に yt-dlp_versions/ があり bin_versions/yt-dlp/ がなければ中身を移動し、
    旧ディレクトリを削除する。版名不明は unknown_<日時> とする。
    """
    legacy_dir = APP_DIR / "yt-dlp_versions"
    new_ytdlp_backup = BACKUP_DIR / "yt-dlp"

    if legacy_dir.exists() and legacy_dir.is_dir():
        try:
            if not new_ytdlp_backup.exists():
                new_ytdlp_backup.mkdir(parents=True, exist_ok=True)
                for item in legacy_dir.iterdir():
                    if item.is_dir():
                        target_dir_name = item.name.strip()
                        if not target_dir_name or target_dir_name == "不明":
                            target_dir_name = f"unknown_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
                        dest = new_ytdlp_backup / target_dir_name
                        shutil.move(str(item), str(dest))
                        logger.info(f"旧バックアップを移行しました: {item} -> {dest}")
                    else:
                        dest = new_ytdlp_backup / f"unknown_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
                        dest.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(item), str(dest / item.name))

            # 旧ディレクトリの削除
            shutil.rmtree(legacy_dir, ignore_errors=True)
            logger.info("旧ディレクトリ yt-dlp_versions を削除しました。")
        except Exception as e:
            logger.error(f"旧バックアップ移行エラー: {e}")
