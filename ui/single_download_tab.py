import os
import sys
import subprocess
import urllib.request
from typing import Dict, Any, Optional

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QPixmap, QImage
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QComboBox, QRadioButton, QGroupBox, QProgressBar,
    QMessageBox, QFrame, QGridLayout, QScrollArea
)

from core.parser import VideoMetadataParser
from core.downloader import DownloadWorker
from ui.trimming_dialog import TrimmingDialog


class ParseWorker(QThread):
    """URL解析用のバックグラウンドスレッド"""
    parsed_signal = Signal(dict)
    error_signal = Signal(str)

    def __init__(self, url: str, lang: Optional[str] = None, cookie_opts: Optional[Dict[str, Any]] = None, parent=None):
        super().__init__(parent)
        self.url = url
        self.lang = lang
        self.cookie_opts = cookie_opts or {}
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True

    def run(self):
        try:
            metadata = VideoMetadataParser.parse_url(
                self.url, lang=self.lang, cookie_opts=self.cookie_opts,
                is_cancelled=lambda: self._is_cancelled,
            )
            if self._is_cancelled:
                return
            self.parsed_signal.emit(metadata)
        except Exception as e:
            if not self._is_cancelled:
                self.error_signal.emit(str(e))


class ThumbnailWorker(QThread):
    """サムネイル画像を取得するスレッド"""
    loaded_signal = Signal(QPixmap, int)  # pixmap, request_id

    def __init__(self, url: str, request_id: int = 0, parent=None):
        super().__init__(parent)
        self.url = url
        self.request_id = request_id
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True

    def run(self):
        try:
            if self._is_cancelled:
                return
            req = urllib.request.Request(self.url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = resp.read()
                if self._is_cancelled:
                    return
                img = QImage()
                if img.loadFromData(data):
                    pixmap = QPixmap.fromImage(img)
                    if not self._is_cancelled:
                        self.loaded_signal.emit(pixmap, self.request_id)
        except Exception:
            pass


class SingleDownloadTab(QWidget):
    """単体ダウンロードタブのUIとロジック"""
    log_signal = Signal(str)
    action_state_changed = Signal()

    def __init__(
        self,
        get_output_folder_func,
        get_bin_dir_func,
        get_setting_func=None,
        set_setting_func=None,
        get_cookie_opts_func=None,
        parent=None
    ):
        super().__init__(parent)
        self.get_output_folder = get_output_folder_func
        self.get_bin_dir = get_bin_dir_func
        self.get_setting = get_setting_func
        self.set_setting = set_setting_func
        self.get_cookie_opts = get_cookie_opts_func or (lambda: {})
        
        self.current_metadata: Optional[Dict[str, Any]] = None
        self.download_worker: Optional[DownloadWorker] = None
        self.parse_worker: Optional[ParseWorker] = None
        self.thumb_worker: Optional[ThumbnailWorker] = None

        # トリミング指定時刻の保持変数
        self.trim_start: str = ""
        self.trim_end: str = ""
        self._parsed_url: str = ""
        self._is_downloading: bool = False
        self._parse_request_id: int = 0
        self._parse_workers: list = []
        self._thumb_workers: list = []
        self._current_mode: str = "video"
        self._last_thumb_url: str = ""

        self._init_ui()

    def _init_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)

        # 縦スクロール領域（QScrollArea）の設定
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QFrame.NoFrame)

        container_widget = QWidget()
        layout = QVBoxLayout(container_widget)
        layout.setSpacing(12)
        layout.setContentsMargins(12, 12, 12, 12)

        # --- 1. URL 入力エリア ---
        url_box = QGroupBox("動画 / 音声 URL")
        url_layout = QHBoxLayout(url_box)
        
        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText("https://www.youtube.com/watch?v=...")
        self.url_input.returnPressed.connect(self._start_parse)
        url_layout.addWidget(self.url_input)

        self.parse_btn = QPushButton("URL解析")
        self.parse_btn.setStyleSheet("padding: 6px 16px; font-weight: bold;")
        self.parse_btn.clicked.connect(self._start_parse)
        url_layout.addWidget(self.parse_btn)

        self.cancel_parse_btn = QPushButton("解析キャンセル")
        self.cancel_parse_btn.setEnabled(False)
        self.cancel_parse_btn.clicked.connect(self._cancel_parse)
        url_layout.addWidget(self.cancel_parse_btn)

        layout.addWidget(url_box)

        # --- 2. 解析結果表示エリア ---
        self.info_card = QFrame()
        self.info_card.setFrameShape(QFrame.StyledPanel)
        self.info_card.setStyleSheet("background-color: #2b2b2b; border-radius: 8px; padding: 8px;")
        info_layout = QHBoxLayout(self.info_card)

        # サムネイル表示
        self.thumb_label = QLabel("サムネイル表示")
        self.thumb_label.setFixedSize(200, 112)
        self.thumb_label.setAlignment(Qt.AlignCenter)
        self.thumb_label.setStyleSheet("border: 1px solid #555; background: #1e1e1e; color: #888;")
        info_layout.addWidget(self.thumb_label)

        # テキスト詳細
        detail_layout = QVBoxLayout()
        self.title_label = QLabel("タイトル: (URLを入力して解析してください)")
        self.title_label.setWordWrap(True)
        self.title_label.setStyleSheet("font-weight: bold; font-size: 13px; color: #fff;")
        detail_layout.addWidget(self.title_label)

        self.uploader_label = QLabel("チャンネル: -")
        self.uploader_label.setStyleSheet("color: #aaa;")
        detail_layout.addWidget(self.uploader_label)

        self.duration_label = QLabel("再生時間: -")
        self.duration_label.setStyleSheet("color: #aaa;")
        detail_layout.addWidget(self.duration_label)

        info_layout.addLayout(detail_layout)
        layout.addWidget(self.info_card)

        # --- 3. ダウンロード設定エリア ---
        settings_box = QGroupBox("ダウンロード設定")
        settings_layout = QVBoxLayout(settings_box)

        mode_layout = QHBoxLayout()
        mode_layout.addWidget(QLabel("ダウンロード種別:"))
        
        self.radio_video = QRadioButton("動画")
        self.radio_video.setChecked(True)
        self.radio_video.toggled.connect(self._on_mode_changed)
        mode_layout.addWidget(self.radio_video)

        self.radio_audio = QRadioButton("音声のみ")
        self.radio_audio.toggled.connect(self._on_mode_changed)
        mode_layout.addWidget(self.radio_audio)
        
        mode_layout.addStretch()
        settings_layout.addLayout(mode_layout)

        self.mode_desc_label = QLabel(
            "動画と音声を合わせて1ファイルにします（推奨）。画質・FPS・音質の上限を指定できます。"
        )
        self.mode_desc_label.setWordWrap(True)
        self.mode_desc_label.setStyleSheet("color: #aaa;")
        settings_layout.addWidget(self.mode_desc_label)

        grid = QGridLayout()
        
        grid.addWidget(QLabel("保存フォーマット:"), 0, 0)
        self.combo_ext = QComboBox()
        self.combo_ext.addItems(["mp4", "webm"])
        grid.addWidget(self.combo_ext, 0, 1)

        grid.addWidget(QLabel("最高画質:"), 0, 2)
        self.combo_quality = QComboBox()
        self.combo_quality.addItem("最高画質")
        grid.addWidget(self.combo_quality, 0, 3)

        grid.addWidget(QLabel("FPS (フレームレート):"), 1, 0)
        self.combo_fps = QComboBox()
        self.combo_fps.addItem("指定なし")
        grid.addWidget(self.combo_fps, 1, 1)

        grid.addWidget(QLabel("音声ビットレート:"), 1, 2)
        self.combo_audio_bitrate = QComboBox()
        self.combo_audio_bitrate.addItem("最高音質")
        grid.addWidget(self.combo_audio_bitrate, 1, 3)

        grid.addWidget(QLabel("タイトルの言語:"), 2, 0)
        self.combo_lang = QComboBox()
        lang_options = [
            ("デフォルト (自動)", ""),
            ("日本語 (ja)", "ja"),
            ("英語 (en)", "en"),
            ("韓国語 (ko)", "ko"),
            ("繁体字中国語 (zh-TW)", "zh-TW"),
            ("簡体字中国語 (zh-CN)", "zh-CN"),
            ("スペイン語 (es)", "es"),
            ("フランス語 (fr)", "fr"),
            ("ドイツ語 (de)", "de"),
        ]
        for label, code in lang_options:
            self.combo_lang.addItem(label, userData=code)
        self.combo_lang.currentIndexChanged.connect(self._on_lang_changed)
        grid.addWidget(self.combo_lang, 2, 1)

        grid.addWidget(QLabel("並列分割数:"), 2, 2)
        self.combo_concurrent = QComboBox()
        concurrent_options = [
            ("1 (分割なし / 通常)", 1),
            ("2 (2分割並列)", 2),
            ("4 (4分割並列 - 推奨)", 4),
            ("8 (8分割並列 - 高速)", 8),
            ("16 (16分割並列 - 最高速)", 16)
        ]
        default_cf = 4
        if self.get_setting:
            try:
                default_cf = int(self.get_setting("default_concurrent_fragments", 4))
            except Exception:
                default_cf = 4

        for idx, (label, val) in enumerate(concurrent_options):
            self.combo_concurrent.addItem(label, userData=val)
            if val == default_cf:
                self.combo_concurrent.setCurrentIndex(idx)

        self.combo_concurrent.currentIndexChanged.connect(self._on_concurrent_changed)
        grid.addWidget(self.combo_concurrent, 2, 3)

        # 設定項目の補足（ツールチップ）
        self.combo_ext.setToolTip("保存時の拡張子です。動画ではマージ後の形式になります。")
        self.combo_quality.setToolTip("取得する動画の最大解像度です。「最高画質」は制限なしです。")
        self.combo_fps.setToolTip("取得する動画の最大フレームレートです。")
        self.combo_audio_bitrate.setToolTip("音声の最大ビットレートです。")
        self.combo_lang.setToolTip("タイトルの取得言語です。YouTubeでは指定言語のタイトルがファイル名とメタデータに反映されます。")
        self.combo_concurrent.setToolTip("分割ダウンロード数です。大きいほど高速ですが、回線が不安定な場合は小さめが安定します。")

        settings_layout.addLayout(grid)
        layout.addWidget(settings_box)

        # --- 4. 範囲指定トリミング設定エリア (ダイアログ起動UI) ---
        trim_box = QGroupBox("範囲指定トリミング")
        trim_layout = QHBoxLayout(trim_box)

        self.trim_status_label = QLabel("トリミング設定: 未設定 (全編ダウンロード)")
        self.trim_status_label.setStyleSheet("color: #ddd; font-weight: bold;")
        trim_layout.addWidget(self.trim_status_label)

        trim_layout.addStretch()

        self.open_trim_dialog_btn = QPushButton("✂️ 範囲指定トリミングの設定・プレビュー...")
        self.open_trim_dialog_btn.setEnabled(False)
        self.open_trim_dialog_btn.setStyleSheet("padding: 6px 12px; font-weight: bold;")
        self.open_trim_dialog_btn.clicked.connect(self._open_trimming_dialog)
        trim_layout.addWidget(self.open_trim_dialog_btn)

        self.clear_trim_btn = QPushButton("解除")
        self.clear_trim_btn.setEnabled(False)
        self.clear_trim_btn.clicked.connect(self._clear_trimming)
        trim_layout.addWidget(self.clear_trim_btn)

        layout.addWidget(trim_box)

        # --- 5. プログレスバー & 実行ボタン ---
        exec_layout = QHBoxLayout()
        
        self.download_btn = QPushButton("ダウンロード開始")
        self.download_btn.setEnabled(False)
        self.download_btn.setStyleSheet("""
            QPushButton {
                background-color: #007acc;
                color: white;
                font-weight: bold;
                font-size: 14px;
                padding: 8px 24px;
                border-radius: 4px;
            }
            QPushButton:hover {
                background-color: #0098ff;
            }
            QPushButton:disabled {
                background-color: #444;
                color: #888;
            }
        """)
        self.download_btn.clicked.connect(self._start_download)
        exec_layout.addWidget(self.download_btn)

        self.cancel_download_btn = QPushButton("キャンセル")
        self.cancel_download_btn.setEnabled(False)
        self.cancel_download_btn.clicked.connect(self._cancel_download)
        exec_layout.addWidget(self.cancel_download_btn)

        self.open_folder_btn = QPushButton("保存先フォルダを開く")
        self.open_folder_btn.clicked.connect(self._open_output_folder)
        exec_layout.addWidget(self.open_folder_btn)

        # 進捗バー
        progress_layout = QVBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)
        progress_layout.addWidget(self.progress_bar)

        self.status_label = QLabel("待機中...")
        self.status_label.setStyleSheet("color: #aaa;")
        progress_layout.addWidget(self.status_label)

        # スクロールエリアにコンテナを割り当て（実行行・進捗は画面下部に固定）
        scroll_area.setWidget(container_widget)
        main_layout.addWidget(scroll_area)
        main_layout.addLayout(exec_layout)
        main_layout.addLayout(progress_layout)

    def _start_parse(self):
        if self._is_downloading:
            return
        url = self.url_input.text().strip()
        if not url:
            QMessageBox.warning(self, "エラー", "URLを入力してください。")
            return

        # 別URLの解析に切り替わった場合は前回のトリミング設定をクリア
        if self._parsed_url != url:
            self.trim_start = ""
            self.trim_end = ""
            self._parsed_url = url
            self._update_trim_status_label()
        self.current_metadata = None

        self.parse_btn.setEnabled(False)
        self.cancel_parse_btn.setEnabled(True)
        self.title_label.setText("タイトル: 解析中...")
        self.uploader_label.setText("チャンネル: 解析中...")
        self.duration_label.setText("再生時間: 解析中...")
        self.download_btn.setEnabled(False)
        self.open_trim_dialog_btn.setEnabled(False)
        self.clear_trim_btn.setEnabled(False)
        self.action_state_changed.emit()

        # 進行中の旧解析はキャンセルし、結果は request_id で破棄する
        for old_worker in list(self._parse_workers):
            if old_worker.isRunning():
                old_worker.cancel()
        for old_thumb in list(self._thumb_workers):
            if old_thumb.isRunning():
                old_thumb.cancel()

        lang = self.combo_lang.currentData()
        cookie_opts = self.get_cookie_opts()
        self._parse_request_id += 1
        request_id = self._parse_request_id

        worker = ParseWorker(url, lang=lang, cookie_opts=cookie_opts, parent=self)
        worker.parsed_signal.connect(lambda md, rid=request_id: self._on_parsed(md, rid))
        worker.error_signal.connect(lambda err, rid=request_id: self._on_parse_error(err, rid))
        worker.finished.connect(lambda w=worker: self._remove_parse_worker(w))
        self._parse_workers.append(worker)
        self.parse_worker = worker
        worker.start()

    def _cancel_parse(self):
        """実行中のURL解析（およびサムネイル取得）をキャンセルしてUIを待機状態に戻す"""
        running = [w for w in self._parse_workers if w.isRunning()]
        if not running:
            return
        for worker in running:
            worker.cancel()
        for thumb in list(self._thumb_workers):
            if thumb.isRunning():
                thumb.cancel()
        self.parse_btn.setEnabled(True)
        self.cancel_parse_btn.setEnabled(False)
        self.current_metadata = None
        self.download_btn.setEnabled(False)
        self.open_trim_dialog_btn.setEnabled(False)
        self.clear_trim_btn.setEnabled(False)
        self.title_label.setText("タイトル: 解析をキャンセルしました")
        self.uploader_label.setText("チャンネル: -")
        self.duration_label.setText("再生時間: -")
        self.status_label.setText("URL解析をキャンセルしました")
        self.log_signal.emit("URL解析をキャンセルしました。")
        self.action_state_changed.emit()

    def _remove_parse_worker(self, worker):
        if worker in self._parse_workers:
            self._parse_workers.remove(worker)

    def _remove_thumb_worker(self, worker):
        if worker in self._thumb_workers:
            self._thumb_workers.remove(worker)
        if self.thumb_worker is worker:
            self.thumb_worker = None
        self.action_state_changed.emit()

    def _on_parsed(self, metadata: Dict[str, Any], request_id: Optional[int] = None):
        if request_id is not None and request_id != self._parse_request_id:
            return
        self.parse_btn.setEnabled(True)
        self.cancel_parse_btn.setEnabled(False)
        self.current_metadata = metadata

        self.title_label.setText(f"タイトル: {metadata['title']}")
        self.uploader_label.setText(f"チャンネル: {metadata['uploader']}")
        self.duration_label.setText(f"再生時間: {metadata['duration_str']}")

        # ドロップダウンの項目更新
        self.combo_quality.clear()
        self.combo_quality.addItems(metadata['height_options'])

        self.combo_fps.clear()
        self.combo_fps.addItems(metadata['fps_options'])

        self.combo_audio_bitrate.clear()
        self.combo_audio_bitrate.addItems(metadata['audio_options'])

        # サムネイル取得（request_id が一致する結果のみ反映する）
        thumb_url = metadata.get('thumbnail') or ""
        if thumb_url:
            self._last_thumb_url = thumb_url
            thumb_worker = ThumbnailWorker(thumb_url, request_id=self._parse_request_id, parent=self)
            thumb_worker.loaded_signal.connect(self._on_thumb_loaded)
            thumb_worker.finished.connect(lambda w=thumb_worker: self._remove_thumb_worker(w))
            self._thumb_workers.append(thumb_worker)
            self.thumb_worker = thumb_worker
            thumb_worker.start()

        self.open_trim_dialog_btn.setEnabled(True)
        self.download_btn.setEnabled(True)
        self.status_label.setText("解析完了。トリミング設定およびダウンロードが可能です。")
        self.log_signal.emit(f"URL解析成功: {metadata['title']}")
        self.action_state_changed.emit()

    def _on_thumb_loaded(self, pixmap: QPixmap, request_id: int = -1):
        if request_id is not None and request_id != self._parse_request_id:
            return
        scaled = pixmap.scaled(self.thumb_label.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.thumb_label.setPixmap(scaled)

    def _on_parse_error(self, err_msg: str, request_id: Optional[int] = None):
        if request_id is not None and request_id != self._parse_request_id:
            return
        self.parse_btn.setEnabled(True)
        self.cancel_parse_btn.setEnabled(False)
        # 前回の解析結果・トリミング設定を残留させない
        self.current_metadata = None
        self.trim_start = ""
        self.trim_end = ""
        self._update_trim_status_label()
        self.download_btn.setEnabled(False)
        self.open_trim_dialog_btn.setEnabled(False)
        self.clear_trim_btn.setEnabled(False)
        self.title_label.setText("タイトル: 解析エラー")
        self.uploader_label.setText("チャンネル: -")
        self.duration_label.setText("再生時間: -")
        self.status_label.setText(f"解析失敗: {err_msg}")
        QMessageBox.critical(self, "解析エラー", f"URLの解析に失敗しました:\n{err_msg}")
        self.log_signal.emit(f"URL解析失敗: {err_msg}")
        self.action_state_changed.emit()

    # --- 別ウィンドウ（ダイアログ）呼び出し ---
    def _open_trimming_dialog(self):
        if not self.current_metadata:
            return

        stream_url = self.current_metadata.get('stream_url', '')
        audio_url = self.current_metadata.get('audio_url', '')
        dialog = TrimmingDialog(
            stream_url=stream_url,
            audio_url=audio_url,
            initial_start=self.trim_start,
            initial_end=self.trim_end,
            parent=self
        )
        if dialog.exec() == TrimmingDialog.Accepted:
            self.trim_start = dialog.result_start
            self.trim_end = dialog.result_end
            self._update_trim_status_label()

    def _clear_trimming(self):
        self.trim_start = ""
        self.trim_end = ""
        self._update_trim_status_label()

    def _update_trim_status_label(self):
        if self.trim_start or self.trim_end:
            start_str = self.trim_start if self.trim_start else "先頭"
            end_str = self.trim_end if self.trim_end else "末尾"
            self.trim_status_label.setText(f"トリミング設定: ✂️ {start_str} ～ {end_str}")
            self.open_trim_dialog_btn.setText(f"✂️ 範囲指定トリミング（{start_str}〜{end_str}）の設定・プレビュー...")
            self.trim_status_label.setStyleSheet("color: #34ce57; font-weight: bold;")
            self.clear_trim_btn.setEnabled(True)
            self.log_signal.emit(f"トリミング設定更新: {start_str} ～ {end_str}")
        else:
            self.trim_status_label.setText("トリミング設定: 未設定 (全編ダウンロード)")
            self.open_trim_dialog_btn.setText("✂️ 範囲指定トリミングの設定・プレビュー...")
            self.trim_status_label.setStyleSheet("color: #ddd; font-weight: bold;")
            self.clear_trim_btn.setEnabled(False)
            self.log_signal.emit("トリミング設定解除")

    def _on_mode_changed(self):
        mode = "video" if self.radio_video.isChecked() else "audio"
        if mode == self._current_mode:
            return
        self._current_mode = mode
        if mode == "video":
            self.mode_desc_label.setText(
                "動画と音声を合わせて1ファイルにします（推奨）。画質・FPS・音質の上限を指定できます。"
            )
        else:
            self.mode_desc_label.setText(
                "音声のみを抽出します。画質（最高画質）とFPSの設定は無効になります。"
            )
        if mode == "video":
            self.combo_ext.clear()
            self.combo_ext.addItems(["mp4", "webm"])
            self.combo_quality.setEnabled(True)
            self.combo_fps.setEnabled(True)
        else:
            self.combo_ext.clear()
            self.combo_ext.addItems(["mp3", "wav"])
            self.combo_quality.setEnabled(False)
            self.combo_fps.setEnabled(False)

    def _on_lang_changed(self):
        # ダウンロード中は設定変更による再解析を抑止
        if self._is_downloading:
            return
        url = self.url_input.text().strip()
        if url and self.current_metadata:
            self._start_parse()

    def _set_settings_enabled(self, enabled: bool):
        for widget in (
            self.radio_video, self.radio_audio, self.combo_ext, self.combo_quality,
            self.combo_fps, self.combo_audio_bitrate, self.combo_lang, self.combo_concurrent
        ):
            widget.setEnabled(enabled)
        if enabled:
            is_video = self.radio_video.isChecked()
            self.combo_quality.setEnabled(is_video)
            self.combo_fps.setEnabled(is_video)

    def _on_concurrent_changed(self):
        val = self.combo_concurrent.currentData()
        if val is not None and self.set_setting:
            try:
                self.set_setting("default_concurrent_fragments", int(val))
                self.log_signal.emit(f"デフォルト並列分割数を {val} に設定しました。")
            except Exception as e:
                pass

    def _start_download(self):
        if self._is_downloading:
            return
        url = self.url_input.text().strip()
        out_dir = self.get_output_folder()

        if not url:
            QMessageBox.warning(self, "エラー", "URLを入力してください。")
            return

        if not self.current_metadata:
            QMessageBox.warning(self, "エラー", "先にURLを解析してください。")
            return

        if self._parsed_url != url:
            QMessageBox.warning(self, "エラー", "URLが変更されています。再度URL解析を実行してください。")
            return

        if not out_dir or not os.path.exists(out_dir):
            QMessageBox.warning(self, "エラー", "有効な保存先フォルダを選択してください。")
            return

        self._is_downloading = True
        self.download_btn.setEnabled(False)
        self.parse_btn.setEnabled(False)
        self.open_trim_dialog_btn.setEnabled(False)
        self.clear_trim_btn.setEnabled(False)
        self._set_settings_enabled(False)
        self.progress_bar.setValue(0)
        self._execute_actual_download()

    def _execute_actual_download(self):
        url = self.url_input.text().strip()
        out_dir = self.get_output_folder()

        mode = "video" if self.radio_video.isChecked() else "audio"
        ext = self.combo_ext.currentText()
        height = self.combo_quality.currentText()
        fps = self.combo_fps.currentText()
        bitrate = self.combo_audio_bitrate.currentText()

        start_time = self.trim_start
        end_time = self.trim_end
        lang = self.combo_lang.currentData()
        concurrent_fragments = int(self.combo_concurrent.currentData() or 4)
        cookie_opts = self.get_cookie_opts()

        self.status_label.setText("ダウンロード準備中...")
        self.cancel_download_btn.setEnabled(True)

        self.download_worker = DownloadWorker(
            url=url,
            output_dir=out_dir,
            mode=mode,
            ext=ext,
            height=height,
            fps=fps,
            audio_bitrate=bitrate,
            section_start=start_time,
            section_end=end_time,
            bin_dir=self.get_bin_dir(),
            lang=lang,
            concurrent_fragments=concurrent_fragments,
            cookie_opts=cookie_opts,
            parent=self
        )
        self.download_worker.progress_signal.connect(self._on_download_progress)
        self.download_worker.log_signal.connect(self.log_signal.emit)
        self.download_worker.finished_signal.connect(self._on_download_finished)
        self.download_worker.start()
        self.action_state_changed.emit()

    def _cancel_download(self):
        if self.download_worker and self.download_worker.isRunning():
            self.download_worker.cancel()
            self.cancel_download_btn.setEnabled(False)
            self.status_label.setText("キャンセル要求を送信中...")

    def _on_download_progress(self, info: Dict[str, Any]):
        pct = info.get('percent', 0.0)
        self.progress_bar.setValue(int(pct))
        
        speed = info.get('speed', '')
        eta = info.get('eta', '')
        self.status_label.setText(f"ダウンロード中: {pct:.1f}% ({speed} - 残り: {eta})")

    def _on_download_finished(self, success: bool, msg: str):
        self._is_downloading = False
        self.cancel_download_btn.setEnabled(False)
        self.download_btn.setEnabled(True)
        self.parse_btn.setEnabled(True)
        if self.current_metadata:
            self.open_trim_dialog_btn.setEnabled(True)
            self._set_settings_enabled(True)
            if self.trim_start or self.trim_end:
                self.clear_trim_btn.setEnabled(True)
        else:
            self._set_settings_enabled(True)
        if success:
            self.progress_bar.setValue(100)
            self.status_label.setText("ダウンロード完了！")
            QMessageBox.information(self, "完了", msg)
        elif "キャンセル" in (msg or ""):
            self.status_label.setText("ダウンロードを中断しました")
        else:
            self.status_label.setText("ダウンロード失敗")
            QMessageBox.critical(self, "エラー", msg)
        self.action_state_changed.emit()

    def _has_running_worker(self, worker) -> bool:
        return worker is not None and worker.isRunning()

    def has_running_workers(self) -> bool:
        if self._has_running_worker(self.download_worker):
            return True
        if any(w.isRunning() for w in self._parse_workers):
            return True
        if any(w.isRunning() for w in self._thumb_workers):
            return True
        return False

    def has_blocking_workers(self) -> bool:
        """ダウンロード可否判定用（サムネイル取得のみはブロッキングしない）"""
        if self._is_downloading or self._has_running_worker(self.download_worker):
            return True
        return any(w.isRunning() for w in self._parse_workers)

    def shutdown(self):
        """アプリ終了時に実行中の処理へキャンセルを要求する"""
        for worker in list(self._parse_workers):
            if worker.isRunning():
                worker.cancel()
        for thumb in list(self._thumb_workers):
            if thumb.isRunning():
                thumb.cancel()
        if self.download_worker and self.download_worker.isRunning():
            self.download_worker.cancel()
        self.cancel_download_btn.setEnabled(False)

    def _open_output_folder(self):
        folder = self.get_output_folder()
        if not folder or not os.path.exists(folder):
            QMessageBox.warning(self, "エラー", "保存先フォルダが存在しません。")
            return
        try:
            if sys.platform == "win32":
                os.startfile(folder)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
        except Exception as e:
            QMessageBox.warning(self, "エラー", f"フォルダを開けませんでした:\n{e}")
