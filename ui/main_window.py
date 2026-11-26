import os
import json
from typing import Dict, Any, Optional

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QTabWidget, QTextEdit, QFileDialog, QMessageBox,
    QFrame, QDialog, QComboBox, QGroupBox, QSplitter, QRadioButton, QButtonGroup
)

from core.updater import YtdlpUpdater
from core.cookie_helper import get_cookie_ydl_opts, test_youtube_connection, clean_ansi_codes
from ui.single_download_tab import SingleDownloadTab
from ui.batch_download_tab import BatchDownloadTab
from ui.rename_tab import RenameTab


class VersionCheckThread(QThread):
    """起動時に非同期で yt-dlp バージョンチェックを行うスレッド"""
    version_result_signal = Signal(bool, str, str)  # has_update, latest_ver, download_url

    def __init__(self, updater: YtdlpUpdater, parent=None):
        super().__init__(parent)
        self.updater = updater

    def run(self):
        has_update, latest_ver, download_url = self.updater.check_latest_release()
        self.version_result_signal.emit(has_update, latest_ver, download_url)


class VersionManagementDialog(QDialog):
    """yt-dlp のバージョン管理・ダウングレード用ダイアログ"""

    def __init__(self, updater: YtdlpUpdater, parent=None):
        super().__init__(parent)
        self.updater = updater
        self.setWindowTitle("yt-dlp バージョン管理")
        self.setMinimumWidth(400)
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)

        current_ver = self.updater.get_current_version()
        layout.addWidget(QLabel(f"<b>現在の yt-dlp バージョン:</b> {current_ver}"))

        group = QGroupBox("保存済み過去バージョン（ダウングレード）")
        group_layout = QVBoxLayout(group)

        self.combo_versions = QComboBox()
        saved_vers = self.updater.list_saved_versions()
        if saved_vers:
            self.combo_versions.addItems(saved_vers)
        else:
            self.combo_versions.addItem("保存済みバージョンなし")
            self.combo_versions.setEnabled(False)

        group_layout.addWidget(self.combo_versions)

        self.restore_btn = QPushButton("選択したバージョンに戻す")
        self.restore_btn.setEnabled(bool(saved_vers))
        self.restore_btn.clicked.connect(self._restore_selected)
        group_layout.addWidget(self.restore_btn)

        layout.addWidget(group)

        close_btn = QPushButton("閉じる")
        close_btn.clicked.connect(self.accept)
        layout.addWidget(close_btn)

    def _restore_selected(self):
        target = self.combo_versions.currentText()
        if not target or target == "保存済みバージョンなし":
            return

        succ, msg = self.updater.restore_version(target)
        if succ:
            QMessageBox.information(self, "完了", msg)
            self.accept()
        else:
            QMessageBox.critical(self, "エラー", msg)


class CookieTestThread(QThread):
    """Cookie設定の接続テストを非同期で実行するスレッド"""
    test_result_signal = Signal(bool, str)

    def __init__(self, cookie_opts: Dict[str, Any], parent=None):
        super().__init__(parent)
        self.cookie_opts = cookie_opts

    def run(self):
        succ, msg = test_youtube_connection(self.cookie_opts)
        self.test_result_signal.emit(succ, msg)


