import os
import copy
import json
import logging
from typing import Dict, Any, Optional, List, Tuple

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QTabWidget, QTextEdit, QFileDialog, QMessageBox,
    QFrame, QDialog, QComboBox, QGroupBox, QRadioButton, QButtonGroup,
    QCheckBox, QSpinBox
)

from core.paths import APP_DIR, BIN_DIR, SETTINGS_PATH, get_app_version
from core.binary_manager import BinaryManager
from core.binary_worker import BinaryWorker
from core.cookie_helper import (
    get_cookie_ydl_opts,
    test_youtube_connection,
    clean_ansi_codes,
    validate_cookie_settings,
)
from core.ytdlp_cli import resolve_ytdlp_command
from ui.single_download_tab import SingleDownloadTab
from ui.batch_download_tab import BatchDownloadTab
from ui.rename_tab import RenameTab
from ui.binary_settings_widget import BinarySettingsWidget

logger = logging.getLogger(__name__)

APP_VERSION = get_app_version()


class CookieTestThread(QThread):
    """Cookie設定の接続テストを非同期で実行するスレッド"""
    test_result_signal = Signal(bool, str)

    def __init__(self, cookie_opts: Dict[str, Any], parent=None):
        super().__init__(parent)
        self.cookie_opts = cookie_opts
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True

    def run(self):
        succ, msg = test_youtube_connection(
            self.cookie_opts, is_cancelled=lambda: self._is_cancelled
        )
        self.test_result_signal.emit(succ, msg)


