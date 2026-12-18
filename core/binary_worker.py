import logging
from typing import Optional, Dict, Any, List
from PySide6.QtCore import QThread, Signal

from core.binary_manager import BinaryManager
from core.updater import (
    fetch_latest_ytdlp_version,
    get_ytdlp_library_version,
    update_ytdlp_library,
)

logger = logging.getLogger(__name__)


class YtDlpLibraryWorker(QThread):
    """
    yt-dlp Python ライブラリの最新版確認・pip 更新を行う非同期ワーカー。
    op: 'check' | 'update'
    """
    progress = Signal(int, str)          # pct, message
    check_finished = Signal(str, str)    # latest_version, current_version
    update_finished = Signal(str)        # message
    error = Signal(str)

    def __init__(self, op: str, parent=None):
        super().__init__(parent)
        self.op = op
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True

    def run(self):
        try:
            if self.op == "check":
                self.progress.emit(10, "yt-dlp の最新版を確認中...")
                latest = fetch_latest_ytdlp_version()
                current = get_ytdlp_library_version()
                if self._is_cancelled:
                    self.error.emit("確認処理がキャンセルされました。")
                    return
                self.progress.emit(100, f"最新版: {latest}")
                self.check_finished.emit(latest, current)
            elif self.op == "update":
                def prog_cb(pct: int, msg: str):
                    self.progress.emit(pct, msg)

                msg = update_ytdlp_library(progress_cb=prog_cb)
                self.update_finished.emit(msg)
            else:
                raise ValueError(f"未知の操作: {self.op}")
        except Exception as e:
            logger.error(f"YtDlpLibraryWorker エラー ({self.op}): {e}")
            self.error.emit(str(e))


class BinaryWorker(QThread):
    """
    バイナリ管理用の非同期ワーカースレッド。
    操作 (op):
      - 'check': リモートリリース一覧の取得 (最新・候補一覧)
      - 'update': 指定リリースまたは最新版への更新
      - 'rollback': ローカルのバックアップ世代へのロールバック
    """
    progress = Signal(int, str)       # pct, message
    finished = Signal(str, str)       # name, message
    error = Signal(str, str)          # name, error_message
    remote_list = Signal(str, list)   # name, list_of_releases

    def __init__(
        self,
        manager: BinaryManager,
        name: str,
        op: str,
        release: Optional[Dict[str, Any]] = None,
        target_generation: Optional[str] = None,
        variant: str = "master-latest-win64-gpl",
        include_prerelease: bool = False,
        keep_generations: int = 3,
        parent=None
    ):
        super().__init__(parent)
        self.manager = manager
        self.name = name
        self.op = op
        self.release = release
        self.target_generation = target_generation
        self.variant = variant
        self.include_prerelease = include_prerelease
        self.keep_generations = keep_generations
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True

    def run(self):
        try:
            if self.op == "check":
                self.progress.emit(10, f"{self.name} の最新情報を取得中...")
                remotes = self.manager.list_remote(self.name, include_prerelease=self.include_prerelease)
                if self._is_cancelled:
                    self.error.emit(self.name, "確認処理がキャンセルされました。")
                    return
                self.progress.emit(100, f"{self.name} の情報を取得しました。")
                self.remote_list.emit(self.name, remotes)

            elif self.op == "update":
                def prog_cb(pct: int, msg: str):
                    if not self._is_cancelled:
                        self.progress.emit(pct, msg)

                def is_canc():
                    return self._is_cancelled

                succ, msg = self.manager.update(
                    name=self.name,
                    release=self.release,
                    variant=self.variant,
                    include_prerelease=self.include_prerelease,
                    keep_generations=self.keep_generations,
                    progress_cb=prog_cb,
                    is_cancelled=is_canc
                )
                if self._is_cancelled:
                    self.error.emit(self.name, "更新がキャンセルされました。")
                    return
                self.finished.emit(self.name, msg)

            elif self.op == "rollback":
                if not self.target_generation:
                    raise ValueError("ロールバック先の世代が指定されていません。")
                self.progress.emit(20, f"{self.name} を世代 '{self.target_generation}' に切り替え中...")
                succ, msg = self.manager.rollback(self.name, self.target_generation)
                if self._is_cancelled:
                    self.error.emit(self.name, "切り替え処理がキャンセルされました。")
                    return
                self.progress.emit(100, "切り替え完了")
                self.finished.emit(self.name, msg)

            else:
                raise ValueError(f"未知の操作: {self.op}")

        except Exception as e:
            logger.error(f"BinaryWorker エラー ({self.name}, {self.op}): {e}", exc_info=True)
            self.error.emit(self.name, str(e))