class CookieSettingsDialog(QDialog):
    """YouTube等のBot判定回避用 Cookie設定ダイアログ"""

    def __init__(self, settings: Dict[str, Any], parent=None):
        super().__init__(parent)
        self.settings = settings
        self.test_thread: Optional[CookieTestThread] = None
        self.setWindowTitle("Cookie設定（YouTube認証・Bot判定回避）")
        self.setMinimumWidth(500)
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        # 説明文
        desc_label = QLabel(
            "YouTubeで「Sign in to confirm you’re not a bot」等のBot判定エラーが\n"
            "発生する場合に、ブラウザの認証CookieやCookieファイルを連携して回避します。"
        )
        desc_label.setStyleSheet("color: #ccc; font-size: 12px;")
        layout.addWidget(desc_label)

        # モード選択グループ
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

        # ヒントラベル
        hint_label = QLabel(
            "※ 最新のChrome/EdgeではOSの暗号化保護により直接取得できない場合があります。\n"
            "   その場合はブラウザ拡張機能（Get cookies.txt LOCALLY 等）で書き出した\n"
            "   cookies.txt ファイルを指定すると最も確実に動作します。"
        )
        hint_label.setStyleSheet("color: #888; font-size: 11px;")
        group_layout.addWidget(hint_label)

        layout.addWidget(group)

        # 現在のモードを反映
        current_mode = self.settings.get("cookie_mode", "none")
        if current_mode == "browser":
            self.radio_browser.setChecked(True)
        elif current_mode == "file":
            self.radio_file.setChecked(True)
        else:
            self.radio_none.setChecked(True)

        # テスト接続エリア
        test_group = QGroupBox("接続テスト")
        test_layout = QVBoxLayout(test_group)

        test_btn_layout = QHBoxLayout()
        self.test_btn = QPushButton("設定をテスト（YouTubeへの接続確認）")
        self.test_btn.clicked.connect(self._run_connection_test)
        test_btn_layout.addWidget(self.test_btn)
        test_layout.addLayout(test_btn_layout)

        self.test_result_label = QLabel("テスト未実行")
        self.test_result_label.setWordWrap(True)
        self.test_result_label.setStyleSheet("color: #aaa; padding: 4px;")
        test_layout.addWidget(self.test_result_label)

        layout.addWidget(test_group)

        # 保存・キャンセルボタン
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()

        cancel_btn = QPushButton("キャンセル")
        cancel_btn.clicked.connect(self.reject)
        btn_layout.addWidget(cancel_btn)

        save_btn = QPushButton("設定を保存")
        save_btn.setStyleSheet("background-color: #007acc; color: white; font-weight: bold; padding: 6px 16px;")
        save_btn.clicked.connect(self._save_and_close)
        btn_layout.addWidget(save_btn)

        layout.addLayout(btn_layout)

    def _browse_cookie_file(self):
        self.radio_file.setChecked(True)
        path, _ = QFileDialog.getOpenFileName(
            self, "Cookieファイル（cookies.txt）の選択",
            os.path.expanduser("~"), "Text Files (*.txt);;All Files (*.*)"
        )
        if path:
            self.file_input.setText(path)

    def _get_current_dialog_settings(self) -> Dict[str, Any]:
        temp_settings = dict(self.settings)
        if self.radio_browser.isChecked():
            temp_settings["cookie_mode"] = "browser"
            temp_settings["cookie_browser"] = self.combo_browser.currentText()
        elif self.radio_file.isChecked():
            temp_settings["cookie_mode"] = "file"
            temp_settings["cookie_file_path"] = self.file_input.text().strip()
        else:
            temp_settings["cookie_mode"] = "none"
        return temp_settings

    def _run_connection_test(self):
        temp_settings = self._get_current_dialog_settings()
        cookie_opts = get_cookie_ydl_opts(temp_settings)

        self.test_btn.setEnabled(False)
        self.test_result_label.setText("YouTubeへ接続テスト中...")
        self.test_result_label.setStyleSheet("color: #ffa500;")

        self.test_thread = CookieTestThread(cookie_opts)
        self.test_thread.test_result_signal.connect(self._on_test_result)
        self.test_thread.start()

    def _on_test_result(self, success: bool, message: str):
        self.test_btn.setEnabled(True)
        if success:
            self.test_result_label.setText(f"✓ {message}")
            self.test_result_label.setStyleSheet("color: #4CAF50; font-weight: bold;")
        else:
            self.test_result_label.setText(f"✗ {message}")
            self.test_result_label.setStyleSheet("color: #ff5252;")

    def _save_and_close(self):
        new_settings = self._get_current_dialog_settings()
        self.settings.update(new_settings)
        self.accept()


APP_VERSION = "1.3.0"

