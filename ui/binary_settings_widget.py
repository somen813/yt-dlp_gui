import os
import sys
import subprocess
from typing import Dict, Any, Optional, List, Callable
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QGroupBox, QProgressBar, QMessageBox, QFrame,
    QFileDialog
)

from core.paths import BIN_DIR
from core.binary_manager import BinaryManager
from core.binary_worker import BinaryWorker


class BinaryPanel(QGroupBox):
    """yt-dlp または ffmpeg 用の操作パネルコンポーネント"""
    log_signal = Signal(str)
    operation_started = Signal()
    operation_finished = Signal()

    def __init__(
        self,
        name: str,
        display_name: str,
        manager: BinaryManager,
        get_settings_func: Callable[[], Dict[str, Any]],
        parent=None
    ):
        super().__init__(display_name, parent)
        self.binary_name = name
        self.display_name = display_name
        self.manager = manager
        self.get_settings = get_settings_func
        self.current_worker: Optional[BinaryWorker] = None
        self.latest_release: Optional[Dict[str, Any]] = None
        self.remote_releases: List[Dict[str, Any]] = []

        self._init_ui()
        self.refresh_versions()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        # 1. バージョン情報表示行
        ver_layout = QHBoxLayout()
        self.lbl_current = QLabel("現在の版: 取得中...")
        self.lbl_current.setStyleSheet("font-weight: bold;")
        self.lbl_latest = QLabel("最新版: 未確認")
        self.lbl_latest.setStyleSheet("color: #aaa;")
        ver_layout.addWidget(self.lbl_current)
        ver_layout.addWidget(self.lbl_latest)
        ver_layout.addStretch()

        self.btn_check = QPushButton("確認")
        self.btn_check.clicked.connect(self.check_latest)
        ver_layout.addWidget(self.btn_check)

        self.btn_update = QPushButton("最新版に更新")
        self.btn_update.setStyleSheet("background-color: #007acc; color: white; font-weight: bold;")
        self.btn_update.clicked.connect(self.update_to_latest)
        self.btn_update.setEnabled(False)
        ver_layout.addWidget(self.btn_update)

        layout.addLayout(ver_layout)

        if self.binary_name == "yt-dlp":
            desc_text = "動画の解析・ダウンロードを行う本体です。更新前の版は自動でバックアップされ、後から戻せます。"
        else:
            desc_text = "動画と音声のマージ・変換・メタデータ処理に使います。更新前の版は自動でバックアップされ、後から戻せます。"
        desc_label = QLabel(desc_text)
        desc_label.setWordWrap(True)
        desc_label.setStyleSheet("color: #aaa;")
        layout.addWidget(desc_label)

        # 2. バージョン切替行 (ローカルバックアップ / リモートリリース)
        switch_layout = QHBoxLayout()
        switch_layout.addWidget(QLabel("版選択:"))

        self.combo_versions = QComboBox()
        self.combo_versions.setMinimumWidth(260)
        self.combo_versions.setToolTip(
            "「ローカル保存」は更新前のバックアップ版（ダウンロード不要）です。"
            "「GitHub」はダウンロードして導入する版です。"
        )
        switch_layout.addWidget(self.combo_versions, stretch=1)

        self.btn_switch = QPushButton("この版に切替")
        self.btn_switch.clicked.connect(self.switch_version)
        self.btn_switch.setEnabled(False)
        switch_layout.addWidget(self.btn_switch)

        layout.addLayout(switch_layout)

        # 3. 進捗バー & キャンセル
        prog_layout = QHBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        prog_layout.addWidget(self.progress_bar, stretch=1)

        self.btn_cancel = QPushButton("キャンセル")
        self.btn_cancel.setVisible(False)
        self.btn_cancel.clicked.connect(self.cancel_operation)
        prog_layout.addWidget(self.btn_cancel)

        layout.addLayout(prog_layout)

    def refresh_versions(self):
        """現在のバージョンおよびバックアップ世代一覧を更新"""
        cur = self.manager.current_version(self.binary_name)
        if cur:
            self.lbl_current.setText(f"現在の版: {cur}")
        else:
            self.lbl_current.setText("現在の版: 未インストール")

        self.combo_versions.clear()
        backups = self.manager.list_backups(self.binary_name)
        if backups:
            for b in backups:
                self.combo_versions.addItem(f"[ローカル保存] {b}", ("local", b))
        else:
            self.combo_versions.addItem("保存済みバックアップなし", ("none", None))

        self.btn_switch.setEnabled(bool(backups))
        self._update_button_states()

    def _update_button_states(self):
        cur = self.manager.current_version(self.binary_name)
        if not self.latest_release:
            self.btn_update.setEnabled(False)
            return

        latest_tag = self.latest_release.get("tag", "").strip()
        has_update = self.manager.is_update_available(
            self.binary_name, latest_tag, current_version=cur
        )
        self.btn_update.setEnabled(bool(has_update))

    def is_busy(self) -> bool:
        return self.current_worker is not None and self.current_worker.isRunning()

    def shutdown(self, wait_ms: int = 5000):
        """実行中のワーカーを安全に停止する"""
        worker = self.current_worker
        if worker is not None and worker.isRunning():
            worker.cancel()
            worker.wait(wait_ms)

    def check_latest(self):
        """リモートの最新リリースを確認"""
        self._set_busy(True, "最新情報を確認中...")
        settings = self.get_settings()
        bin_settings = settings.get("binaries", {})
        include_prerelease = bin_settings.get("include_prerelease", False)

        self.current_worker = BinaryWorker(
            manager=self.manager,
            name=self.binary_name,
            op="check",
            include_prerelease=include_prerelease,
            parent=self
        )
        self.current_worker.progress.connect(self._on_progress)
        self.current_worker.remote_list.connect(self._on_remote_list)
        self.current_worker.error.connect(self._on_error)
        self.current_worker.start()

    def _on_remote_list(self, name: str, remotes: list):
        self._set_busy(False)
        if not remotes:
            self.lbl_latest.setText("最新版: リリースなし")
            return

        self.remote_releases = remotes
        self.latest_release = remotes[0]
        latest_tag = self.latest_release.get("tag", "")
        self.lbl_latest.setText(f"最新版: {latest_tag}")

        # コンボボックスにリモート候補も追記
        current_data = [self.combo_versions.itemData(i) for i in range(self.combo_versions.count())]
        backups = [d[1] for d in current_data if d and d[0] == "local"]

        self.combo_versions.clear()
        for b in backups:
            self.combo_versions.addItem(f"[ローカル保存] {b}", ("local", b))

        for r in remotes:
            tag = r.get("tag", "")
            self.combo_versions.addItem(f"[GitHub] {tag}", ("remote", r))

        self.btn_switch.setEnabled(self.combo_versions.count() > 0)
        self._update_button_states()
        self.log_signal.emit(f"[{self.display_name}] 最新バージョン情報取得: {latest_tag}")

    def update_to_latest(self):
        """最新版に更新"""
        if not self.latest_release:
            return
        tag = self.latest_release.get("tag", "")
        ret = QMessageBox.question(
            self,
            "更新確認",
            f"{self.display_name} を最新版 ({tag}) に更新しますか？\n（更新前のバージョンはバックアップされます）",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes
        )
        if ret != QMessageBox.Yes:
            return

        self._start_update(self.latest_release)

    def switch_version(self):
        """コンボボックスで選択された版に切り替え"""
        idx = self.combo_versions.currentIndex()
        if idx < 0:
            return
        item_data = self.combo_versions.itemData(idx)
        if not item_data or item_data[0] == "none":
            return

        mode, val = item_data
        if mode == "local":
            ret = QMessageBox.question(
                self,
                "切替確認",
                f"{self.display_name} をローカル保存版 '{val}' に切り替えますか？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes
            )
            if ret != QMessageBox.Yes:
                return

            self._set_busy(True, f"世代 '{val}' に切替中...")
            self.current_worker = BinaryWorker(
                manager=self.manager,
                name=self.binary_name,
                op="rollback",
                target_generation=val,
                parent=self
            )
            self.current_worker.progress.connect(self._on_progress)
            self.current_worker.finished.connect(self._on_finished)
            self.current_worker.error.connect(self._on_error)
            self.current_worker.start()

        elif mode == "remote":
            tag = val.get("tag", "")
            ret = QMessageBox.question(
                self,
                "導入確認",
                f"{self.display_name} を GitHub リリース '{tag}' に更新・切り替えますか？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes
            )
            if ret != QMessageBox.Yes:
                return
            self._start_update(val)

    def _start_update(self, release: Dict[str, Any]):
        self._set_busy(True, "更新準備中...", show_progress=True)
        settings = self.get_settings()
        bin_settings = settings.get("binaries", {})
        variant = bin_settings.get("ffmpeg_variant", "master-latest-win64-gpl")
        keep_gen = bin_settings.get("keep_generations", 3)
        include_prerelease = bin_settings.get("include_prerelease", False)

        self.current_worker = BinaryWorker(
            manager=self.manager,
            name=self.binary_name,
            op="update",
            release=release,
            variant=variant,
            include_prerelease=include_prerelease,
            keep_generations=keep_gen,
            parent=self
        )
        self.current_worker.progress.connect(self._on_progress)
        self.current_worker.finished.connect(self._on_finished)
        self.current_worker.error.connect(self._on_error)
        self.current_worker.start()

    def cancel_operation(self):
        if self.current_worker and self.current_worker.isRunning():
            self.current_worker.cancel()
            self.btn_cancel.setEnabled(False)
            self.btn_cancel.setText("中止中...")

    def _set_busy(self, busy: bool, status_msg: str = "", show_progress: bool = True):
        self.btn_check.setEnabled(not busy)
        self.btn_update.setEnabled(not busy)
        self.btn_switch.setEnabled(not busy)
        self.combo_versions.setEnabled(not busy)

        if busy:
            self.operation_started.emit()
            if show_progress:
                self.progress_bar.setVisible(True)
                self.progress_bar.setValue(0)
            self.btn_cancel.setVisible(show_progress)
            self.btn_cancel.setEnabled(True)
            self.btn_cancel.setText("キャンセル")
        else:
            self.operation_finished.emit()
            self.progress_bar.setVisible(False)
            self.btn_cancel.setVisible(False)
            self.refresh_versions()

    def _on_progress(self, pct: int, msg: str):
        self.progress_bar.setValue(pct)
        self.log_signal.emit(f"[{self.display_name}] {msg}")

    def _on_finished(self, name: str, msg: str):
        self._set_busy(False)
        self.log_signal.emit(f"[{self.display_name}] 完了: {msg}")
        QMessageBox.information(self, "完了", msg)

    def _on_error(self, name: str, err: str):
        self._set_busy(False)
        self.log_signal.emit(f"[{self.display_name}] エラー: {err}")
        if "キャンセル" in str(err):
            return
        QMessageBox.critical(self, "エラー", f"{self.display_name} の処理中にエラーが発生しました:\n\n{err}\n\n詳細はログをご確認ください。")