class SettingsDialog(QDialog):
    """一般設定・Cookie設定・バイナリ管理を統合した設定ダイアログ"""
    log_signal = Signal(str)
    binary_operation_state_changed = Signal(bool)

    def __init__(
        self,
        settings: Dict[str, Any],
        binary_manager: BinaryManager,
        is_busy_with_tasks_func,
        parent=None
    ):
        super().__init__(parent)
        # 編集は作業コピーに対して行い、OK時のみ本体へ反映する
        self.settings = copy.deepcopy(settings)
        self.binary_manager = binary_manager
        self.is_busy_with_tasks = is_busy_with_tasks_func
        self.test_thread: Optional[CookieTestThread] = None

        self.setWindowTitle("設定")
        self.setMinimumWidth(640)
        self.resize(680, 560)
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        self.tab_widget = QTabWidget()

        # タブ1: バイナリ管理（ウィジェット自体はここで生成し、表示順は下で再整理する）
        self.binary_widget = BinarySettingsWidget(
            manager=self.binary_manager,
            get_settings_func=lambda: self.settings,
            parent=self
        )
        self.binary_widget.log_signal.connect(self.log_signal)
        self.binary_widget.operation_state_changed.connect(self.binary_operation_state_changed)

        # タブ2: Cookie設定
        self.cookie_tab_widget = QWidget()
        self._setup_cookie_tab(self.cookie_tab_widget)

        # 表示順: Cookie設定 → バイナリ管理 → バイナリ詳細設定
        self.tab_widget.addTab(self.cookie_tab_widget, "Cookie設定 (YouTube認証)")
        self.tab_widget.addTab(self.binary_widget, "バイナリ管理")

        # タブ3: バイナリ詳細設定
        self.bin_config_widget = QWidget()
        self._setup_bin_config_tab(self.bin_config_widget)
        self.tab_widget.addTab(self.bin_config_widget, "バイナリ詳細設定")

        layout.addWidget(self.tab_widget, stretch=1)

        # 閉じるボタン
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        self.btn_close = QPushButton("閉じる")
        self.btn_close.clicked.connect(self.accept)
        btn_layout.addWidget(self.btn_close)
        layout.addLayout(btn_layout)

    def _setup_cookie_tab(self, parent_widget: QWidget):
        layout = QVBoxLayout(parent_widget)
        layout.setSpacing(12)

        desc_label = QLabel(
            "YouTubeで「Sign in to confirm you’re not a bot」等のBot判定エラーが\n"
            "発生する場合に、ブラウザの認証CookieやCookieファイルを連携して回避します。"
        )
        desc_label.setStyleSheet("color: #ccc; font-size: 12px;")
        layout.addWidget(desc_label)

        group = QGroupBox("認証方式")
        group_layout = QVBoxLayout(group)

        self.btn_group = QButtonGroup(self)
        self.radio_none = QRadioButton("Cookieを使用しない（通常）")
        self.btn_group.addButton(self.radio_none, 0)
        group_layout.addWidget(self.radio_none)

        # ブラウザから取得
        self.radio_browser = QRadioButton("ブラウザからCookieを自動取得:")
        self.btn_group.addButton(self.radio_browser, 1)

        browser_layout = QHBoxLayout()
        browser_layout.setContentsMargins(20, 0, 0, 0)
        browser_layout.addWidget(self.radio_browser)
        self.combo_browser = QComboBox()
        self.combo_browser.addItems(["Chrome", "Edge", "Firefox", "Brave", "Opera", "Vivaldi"])
        saved_browser = self.settings.get("cookie_browser", "Chrome")
        idx = self.combo_browser.findText(saved_browser, Qt.MatchFixedString)
        if idx >= 0:
            self.combo_browser.setCurrentIndex(idx)
        browser_layout.addWidget(self.combo_browser)
        browser_layout.addStretch()
        group_layout.addLayout(browser_layout)

        # Cookieファイルから取得
        self.radio_file = QRadioButton("Cookieファイル (.txt) を指定:")
        self.btn_group.addButton(self.radio_file, 2)

        file_layout = QHBoxLayout()
        file_layout.setContentsMargins(20, 0, 0, 0)
        file_layout.addWidget(self.radio_file)
        self.file_input = QLineEdit()
        self.file_input.setPlaceholderText("C:/path/to/cookies.txt")
        self.file_input.setText(self.settings.get("cookie_file_path", ""))
        file_layout.addWidget(self.file_input)

        browse_btn = QPushButton("参照...")
        browse_btn.clicked.connect(self._browse_cookie_file)
        file_layout.addWidget(browse_btn)
        group_layout.addLayout(file_layout)

        hint_label = QLabel(
            "※ 最新のChrome/EdgeではOSの暗号化保護により直接取得できない場合があります。\n"
            "   その場合はブラウザ拡張機能（Get cookies.txt LOCALLY 等）で書き出した\n"
            "   cookies.txt ファイルを指定すると最も確実に動作します。"
        )
        hint_label.setStyleSheet("color: #888; font-size: 11px;")
        group_layout.addWidget(hint_label)

        self.cookie_mode_desc = QLabel("")
        self.cookie_mode_desc.setWordWrap(True)
        self.cookie_mode_desc.setStyleSheet("color: #aaa;")
        group_layout.addWidget(self.cookie_mode_desc)
        for radio in (self.radio_none, self.radio_browser, self.radio_file):
            radio.toggled.connect(lambda _checked=False: self._update_cookie_mode_desc())

        layout.addWidget(group)

        # 現在のモードを反映
        current_mode = self.settings.get("cookie_mode", "none")
        if current_mode == "browser":
            self.radio_browser.setChecked(True)
        elif current_mode == "file":
            self.radio_file.setChecked(True)
        else:
            self.radio_none.setChecked(True)
        self._update_cookie_mode_desc()

        # テスト接続エリア
        test_group = QGroupBox("接続テスト")
        test_layout = QVBoxLayout(test_group)

        self.test_btn = QPushButton("設定をテスト（YouTubeへの接続確認）")
        self.test_btn.clicked.connect(self._run_connection_test)
        test_layout.addWidget(self.test_btn)

        self.test_cancel_btn = QPushButton("テストをキャンセル")
        self.test_cancel_btn.setEnabled(False)
        self.test_cancel_btn.clicked.connect(self._cancel_connection_test)
        test_layout.addWidget(self.test_cancel_btn)

        self.test_result_label = QLabel("テスト未実行")
        self.test_result_label.setWordWrap(True)
        self.test_result_label.setStyleSheet("color: #aaa; padding: 4px;")
        test_layout.addWidget(self.test_result_label)

        layout.addWidget(test_group)
        layout.addStretch()

    def _update_cookie_mode_desc(self):
        """選択中のCookie方式に合わせて補足説明を切り替える"""
        if self.radio_browser.isChecked():
            text = "選択したブラウザのプロファイルからCookieを読み取ります。最新Chrome/EdgeではOSの暗号化により取得できない場合があります。"
        elif self.radio_file.isChecked():
            text = "エクスポートしたcookies.txtファイルを使用します。ブラウザ直接取得がうまくいかない場合に最も確実な方式です。"
        else:
            text = "Cookieなしで接続します。YouTubeでBot検証エラーが出る場合のみ、他の方式をお試しください。"
        self.cookie_mode_desc.setText(text)

    def _setup_bin_config_tab(self, parent_widget: QWidget):
        layout = QVBoxLayout(parent_widget)
        layout.setSpacing(12)

        bin_settings = self.settings.get("binaries", {})

        group = QGroupBox("更新・ダウンロード設定")
        g_layout = QVBoxLayout(group)
        g_layout.setSpacing(10)

        # 起動時チェック
        self.chk_auto_check = QCheckBox("起動時にバイナリの最新版を自動確認する")
        self.chk_auto_check.setChecked(bin_settings.get("auto_check_on_startup", True))
        self.chk_auto_check.toggled.connect(self._on_bin_config_changed)
        g_layout.addWidget(self.chk_auto_check)

        # プレリリースを含めるか
        self.chk_prerelease = QCheckBox("プレリリース版 (Pre-release) を候補に含める")
        self.chk_prerelease.setChecked(bin_settings.get("include_prerelease", False))
        self.chk_prerelease.toggled.connect(self._on_bin_config_changed)
        g_layout.addWidget(self.chk_prerelease)

        # FFmpeg バリアント
        var_layout = QHBoxLayout()
        var_layout.addWidget(QLabel("FFmpeg ビルド種別 (variant):"))
        self.combo_variant = QComboBox()
        self.combo_variant.addItems([
            "master-latest-win64-gpl",
            "autobuild-latest-win64-gpl",
            "master-latest-win64-gpl-shared"
        ])
        saved_variant = bin_settings.get("ffmpeg_variant", "master-latest-win64-gpl")
        idx = self.combo_variant.findText(saved_variant)
        if idx >= 0:
            self.combo_variant.setCurrentIndex(idx)
        else:
            self.combo_variant.setEditText(saved_variant)
        self.combo_variant.currentTextChanged.connect(self._on_bin_config_changed)
        var_layout.addWidget(self.combo_variant, stretch=1)
        g_layout.addLayout(var_layout)

        # 保持世代数
        keep_layout = QHBoxLayout()
        keep_layout.addWidget(QLabel("バックアップ保持世代数:"))
        self.spin_keep_gen = QSpinBox()
        self.spin_keep_gen.setRange(1, 20)
        self.spin_keep_gen.setValue(bin_settings.get("keep_generations", 3))
        self.spin_keep_gen.valueChanged.connect(self._on_bin_config_changed)
        keep_layout.addWidget(self.spin_keep_gen)

        # バイナリ詳細設定の補足（ツールチップ）
        self.chk_auto_check.setToolTip("起動時、yt-dlpとffmpegの最新版があるか自動で確認します。")
        self.chk_prerelease.setToolTip("通常版に加えて開発版（プレリリース）を更新候補に含めます。通常はオフ推奨です。")
        self.combo_variant.setToolTip("ダウンロードするffmpegビルドの種類です。通常はデフォルトのままで構いません。")
        self.spin_keep_gen.setToolTip("更新前に自動バックアップする過去版の保持数です。多いほどロールバック先が増えますが容量を使います。")
        keep_layout.addStretch()
        g_layout.addLayout(keep_layout)

        layout.addWidget(group)
        layout.addStretch()

    def _on_bin_config_changed(self):
        if "binaries" not in self.settings:
            self.settings["binaries"] = {}
        self.settings["binaries"]["auto_check_on_startup"] = self.chk_auto_check.isChecked()
        self.settings["binaries"]["include_prerelease"] = self.chk_prerelease.isChecked()
        self.settings["binaries"]["ffmpeg_variant"] = self.combo_variant.currentText().strip()
        self.settings["binaries"]["keep_generations"] = self.spin_keep_gen.value()

    def _browse_cookie_file(self):
        self.radio_file.setChecked(True)
        path, _ = QFileDialog.getOpenFileName(
            self, "Cookieファイル（cookies.txt）の選択",
            os.path.expanduser("~"), "Text Files (*.txt);;All Files (*.*)"
        )
        if path:
            self.file_input.setText(path)
            self._save_cookie_settings()

    def _save_cookie_settings(self):
        if self.radio_browser.isChecked():
            self.settings["cookie_mode"] = "browser"
            self.settings["cookie_browser"] = self.combo_browser.currentText()
        elif self.radio_file.isChecked():
            self.settings["cookie_mode"] = "file"
            self.settings["cookie_file_path"] = self.file_input.text().strip()
        else:
            self.settings["cookie_mode"] = "none"

    def _has_running_workers(self) -> bool:
        test_running = self.test_thread is not None and self.test_thread.isRunning()
        return test_running or self.binary_widget.is_busy()

    def _run_connection_test(self):
        self._save_cookie_settings()
        problem = validate_cookie_settings(self.settings)
        if problem:
            self.test_result_label.setText(f"✗ {problem}")
            self.test_result_label.setStyleSheet("color: #ff5252;")
            QMessageBox.warning(self, "Cookie設定の確認", problem)
            return
        if self.test_thread is not None and self.test_thread.isRunning():
            return
        cookie_opts = get_cookie_ydl_opts(self.settings)

        self.test_btn.setEnabled(False)
        self.test_result_label.setText("YouTubeへ接続テスト中...")
        self.test_result_label.setStyleSheet("color: #ffa500;")

        self.test_thread = CookieTestThread(cookie_opts, parent=self)
        self.test_thread.test_result_signal.connect(self._on_test_result)
        self.test_thread.finished.connect(self._on_test_thread_finished)
        self.test_thread.start()
        self.test_cancel_btn.setEnabled(True)

    def _cancel_connection_test(self):
        if self.test_thread is not None and self.test_thread.isRunning():
            self.test_thread.cancel()
            self.test_cancel_btn.setEnabled(False)
            self.test_result_label.setText("接続テストのキャンセルを要求しました...")
            self.test_result_label.setStyleSheet("color: #ffa500;")

    def _on_test_thread_finished(self):
        self.test_btn.setEnabled(True)
        self.test_cancel_btn.setEnabled(False)

    def _on_test_result(self, success: bool, message: str):
        if success:
            self.test_result_label.setText(f"✓ {message}")
            self.test_result_label.setStyleSheet("color: #4CAF50; font-weight: bold;")
        else:
            self.test_result_label.setText(f"✗ {message}")
            self.test_result_label.setStyleSheet("color: #ff5252;")

    def showEvent(self, event):
        super().showEvent(event)
        # タスク実行中ならバイナリ操作ボタンを無効化（表示のたびに再取得はしない）
        is_busy = self.is_busy_with_tasks()
        self.binary_widget.set_controls_enabled(not is_busy)

    def _confirm_close_while_busy(self) -> bool:
        if not self._has_running_workers():
            return True
        QMessageBox.warning(
            self,
            "処理実行中",
            "バイナリ操作または接続テストが実行中です。\n完了してから閉じてください。",
        )
        return False

    def accept(self):
        if not self._confirm_close_while_busy():
            return
        self._save_cookie_settings()
        problem = validate_cookie_settings(self.settings)
        if problem:
            self.tab_widget.setCurrentWidget(self.cookie_tab_widget)
            QMessageBox.warning(self, "Cookie設定の確認", problem)
            return
        self._on_bin_config_changed()
        super().accept()

    def reject(self):
        if not self._confirm_close_while_busy():
            return
        super().reject()

    def closeEvent(self, event):
        if not self._confirm_close_while_busy():
            event.ignore()
            return
        super().closeEvent(event)


