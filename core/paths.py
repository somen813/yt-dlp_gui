import os
import sys
from pathlib import Path


def app_dir() -> Path:
    """
    アプリケーションの基準ディレクトリを取得する。
    PyInstaller等のフリーズ環境では実行可能ファイル(exe)の親ディレクトリ、
    通常スクリプト実行時は core ディレクトリの親（プロジェクトルート）を返す。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


APP_DIR = app_dir()
BIN_DIR = APP_DIR / "bin"
BACKUP_DIR = APP_DIR / "bin_versions"
DATA_DIR = APP_DIR / "data"
TEMP_DIR = DATA_DIR / "tmp"
LOGS_DIR = DATA_DIR / "logs"
SETTINGS_PATH = DATA_DIR / "settings.json"

# フォールバック（VERSION ファイルが読めない場合）
_FALLBACK_APP_VERSION = "1.3.0"


def get_app_version() -> str:
    """VERSION ファイルからアプリバージョンを取得する（単一情報源）"""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "VERSION")
    candidates.append(APP_DIR / "VERSION")
    for path in candidates:
        try:
            ver = path.read_text(encoding="utf-8").strip()
            if ver:
                return ver.lstrip("vV")
        except OSError:
            continue
    return _FALLBACK_APP_VERSION