class BinarySettingsWidget(QWidget):
    """設定ダイアログ内の「バイナリ管理」タブウィジェット"""
    log_signal = Signal(str)
    operation_state_changed = Signal(bool)  # is_busy

    def __init__(
        self,
        manager: BinaryManager,
        get_settings_func: Callable[[], Dict[str, Any]],
        parent=None
    ):
        super().__init__(parent)
        self.manager = manager
        self.get_settings = get_settings_func
        self._busy_count = 0
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        # 1. yt-dlp パネル (単体実行ファイル)
        self.panel_ytdlp = BinaryPanel("yt-dlp", "yt-dlp 管理", self.manager, self.get_settings, self)
        self.panel_ytdlp.log_signal.connect(self.log_signal)
        self.panel_ytdlp.operation_started.connect(self._on_sub_started)
        self.panel_ytdlp.operation_finished.connect(self._on_sub_finished)
        layout.addWidget(self.panel_ytdlp)

        # 2. ffmpeg パネル
        self.panel_ffmpeg = BinaryPanel("ffmpeg", "FFmpeg (ffprobe含む) 管理", self.manager, self.get_settings, self)
        self.panel_ffmpeg.log_signal.connect(self.log_signal)
        self.panel_ffmpeg.operation_started.connect(self._on_sub_started)
        self.panel_ffmpeg.operation_finished.connect(self._on_sub_finished)
        layout.addWidget(self.panel_ffmpeg)

        # 3. 下部情報（BIN_DIR 絶対パスとフォルダを開くボタン）
        bottom_box = QGroupBox("インストール先フォルダ")
        bottom_layout = QHBoxLayout(bottom_box)

        lbl_path = QLabel(f"<b>フォルダ:</b> {BIN_DIR.resolve()}")
        lbl_path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        bottom_layout.addWidget(lbl_path, stretch=1)

        btn_open = QPushButton("フォルダを開く")
        btn_open.clicked.connect(self._open_bin_dir)
        bottom_layout.addWidget(btn_open)

        layout.addWidget(bottom_box)
        layout.addStretch()

    def _on_sub_started(self):
        self._busy_count += 1
        self.operation_state_changed.emit(True)

    def _on_sub_finished(self):
        self._busy_count = max(0, self._busy_count - 1)
        if self._busy_count == 0:
            self.operation_state_changed.emit(False)

    def _open_bin_dir(self):
        BIN_DIR.mkdir(parents=True, exist_ok=True)
        path_str = str(BIN_DIR.resolve())
        if sys.platform == "win32":
            os.startfile(path_str)
        elif sys.platform == "darwin":
            subprocess.run(["open", path_str])
        else:
            subprocess.run(["xdg-open", path_str])

    def refresh_panels(self):
        self.panel_ytdlp.refresh_versions()
        self.panel_ffmpeg.refresh_versions()

    def is_busy(self) -> bool:
        return (
            self._busy_count > 0
            or self.panel_ytdlp.is_busy()
            or self.panel_ffmpeg.is_busy()
        )

    def shutdown(self, wait_ms: int = 5000):
        """実行中のバイナリ操作ワーカーを停止する"""
        self.panel_ytdlp.shutdown(wait_ms)
        self.panel_ffmpeg.shutdown(wait_ms)

    def set_controls_enabled(self, enabled: bool):
        """ダウンロード実行中などに更新・切替を無効化する"""
        self.panel_ytdlp.setEnabled(enabled)
        self.panel_ffmpeg.setEnabled(enabled)