class StartupCheckWorker(QThread):
    """起動時に yt-dlp および ffmpeg の最新版を非同期確認するスレッド"""
    check_finished = Signal(dict)  # {'yt-dlp': (has_update, tag, url), 'ffmpeg': (has_update, tag, url)}

    def __init__(self, manager: BinaryManager, include_prerelease: bool = False, parent=None):
        super().__init__(parent)
        self.manager = manager
        self.include_prerelease = include_prerelease
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True

    def run(self):
        results: Dict[str, Any] = {}
        # yt-dlp / ffmpeg バイナリの最新版確認（共通比較）
        for name in ["yt-dlp", "ffmpeg"]:
            if self._is_cancelled:
                return
            try:
                cur = self.manager.current_version(name)
                remotes = self.manager.list_remote(name, include_prerelease=self.include_prerelease)
                if self._is_cancelled:
                    return
                if remotes:
                    latest = remotes[0]
                    tag = latest.get("tag", "").strip()
                    has_update = self.manager.is_update_available(
                        name, tag, current_version=cur
                    )
                    results[name] = {
                        "has_update": has_update,
                        "current": cur,
                        "latest_tag": tag,
                        "release": latest
                    }
            except Exception as e:
                logger.warning(f"起動時バージョン確認エラー ({name}): {e}")

        if not self._is_cancelled:
            self.check_finished.emit(results)