class MainWindow(QMainWindow):
    """メインウィンドウ"""

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"yt-dlp GUI v{APP_VERSION} - 動画＆音声ダウンロード")
        self.resize(900, 700)

        self.base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.settings_path = os.path.join(self.base_dir, "data", "settings.json")
        self.updater = YtdlpUpdater(self.base_dir)

        self.latest_download_url = ""
        self.settings = self._load_settings()

        self._init_ui()

        # ダークモード風スタイルセット
        self._apply_dark_theme()

        # 起動時バージョンチェック
        self._check_version_async()

    def _load_settings(self) -> Dict[str, Any]:
        if os.path.exists(self.settings_path):
            try:
                with open(self.settings_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {
            "last_output_folder": os.path.expanduser("~/Downloads"),
            "default_video_ext": "mp4",
            "default_audio_ext": "mp3",
            "kept_ytdlp_versions": 5,
            "default_concurrent_fragments": 4,
            "cookie_mode": "none",
            "cookie_browser": "Chrome",
            "cookie_file_path": ""
        }

    def _save_settings(self):
        os.makedirs(os.path.dirname(self.settings_path), exist_ok=True)
        try:
            with open(self.settings_path, "w", encoding="utf-8") as f:
                json.dump(self.settings, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.log(f"設定保存エラー: {e}")

    def _init_ui(self):
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(10, 10, 10, 10)
        main_layout.setSpacing(8)

        # --- 1. 通知バナー (yt-dlp アップデート用非モーダルバナー) ---
        self.banner = QFrame()
        self.banner.setStyleSheet("background-color: #2b4c7e; border-radius: 4px; padding: 4px;")
        banner_layout = QHBoxLayout(self.banner)
        banner_layout.setContentsMargins(10, 4, 10, 4)

        self.banner_label = QLabel("yt-dlp の新しいバージョンが利用可能です。")
        self.banner_label.setStyleSheet("color: white; font-weight: bold;")
        banner_layout.addWidget(self.banner_label)

        self.banner_update_btn = QPushButton("今すぐ更新")
        self.banner_update_btn.setStyleSheet("background-color: #008cba; color: white; padding: 4px 12px;")
        self.banner_update_btn.clicked.connect(self._exec_update)
        banner_layout.addWidget(self.banner_update_btn)

        self.banner_close_btn = QPushButton("✕")
        self.banner_close_btn.setFixedWidth(24)
        self.banner_close_btn.clicked.connect(lambda: self.banner.setVisible(False))
        banner_layout.addWidget(self.banner_close_btn)

        self.banner.setVisible(False)
        main_layout.addWidget(self.banner)

        # --- 2. 上部ヘッダー（保存先フォルダ＆バージョン管理＆Cookie設定） ---
        header_box = QGroupBox("共通設定")
        header_layout = QHBoxLayout(header_box)

        header_layout.addWidget(QLabel("出力先フォルダ:"))
        
        self.output_folder_input = QLineEdit()
        folder = self.settings.get("last_output_folder", "")
        if not folder or not os.path.exists(folder):
            folder = os.path.expanduser("~/Downloads")
        self.output_folder_input.setText(folder)
        self.output_folder_input.textChanged.connect(self._on_folder_changed)
        header_layout.addWidget(self.output_folder_input)

        browse_btn = QPushButton("参照...")
        browse_btn.clicked.connect(self._browse_output_folder)
        header_layout.addWidget(browse_btn)

        self.cookie_btn = QPushButton("Cookie設定")
        self.cookie_btn.clicked.connect(self._open_cookie_settings)
        self._update_cookie_btn_text()
        header_layout.addWidget(self.cookie_btn)

        ver_mgr_btn = QPushButton("バージョン管理")
        ver_mgr_btn.clicked.connect(self._open_version_mgr)
        header_layout.addWidget(ver_mgr_btn)

        main_layout.addWidget(header_box)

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

        main_layout.addWidget(self.tab_widget, stretch=1)

        # --- 4. ログエリア (折りたたみ可能) ---
        log_box = QGroupBox("実行ログ")
        log_layout = QVBoxLayout(log_box)
        log_layout.setContentsMargins(6, 6, 6, 6)

        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setMaximumHeight(120)
        self.log_text.setStyleSheet("background-color: #1e1e1e; color: #00ff00; font-family: Consolas, monospace;")
        log_layout.addWidget(self.log_text)

        main_layout.addWidget(log_box)

        self.log(f"アプリ起動完了 (yt-dlpバージョン: {self.updater.get_current_version()})")

    def get_cookie_opts(self) -> Dict[str, Any]:
        return get_cookie_ydl_opts(self.settings)

    def _update_cookie_btn_text(self):
        mode = self.settings.get("cookie_mode", "none")
        if mode == "browser":
            b = self.settings.get("cookie_browser", "Chrome")
            self.cookie_btn.setText(f"Cookie設定 ({b})")
            self.cookie_btn.setStyleSheet("color: #4CAF50; font-weight: bold;")
        elif mode == "file":
            self.cookie_btn.setText("Cookie設定 (File)")
            self.cookie_btn.setStyleSheet("color: #4CAF50; font-weight: bold;")
        else:
            self.cookie_btn.setText("Cookie設定")
            self.cookie_btn.setStyleSheet("")

    def _open_cookie_settings(self):
        dlg = CookieSettingsDialog(self.settings, self)
        if dlg.exec() == QDialog.Accepted:
            self._save_settings()
            self._update_cookie_btn_text()
            mode = self.settings.get("cookie_mode", "none")
            if mode == "browser":
                self.log(f"Cookie設定更新: ブラウザ ({self.settings.get('cookie_browser')})")
            elif mode == "file":
                self.log(f"Cookie設定更新: ファイル ({self.settings.get('cookie_file_path')})")
            else:
                self.log("Cookie設定更新: 使用しない")

    def get_setting(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, default)

    def set_setting(self, key: str, value: Any):
        self.settings[key] = value
        self._save_settings()

    def get_output_folder(self) -> str:
        return self.output_folder_input.text().strip()

    def get_bin_dir(self) -> str:
        return self.updater.bin_dir

    def _browse_output_folder(self):
        curr = self.get_output_folder()
        chosen = QFileDialog.getExistingDirectory(self, "保存先フォルダの選択", curr)
        if chosen:
            self.output_folder_input.setText(chosen)

    def _on_folder_changed(self, text: str):
        self.settings["last_output_folder"] = text
        self._save_settings()

    def _open_version_mgr(self):
        dlg = VersionManagementDialog(self.updater, self)
        dlg.exec()

    def _check_version_async(self):
        self.ver_thread = VersionCheckThread(self.updater)
        self.ver_thread.version_result_signal.connect(self._on_version_checked)
        self.ver_thread.start()

    def _on_version_checked(self, has_update: bool, latest_ver: str, download_url: str):
        if has_update and download_url:
            self.latest_download_url = download_url
            self.banner_label.setText(f"新しい yt-dlp バージョン ({latest_ver}) が利用可能です。")
            self.banner.setVisible(True)
            self.log(f"yt-dlp のアップデートが検出されました: {latest_ver}")

    def _exec_update(self):
        if not self.latest_download_url:
            return

        self.banner_update_btn.setEnabled(False)
        self.log("yt-dlp のアップデートを開始します...")

        succ, msg = self.updater.update_ytdlp(self.latest_download_url)
        self.banner.setVisible(False)
        self.banner_update_btn.setEnabled(True)

        if succ:
            # クリーニング実行
            self.updater.cleanup_old_versions(self.settings.get("kept_ytdlp_versions", 5))
            QMessageBox.information(self, "アップデート完了", msg)
            self.log(msg)
        else:
            QMessageBox.critical(self, "アップデート失敗", msg)
            self.log(msg)

    def log(self, text: str):
        from core.cookie_helper import clean_ansi_codes
        cleaned = clean_ansi_codes(text).strip()
        if cleaned:
            self.log_text.append(cleaned)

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
        QLineEdit, QComboBox {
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
