import shutil
import logging
from datetime import datetime

from core.paths import APP_DIR, BACKUP_DIR

logger = logging.getLogger(__name__)


def get_ytdlp_library_version() -> str:
    """実行エンジンとして利用している yt-dlp Python パッケージのバージョンを取得する"""
    try:
        import yt_dlp.version
        return yt_dlp.version.__version__
    except Exception:
        return "不明"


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