class MainWindow(QMainWindow):
    """メインウィンドウ"""

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"yt-dlp GUI v{APP_VERSION} - 動画＆音声ダウンロード")
        self.resize(920, 720)

        self.settings_path = str(SETTINGS_PATH)
        self.binary_manager = BinaryManager()
        self.settings = self._load_settings()

        self._is_binary_updating = False
        self._ffmpeg_worker: Optional[BinaryWorker] = None
        self._ytdlp_worker: Optional[BinaryWorker] = None
        self.startup_worker: Optional[StartupCheckWorker] = None
        self._init_ui()
        self._apply_dark_theme()

        # 起動時 ffmpeg / yt-dlp 検出（未検出なら警告バナー＋自動取得を提案）
        self._check_ffmpeg_on_startup()
        self._check_ytdlp_on_startup()
        self._refresh_binary_status()

        # 起動時バージョンチェック
        bin_settings = self.settings.get("binaries", {})
        if bin_settings.get("auto_check_on_startup", True):
            self._check_versions_on_startup()

    def _load_settings(self) -> Dict[str, Any]:
        settings = {
            "last_output_folder": os.path.expanduser("~/Downloads"),
            "default_video_ext": "mp4",
            "default_audio_ext": "mp3",
            "kept_ytdlp_versions": 5,
            "default_concurrent_fragments": 4,
            "cookie_mode": "none",
            "cookie_browser": "Chrome",
            "cookie_file_path": "",
            "binaries": {
                "auto_check_on_startup": True,
                "ffmpeg_variant": "master-latest-win64-gpl",
                "keep_generations": 3,
                "include_prerelease": False
            }
        }
        if os.path.exists(self.settings_path):
            try:
                with open(self.settings_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    for k, v in loaded.items():
                        if k == "binaries" and isinstance(v, dict):
                            settings["binaries"].update(v)
                        else:
                            settings[k] = v
            except Exception as e:
                logger.warning(f"設定ファイル読み込みエラー: {e}")

        # アプリバージョンを最新へ移行
        settings["app_version"] = APP_VERSION

        # 設定ファイルの初期補完保存
        self._save_settings_data(settings)
        return settings

    def _save_settings_data(self, data: Dict[str, Any]):
        os.makedirs(os.path.dirname(self.settings_path), exist_ok=True)
        try:
            with open(self.settings_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"設定保存エラー: {e}")

    def _save_settings(self):
        self._save_settings_data(self.settings)

    def _init_ui(self):
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(10, 10, 10, 10)
        main_layout.setSpacing(8)

        # --- 1. 通知バナー (最新バイナリ利用可能通知) ---
        self.banner = QFrame()
        self.banner.setStyleSheet("background-color: #2b4c7e; border-radius: 4px; padding: 4px;")
        banner_layout = QHBoxLayout(self.banner)
        banner_layout.setContentsMargins(10, 4, 10, 4)

        self.banner_label = QLabel("新しいバイナリバージョンが利用可能です。")
        self.banner_label.setStyleSheet("color: white; font-weight: bold;")
        banner_layout.addWidget(self.banner_label, stretch=1)

        self.banner_open_btn = QPushButton("バイナリ管理を開く")
        self.banner_open_btn.setStyleSheet("background-color: #008cba; color: white; padding: 4px 12px;")
        self.banner_open_btn.clicked.connect(self._open_settings_dialog_binary_tab)
        banner_layout.addWidget(self.banner_open_btn)

        self.banner_close_btn = QPushButton("✕")
        self.banner_close_btn.setFixedWidth(24)
        self.banner_close_btn.clicked.connect(lambda: self.banner.setVisible(False))
        banner_layout.addWidget(self.banner_close_btn)

        self.banner.setVisible(False)
        main_layout.addWidget(self.banner)

        # --- 1.5 ffmpeg 未検出警告バナー ---
        self.ffmpeg_banner = QFrame()
        self.ffmpeg_banner.setStyleSheet("background-color: #7e4a2b; border-radius: 4px; padding: 4px;")
        ffmpeg_banner_layout = QHBoxLayout(self.ffmpeg_banner)
        ffmpeg_banner_layout.setContentsMargins(10, 4, 10, 4)

        self.ffmpeg_banner_label = QLabel(
            "ffmpeg / ffprobe が見つかりません。動画のマージ・音声変換・トリミング・メタデータ処理に必要です。"
        )
        self.ffmpeg_banner_label.setStyleSheet("color: white; font-weight: bold;")
        self.ffmpeg_banner_label.setWordWrap(True)
        ffmpeg_banner_layout.addWidget(self.ffmpeg_banner_label, stretch=1)

        self.ffmpeg_install_btn = QPushButton("自動取得する")
        self.ffmpeg_install_btn.setStyleSheet("background-color: #008cba; color: white; padding: 4px 12px;")
        self.ffmpeg_install_btn.clicked.connect(self._install_ffmpeg_from_banner)
        ffmpeg_banner_layout.addWidget(self.ffmpeg_install_btn)

        ffmpeg_close_btn = QPushButton("✕")
        ffmpeg_close_btn.setFixedWidth(24)
        ffmpeg_close_btn.clicked.connect(lambda: self.ffmpeg_banner.setVisible(False))
        ffmpeg_banner_layout.addWidget(ffmpeg_close_btn)

        self.ffmpeg_banner.setVisible(False)
        main_layout.addWidget(self.ffmpeg_banner)

        # --- 1.6 yt-dlp 未検出警告バナー ---
        self.ytdlp_banner = QFrame()
        self.ytdlp_banner.setStyleSheet("background-color: #7e4a2b; border-radius: 4px; padding: 4px;")
        ytdlp_banner_layout = QHBoxLayout(self.ytdlp_banner)
        ytdlp_banner_layout.setContentsMargins(10, 4, 10, 4)

        self.ytdlp_banner_label = QLabel(
            "yt-dlp 実行ファイル（yt-dlp.exe）が見つかりません。ダウンロード機能に必要です。"
        )
        self.ytdlp_banner_label.setStyleSheet("color: white; font-weight: bold;")
        self.ytdlp_banner_label.setWordWrap(True)
        ytdlp_banner_layout.addWidget(self.ytdlp_banner_label, stretch=1)

        self.ytdlp_install_btn = QPushButton("自動取得する")
        self.ytdlp_install_btn.setStyleSheet("background-color: #008cba; color: white; padding: 4px 12px;")
        self.ytdlp_install_btn.clicked.connect(self._install_ytdlp_from_banner)
        ytdlp_banner_layout.addWidget(self.ytdlp_install_btn)

        ytdlp_close_btn = QPushButton("✕")
        ytdlp_close_btn.setFixedWidth(24)
        ytdlp_close_btn.clicked.connect(lambda: self.ytdlp_banner.setVisible(False))
        ytdlp_banner_layout.addWidget(ytdlp_close_btn)

        self.ytdlp_banner.setVisible(False)
        main_layout.addWidget(self.ytdlp_banner)

        # --- 2. 上部ヘッダー（保存先フォルダ＆設定） ---
        header_box = QGroupBox("共通設定")
        header_layout = QHBoxLayout(header_box)

        header_layout.addWidget(QLabel("出力先フォルダ:"))
        self.output_folder_input = QLineEdit()
        folder = self.settings.get("last_output_folder", "")
        if not folder or not os.path.exists(folder):
            folder = os.path.expanduser("~/Downloads")
        self.output_folder_input.setText(folder)
        self.output_folder_input.editingFinished.connect(self._on_folder_edited)
        header_layout.addWidget(self.output_folder_input, stretch=1)

        browse_btn = QPushButton("参照...")
        browse_btn.clicked.connect(self._browse_output_folder)
        header_layout.addWidget(browse_btn)

        self.settings_btn = QPushButton("設定 (バイナリ・Cookie)")
        self.settings_btn.clicked.connect(self._open_settings_dialog)
        header_layout.addWidget(self.settings_btn)

        main_layout.addWidget(header_box)

        # --- 2.5 バイナリ状態（常時表示） ---
        self.binary_status_frame = QFrame()
        status_layout = QHBoxLayout(self.binary_status_frame)
        status_layout.setContentsMargins(10, 2, 10, 2)
        status_layout.addWidget(QLabel("<b>バイナリ状態:</b>"))
        self.lbl_status_ytdlp = QLabel("yt-dlp: 確認中...")
        status_layout.addWidget(self.lbl_status_ytdlp)
        self.lbl_status_ffmpeg = QLabel("ffmpeg: 確認中...")
        status_layout.addWidget(self.lbl_status_ffmpeg)
        status_layout.addStretch()
        main_layout.addWidget(self.binary_status_frame)

        # --- 3. メインタブエリア ---
        self.tab_widget = QTabWidget()

        self.single_tab = SingleDownloadTab(
            get_output_folder_func=self.get_output_folder,
            get_bin_dir_func=self.get_bin_dir,
            get_setting_func=self.get_setting,
            set_setting_func=self.set_setting,
            get_cookie_opts_func=self.get_cookie_opts
        )
        self.single_tab.log_signal.connect(self.log)
        self.tab_widget.addTab(self.single_tab, "単体ダウンロード")

        self.batch_tab = BatchDownloadTab(
            get_output_folder_func=self.get_output_folder,
            get_bin_dir_func=self.get_bin_dir,
            get_setting_func=self.get_setting,
            set_setting_func=self.set_setting,
            get_cookie_opts_func=self.get_cookie_opts
        )
        self.batch_tab.log_signal.connect(self.log)
        self.tab_widget.addTab(self.batch_tab, "複数ダウンロード")

        self.rename_tab = RenameTab(
            get_output_folder_func=self.get_output_folder,
            get_bin_dir_func=self.get_bin_dir,
            get_cookie_opts_func=self.get_cookie_opts
        )
        self.rename_tab.log_signal.connect(self.log)
        self.tab_widget.addTab(self.rename_tab, "タイトル変更")

        self.single_tab.action_state_changed.connect(self._refresh_action_states)
        self.batch_tab.action_state_changed.connect(self._refresh_action_states)
        self.rename_tab.action_state_changed.connect(self._refresh_action_states)
        main_layout.addWidget(self.tab_widget, stretch=1)
        self._refresh_action_states()

        # --- 4. ログエリア ---
        log_box = QGroupBox("実行ログ")
        log_layout = QVBoxLayout(log_box)
        log_layout.setContentsMargins(6, 6, 6, 6)

        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setMaximumHeight(120)
        self.log_text.document().setMaximumBlockCount(2000)
        self.log_text.setStyleSheet("background-color: #1e1e1e; color: #00ff00; font-family: Consolas, monospace;")

        self.log_toggle_btn = QPushButton("ログを折りたたむ")
        self.log_toggle_btn.setCheckable(True)
        self.log_toggle_btn.clicked.connect(self._toggle_log)
        log_layout.addWidget(self.log_toggle_btn)
        log_layout.addWidget(self.log_text)

        main_layout.addWidget(log_box)

        ytdlp_v = self.binary_manager.current_version("yt-dlp") or "未検出"
        ffmpeg_v = self.binary_manager.current_version("ffmpeg") or "未検出"
        self.log(f"アプリ起動完了 (yt-dlp: {ytdlp_v}, ffmpeg: {ffmpeg_v})")

    def is_busy_with_tasks(self) -> bool:
        """ダウンロード・リネーム・解析・サムネイル・バイナリ操作等の実行中判定"""
        if self._is_binary_updating:
            return True
        for worker in (self._ffmpeg_worker, self._ytdlp_worker, self.startup_worker):
            if worker is not None and worker.isRunning():
                return True
        for tab in (self.single_tab, self.batch_tab, self.rename_tab):
            checker = getattr(tab, "has_running_workers", None)
            if callable(checker) and checker():
                return True
        return False

    def _refresh_action_states(self):
        """排他状態に応じて実行系ボタンの有効/無効を再計算する"""
        blocked_by_binary = self._is_binary_updating or (
            (self._ffmpeg_worker is not None and self._ffmpeg_worker.isRunning())
            or (self._ytdlp_worker is not None and self._ytdlp_worker.isRunning())
        )
        # サムネイル取得のみはダウンロード開始を妨げない（解析完了直後のボタン不具合対策）
        single_blocking = self.single_tab.has_blocking_workers()
        batch_busy = self.batch_tab.has_running_workers()
        rename_busy = self.rename_tab.has_running_workers()
        can_download = (
            not blocked_by_binary
            and not single_blocking
            and not batch_busy
            and not rename_busy
            and bool(self.single_tab.current_metadata)
        )
        self.single_tab.download_btn.setEnabled(can_download)
        self.batch_tab.start_batch_btn.setEnabled(
            not blocked_by_binary
            and not single_blocking
            and not batch_busy
            and not rename_busy
        )
        # リネームタブの開始ボタンも他タブ／バイナリ操作中は無効化する
        rename_external_blocked = blocked_by_binary or single_blocking or batch_busy
        if rename_external_blocked:
            self.rename_tab.fetch_titles_btn.setEnabled(False)
            self.rename_tab.exec_rename_btn.setEnabled(False)
        elif not rename_busy:
            self.rename_tab.fetch_titles_btn.setEnabled(True)
            self.rename_tab.exec_rename_btn.setEnabled(True)

    def on_binary_operation_state_changed(self, is_busy: bool):
        """バイナリ更新中はダウンロード開始等を無効化"""
        self._is_binary_updating = is_busy
        self._refresh_action_states()
        if is_busy:
            self.log("バイナリ更新処理が実行されています。ダウンロード開始は一時的に制限されます。")

    def _refresh_binary_status(self):
        """ヘッダー下の常時表示行（yt-dlp/ffmpegの状態）を更新する"""
        ytdlp_v = self.binary_manager.current_version("yt-dlp")
        if ytdlp_v:
            self.lbl_status_ytdlp.setText(f"yt-dlp: {ytdlp_v}")
            self.lbl_status_ytdlp.setStyleSheet("color: #8fd18f;")
        elif resolve_ytdlp_command() is not None:
            self.lbl_status_ytdlp.setText("yt-dlp: 検出済み（PATH上の実行ファイル）")
            self.lbl_status_ytdlp.setStyleSheet("color: #8fd18f;")
        else:
            self.lbl_status_ytdlp.setText("yt-dlp: 未検出（要インストール）")
            self.lbl_status_ytdlp.setStyleSheet("color: #ff9e9e;")

        ffmpeg_v = self.binary_manager.current_version("ffmpeg")
        if ffmpeg_v:
            self.lbl_status_ffmpeg.setText(f"ffmpeg: {ffmpeg_v}")
            self.lbl_status_ffmpeg.setStyleSheet("color: #8fd18f;")
        elif self.binary_manager.has_ffmpeg():
            self.lbl_status_ffmpeg.setText("ffmpeg: 検出済み（PATH上の実行ファイル）")
            self.lbl_status_ffmpeg.setStyleSheet("color: #8fd18f;")
        else:
            self.lbl_status_ffmpeg.setText("ffmpeg: 未検出（要インストール）")
            self.lbl_status_ffmpeg.setStyleSheet("color: #ff9e9e;")

    def _check_ffmpeg_on_startup(self):
        """起動時に ffmpeg / ffprobe の有無を確認し、無ければ警告バナーを表示する"""
        if not self.binary_manager.has_ffmpeg():
            self.ffmpeg_banner.setVisible(True)
            self.log("警告: ffmpeg / ffprobe が見つかりません。設定または自動取得でインストールしてください。")

    def _check_ytdlp_on_startup(self):
        """起動時に yt-dlp 実行ファイルの有無を確認し、無ければ警告バナーを表示する"""
        if resolve_ytdlp_command() is None:
            self.ytdlp_banner.setVisible(True)
            self.log("警告: yt-dlp 実行ファイルが見つかりません。設定または自動取得でインストールしてください。")

    def _install_ytdlp_from_banner(self):
        """バナーから yt-dlp を自動取得する"""
        if self._ytdlp_worker and self._ytdlp_worker.isRunning():
            return
        bin_settings = self.settings.get("binaries", {})
        self.ytdlp_install_btn.setEnabled(False)
        self.ytdlp_install_btn.setText("取得中...")
        self.on_binary_operation_state_changed(True)
        self.log("yt-dlp の自動取得を開始します...")

        self._ytdlp_worker = BinaryWorker(
            manager=self.binary_manager,
            name="yt-dlp",
            op="update",
            include_prerelease=bin_settings.get("include_prerelease", False),
            keep_generations=bin_settings.get("keep_generations", 3),
            parent=self
        )
        self._ytdlp_worker.progress.connect(lambda pct, msg: self.log(f"[yt-dlp] {msg}"))
        self._ytdlp_worker.finished.connect(self._on_ytdlp_install_finished)
        self._ytdlp_worker.error.connect(self._on_ytdlp_install_error)
        self._ytdlp_worker.start()

    def _on_ytdlp_install_finished(self, name: str, msg: str):
        self._is_binary_updating = False
        self._refresh_action_states()
        self.ytdlp_install_btn.setEnabled(True)
        self.ytdlp_install_btn.setText("自動取得する")
        self.log(f"[yt-dlp] 完了: {msg}")
        if self.binary_manager.has_ytdlp():
            self.ytdlp_banner.setVisible(False)
        self._refresh_binary_status()
        QMessageBox.information(self, "完了", f"yt-dlp の取得が完了しました。\n{msg}")

    def _on_ytdlp_install_error(self, name: str, err: str):
        self._is_binary_updating = False
        self._refresh_action_states()
        self.ytdlp_install_btn.setEnabled(True)
        self.ytdlp_install_btn.setText("自動取得する")
        self.log(f"[yt-dlp] エラー: {err}")
        if "キャンセル" in str(err):
            return
        QMessageBox.critical(self, "エラー", f"yt-dlp の自動取得に失敗しました:\n\n{err}")

    def _install_ffmpeg_from_banner(self):
        """バナーから ffmpeg / ffprobe を自動取得する"""
        if self._ffmpeg_worker and self._ffmpeg_worker.isRunning():
            return
        bin_settings = self.settings.get("binaries", {})
        self.ffmpeg_install_btn.setEnabled(False)
        self.ffmpeg_install_btn.setText("取得中...")
        self.on_binary_operation_state_changed(True)
        self.log("ffmpeg / ffprobe の自動取得を開始します...")

        self._ffmpeg_worker = BinaryWorker(
            manager=self.binary_manager,
            name="ffmpeg",
            op="update",
            variant=bin_settings.get("ffmpeg_variant", "master-latest-win64-gpl"),
            include_prerelease=bin_settings.get("include_prerelease", False),
            keep_generations=bin_settings.get("keep_generations", 3),
            parent=self
        )
        self._ffmpeg_worker.progress.connect(lambda pct, msg: self.log(f"[ffmpeg] {msg}"))
        self._ffmpeg_worker.finished.connect(self._on_ffmpeg_install_finished)
        self._ffmpeg_worker.error.connect(self._on_ffmpeg_install_error)
        self._ffmpeg_worker.start()

    def _on_ffmpeg_install_finished(self, name: str, msg: str):
        self._is_binary_updating = False
        self._refresh_action_states()
        self.ffmpeg_install_btn.setEnabled(True)
        self.ffmpeg_install_btn.setText("自動取得する")
        self.log(f"[ffmpeg] 完了: {msg}")
        if self.binary_manager.has_ffmpeg():
            self.ffmpeg_banner.setVisible(False)
        self._refresh_binary_status()
        QMessageBox.information(self, "完了", f"ffmpeg の取得が完了しました。\n{msg}")

    def _on_ffmpeg_install_error(self, name: str, err: str):
        self._is_binary_updating = False
        self._refresh_action_states()
        self.ffmpeg_install_btn.setEnabled(True)
        self.ffmpeg_install_btn.setText("自動取得する")
        self.log(f"[ffmpeg] エラー: {err}")
        if "キャンセル" in str(err):
            return
        QMessageBox.critical(self, "エラー", f"ffmpeg の自動取得に失敗しました:\n\n{err}")

    def _check_versions_on_startup(self):
        if self.startup_worker is not None and self.startup_worker.isRunning():
            return
        bin_settings = self.settings.get("binaries", {})
        inc_pre = bin_settings.get("include_prerelease", False)
        self.startup_worker = StartupCheckWorker(self.binary_manager, include_prerelease=inc_pre, parent=self)
        self.startup_worker.check_finished.connect(self._on_startup_check_finished)
        self.startup_worker.start()

    def _on_startup_check_finished(self, results: dict):
        updates = []
        for name, info in results.items():
            if info.get("has_update"):
                latest_tag = info.get("latest_tag")
                updates.append(f"{name} ({latest_tag})")

        if updates:
            self.banner_label.setText(f"新しいバージョンが利用可能です: {', '.join(updates)}")
            self.banner.setVisible(True)
            self.log(f"最新バイナリ通知: {', '.join(updates)}")

    def _open_settings_dialog(self, initial_tab_index: int = 0):
        dlg = SettingsDialog(
            settings=self.settings,
            binary_manager=self.binary_manager,
            is_busy_with_tasks_func=self.is_busy_with_tasks,
            parent=self
        )
        dlg.tab_widget.setCurrentIndex(initial_tab_index)
        dlg.log_signal.connect(self.log)
        dlg.binary_operation_state_changed.connect(self.on_binary_operation_state_changed)
        if dlg.exec() == QDialog.Accepted:
            self.settings.clear()
            self.settings.update(dlg.settings)
            self._save_settings()
            self._refresh_binary_status()

    def _open_settings_dialog_binary_tab(self):
        # タブ表示順: 0=Cookie設定, 1=バイナリ管理, 2=バイナリ詳細設定
        self._open_settings_dialog(1)

    def get_cookie_opts(self) -> Dict[str, Any]:
        return get_cookie_ydl_opts(self.settings)

    def get_setting(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, default)

    def set_setting(self, key: str, value: Any):
        self.settings[key] = value
        self._save_settings()

    def get_output_folder(self) -> str:
        return self.output_folder_input.text().strip()

    def get_bin_dir(self) -> str:
        return str(BIN_DIR)

    def _browse_output_folder(self):
        curr = self.get_output_folder()
        chosen = QFileDialog.getExistingDirectory(self, "保存先フォルダの選択", curr)
        if chosen:
            self.output_folder_input.setText(chosen)
            self._on_folder_edited()

    def _on_folder_edited(self):
        folder = self.output_folder_input.text().strip()
        if folder != self.settings.get("last_output_folder"):
            self.settings["last_output_folder"] = folder
            self._save_settings()

    def _wait_worker(self, worker, timeout_ms: int = 10000):
        if worker is None or not worker.isRunning():
            return
        if not worker.wait(timeout_ms):
            logger.warning("終了待機がタイムアウトしたためワーカーを強制停止します")
            worker.terminate()
            worker.wait(1000)

    def _shutdown_workers(self):
        """実行中の全ワーカーへキャンセルを要求し、停止を待機する"""
        self.single_tab.shutdown()
        self.batch_tab.shutdown()
        self.rename_tab.shutdown()
        if self._ffmpeg_worker is not None and self._ffmpeg_worker.isRunning():
            self._ffmpeg_worker.cancel()
        if self._ytdlp_worker is not None and self._ytdlp_worker.isRunning():
            self._ytdlp_worker.cancel()
        if self.startup_worker is not None and self.startup_worker.isRunning():
            self.startup_worker.cancel()

        workers = [
            self._ffmpeg_worker,
            self._ytdlp_worker,
            self.startup_worker,
            self.single_tab.download_worker,
            *getattr(self.single_tab, "_parse_workers", []),
            *getattr(self.single_tab, "_thumb_workers", []),
            self.batch_tab.prepare_worker,
            self.batch_tab.runner_worker,
            self.rename_tab.fetch_worker,
            self.rename_tab.rename_worker,
        ]
        for worker in workers:
            self._wait_worker(worker)

    def closeEvent(self, event):
        if self.is_busy_with_tasks():
            ret = QMessageBox.question(
                self,
                "終了確認",
                "処理が実行中です。\nキャンセルして終了しますか？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if ret != QMessageBox.Yes:
                event.ignore()
                return
        self._shutdown_workers()
        super().closeEvent(event)

    def _toggle_log(self):
        collapsed = self.log_toggle_btn.isChecked()
        self.log_text.setVisible(not collapsed)
        self.log_toggle_btn.setText("ログを表示する" if collapsed else "ログを折りたたむ")

    def log(self, text: str):
        cleaned = clean_ansi_codes(text).strip()
        if cleaned:
            self.log_text.append(cleaned)
            logger.info(cleaned)

    def _apply_dark_theme(self):
        dark_stylesheet = """
        QMainWindow {
            background-color: #1e1e1e;
        }
        QWidget {
            color: #e0e0e0;
        }
        QGroupBox {
            font-weight: bold;
            border: 1px solid #3d3d3d;
            border-radius: 6px;
            margin-top: 10px;
            padding-top: 10px;
        }
        QGroupBox::title {
            subcontrol-origin: margin;
            subcontrol-position: top left;
            padding: 0 5px;
            color: #00adb5;
        }
        QLineEdit, QComboBox, QSpinBox {
            background-color: #2a2a2a;
            border: 1px solid #444;
            border-radius: 4px;
            padding: 5px;
            color: #fff;
        }
        QComboBox::drop-down {
            border: 0px;
        }
        QPushButton {
            background-color: #3a3a3a;
            border: 1px solid #555;
            border-radius: 4px;
            padding: 6px 12px;
            color: #fff;
        }
        QPushButton:hover {
            background-color: #4a4a4a;
        }
        QPushButton:disabled {
            background-color: #262626;
            color: #666;
            border-color: #333;
        }
        QTabWidget::pane {
            border: 1px solid #333;
            background-color: #242424;
            border-radius: 4px;
        }
        QTabBar::tab {
            background-color: #1a1a1a;
            color: #aaa;
            padding: 8px 16px;
            border-top-left-radius: 4px;
            border-top-right-radius: 4px;
        }
        QTabBar::tab:selected {
            background-color: #242424;
            color: #00adb5;
            font-weight: bold;
        }
        QProgressBar {
            border: 1px solid #444;
            border-radius: 4px;
            text-align: center;
            background-color: #2a2a2a;
        }
        QProgressBar::chunk {
            background-color: #00adb5;
            width: 10px;
        }
        """
        self.setStyleSheet(dark_stylesheet)
