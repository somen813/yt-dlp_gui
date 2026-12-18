import os
import logging
from typing import List, Dict, Any, Optional

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QGroupBox, QProgressBar, QMessageBox, QFrame,
    QFileDialog, QTableWidget, QTableWidgetItem, QHeaderView,
    QAbstractItemView
)

from core.renamer import FileRenamer, is_valid_media_id, sanitize_filename


logger = logging.getLogger(__name__)


class FetchTitlesWorker(QThread):
    """選択されたファイル群のファイルID検出および最新タイトル取得を行うスレッド"""
    # row, display_id, actual_file_id, new_title, status, source_url
    item_updated_signal = Signal(int, str, str, str, str, str)
    log_signal = Signal(str)
    finished_signal = Signal()

    def __init__(self, file_paths: List[str], lang: str, bin_dir: str,
                 cookie_opts: Optional[Dict[str, Any]] = None, parent=None):
        super().__init__(parent)
        self.file_paths = file_paths
        self.lang = lang
        self.bin_dir = bin_dir
        self.cookie_opts = cookie_opts or {}
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True

    def run(self):
        try:
            self.log_signal.emit(f"タイトル取得開始 (対象: {len(self.file_paths)}件, 言語: '{self.lang or 'デフォルト'}')")
            for row, path in enumerate(self.file_paths):
                if self._is_cancelled:
                    self.log_signal.emit("タイトル取得がキャンセルされました。")
                    break

                try:
                    filename = os.path.basename(path)
                    self.item_updated_signal.emit(row, "解析中...", "", "取得中...", "ID検索中", "")

                    file_id, source_url = FileRenamer.extract_source_info(path, bin_dir=self.bin_dir)
                    if self._is_cancelled:
                        break

                    actual_id = file_id if is_valid_media_id(file_id) else ""
                    if not actual_id and not source_url:
                        self.log_signal.emit(f"ファイルID/URLが検出できませんでした: {filename}")
                        self.item_updated_signal.emit(row, "不明", "", "N/A", "ID検出失敗", "")
                        continue

                    display_id = actual_id or (source_url if len(source_url) <= 30 else source_url[:27] + "...")
                    self.item_updated_signal.emit(row, display_id, actual_id, "タイトル取得中...", "タイトル取得中", source_url or "")
                    self.log_signal.emit(f"ソース情報検出成功 ({filename}) -> ID: {actual_id or '-'}, URL: {source_url}")

                    new_title = FileRenamer.fetch_title_for_id(
                        file_id=actual_id or "",
                        lang=self.lang,
                        bin_dir=self.bin_dir,
                        source_url=source_url,
                        cookie_opts=self.cookie_opts,
                        is_cancelled=lambda: self._is_cancelled
                    )
                    if self._is_cancelled:
                        break
                    if new_title:
                        self.log_signal.emit(f"タイトル取得完了 ({display_id}) -> {new_title}")
                        self.item_updated_signal.emit(row, display_id, actual_id, new_title, "取得完了", source_url or "")
                    else:
                        self.log_signal.emit(f"タイトルの取得に失敗しました: {display_id}")
                        self.item_updated_signal.emit(row, display_id, actual_id, "取得失敗", "タイトル取得失敗", source_url or "")
                except Exception as e:
                    logger.error(f"Title fetch failed for row {row}: {e}")
                    self.log_signal.emit(f"タイトル取得エラー ({os.path.basename(path)}): {e}")
                    self.item_updated_signal.emit(row, "エラー", "", "取得失敗", "エラー", "")
        finally:
            self.finished_signal.emit()


class RenameExecWorker(QThread):
    """プレビューされたタイトルを元に実際にリネームを実行するスレッド"""
    item_renamed_signal = Signal(int, str, str)  # row, new_path, status
    log_signal = Signal(str)
    finished_signal = Signal(int, int)  # success_count, fail_count

    def __init__(self, items_to_rename: List[Dict[str, Any]], bin_dir: str, parent=None):
        super().__init__(parent)
        self.items = items_to_rename  # [{'row': int, 'path': str, 'file_id': Optional[str], 'source_url': Optional[str], 'new_title': str}]
        self.bin_dir = bin_dir
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True

    def run(self):
        success_count = 0
        fail_count = 0

        for item in self.items:
            if self._is_cancelled:
                self.log_signal.emit("リネーム処理がキャンセルされました。")
                break

            row = item['row']
            old_path = item['path']
            file_id = item.get('file_id')
            source_url = item.get('source_url')
            new_title = item['new_title']

            succ, new_path, msg = FileRenamer.rename_file(
                file_path=old_path,
                new_title=new_title,
                file_id=file_id,
                bin_dir=self.bin_dir,
                source_url=source_url
            )
            if succ:
                success_count += 1
                self.log_signal.emit(f"[{row+1}] {msg}")
                self.item_renamed_signal.emit(row, new_path, "完了")
            else:
                fail_count += 1
                self.log_signal.emit(f"[{row+1}] {msg}")
                self.item_renamed_signal.emit(row, old_path, "失敗")

        self.finished_signal.emit(success_count, fail_count)


class RenameTab(QWidget):
    """ダウンロード済みファイルのタイトル変更・リネーム用UIタブ"""
    log_signal = Signal(str)
    action_state_changed = Signal()

    def __init__(self, get_output_folder_func, get_bin_dir_func, get_cookie_opts_func=None, parent=None):
        super().__init__(parent)
        self.get_output_folder = get_output_folder_func
        self.get_bin_dir = get_bin_dir_func
        self.get_cookie_opts = get_cookie_opts_func or (lambda: {})

        self.file_paths: List[str] = []
        self.fetch_worker: Optional[FetchTitlesWorker] = None
        self.rename_worker: Optional[RenameExecWorker] = None

        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        # --- 1. ファイル選択 ＆ 言語設定エリア ---
        top_box = QGroupBox("対象ファイル選択 ＆ タイトル言語設定")
        top_layout = QVBoxLayout(top_box)

        btn_layout = QHBoxLayout()
        self.add_files_btn = QPushButton("📁 ファイルを追加...")
        self.add_files_btn.clicked.connect(self._add_files)
        btn_layout.addWidget(self.add_files_btn)

        self.add_folder_btn = QPushButton("📂 フォルダを追加...")
        self.add_folder_btn.clicked.connect(self._add_folder)
        btn_layout.addWidget(self.add_folder_btn)

        self.clear_btn = QPushButton("🗑️ リストをクリア")
        self.clear_btn.clicked.connect(self._clear_list)
        btn_layout.addWidget(self.clear_btn)

        btn_layout.addStretch()
        top_layout.addLayout(btn_layout)

        lang_layout = QHBoxLayout()
        lang_layout.addWidget(QLabel("タイトルの言語:"))
        self.combo_lang = QComboBox()
        lang_options = [
            ("日本語 (ja)", "ja"),
            ("英語 (en)", "en"),
            ("韓国語 (ko)", "ko"),
            ("繁体字中国語 (zh-TW)", "zh-TW"),
            ("簡体字中国語 (zh-CN)", "zh-CN"),
            ("スペイン語 (es)", "es"),
            ("フランス語 (fr)", "fr"),
            ("ドイツ語 (de)", "de"),
            ("デフォルト (自動)", ""),
        ]
        for label, code in lang_options:
            self.combo_lang.addItem(label, userData=code)
        lang_layout.addWidget(self.combo_lang)

        self.fetch_titles_btn = QPushButton("🔍 タイトルを検索・取得")
        self.fetch_titles_btn.setStyleSheet("background-color: #008cba; color: white; font-weight: bold;")
        self.fetch_titles_btn.clicked.connect(self._start_fetch_titles)
        lang_layout.addWidget(self.fetch_titles_btn)

        lang_layout.addStretch()
        top_layout.addLayout(lang_layout)

        lang_help = QLabel("言語を選んで「タイトルを検索・取得」を押すと、変更後のファイル名プレビューが表示されます。")
        lang_help.setWordWrap(True)
        lang_help.setStyleSheet("color: #aaa;")
        top_layout.addWidget(lang_help)

        layout.addWidget(top_box)

        # --- 2. ファイル一覧テーブル ---
        table_box = QGroupBox("タイトル変更プレビュー一覧")
        table_layout = QVBoxLayout(table_box)

        self.table = QTableWidget()
        self.table.setColumnCount(5)
        self.table.setHorizontalHeaderLabels(["現在のファイル名", "変更後のファイル名（プレビュー）", "ファイルID", "新しいタイトル", "ステータス"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)

        table_layout.addWidget(self.table)
        layout.addWidget(table_box, stretch=1)

        # --- 3. 実行制御 ＆ プログレスバー ---
        exec_layout = QHBoxLayout()

        self.exec_rename_btn = QPushButton("✏️ タイトル変更（リネーム）を実行")
        self.exec_rename_btn.setStyleSheet("""
            QPushButton {
                background-color: #28a745;
                color: white;
                font-weight: bold;
                font-size: 14px;
                padding: 8px 24px;
                border-radius: 4px;
            }
            QPushButton:hover {
                background-color: #34ce57;
            }
            QPushButton:disabled {
                background-color: #444;
                color: #888;
            }
        """)
        self.exec_rename_btn.clicked.connect(self._exec_rename)
        exec_layout.addWidget(self.exec_rename_btn)

        self.cancel_btn = QPushButton("キャンセル")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel_process)
        exec_layout.addWidget(self.cancel_btn)

        layout.addLayout(exec_layout)

        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self.status_label = QLabel("ファイルを選択してください。")
        self.status_label.setStyleSheet("color: #aaa;")
        layout.addWidget(self.status_label)

    def _has_running_worker(self, worker) -> bool:
        return worker is not None and worker.isRunning()

    def has_running_workers(self) -> bool:
        return self._has_running_worker(self.fetch_worker) or self._has_running_worker(self.rename_worker)

    def shutdown(self):
        if self._has_running_worker(self.fetch_worker):
            self.fetch_worker.cancel()
        if self._has_running_worker(self.rename_worker):
            self.rename_worker.cancel()

    def _set_editing_enabled(self, enabled: bool):
        self.add_files_btn.setEnabled(enabled)
        self.add_folder_btn.setEnabled(enabled)
        self.clear_btn.setEnabled(enabled)

    def _add_files(self):
        if self.has_running_workers():
            return
        curr_folder = self.get_output_folder()
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "動画・音声ファイルを選択",
            curr_folder,
            "メディアファイル (*.mp4 *.m4a *.mp3 *.webm *.mkv *.avi *.flv);;すべてのファイル (*.*)"
        )
        if files:
            for f in files:
                if f not in self.file_paths:
                    self.file_paths.append(f)
            self._update_table()

    def _add_folder(self):
        if self.has_running_workers():
            return
        curr_folder = self.get_output_folder()
        folder = QFileDialog.getExistingDirectory(self, "フォルダを選択", curr_folder)
        if folder:
            valid_exts = {'.mp4', '.m4a', '.mp3', '.webm', '.mkv', '.avi', '.flv'}
            added = 0
            for root, _, files in os.walk(folder):
                for f in files:
                    ext = os.path.splitext(f)[1].lower()
                    if ext in valid_exts:
                        full_path = os.path.join(root, f)
                        if full_path not in self.file_paths:
                            self.file_paths.append(full_path)
                            added += 1
            self._update_table()
            self.log_signal.emit(f"フォルダから {added} 件のメディアファイルを追加しました。")

    def _clear_list(self):
        if self.has_running_workers():
            return
        self.file_paths.clear()
        self.table.setRowCount(0)
        self.status_label.setText("リストをクリアしました。")

    def _update_table(self):
        self.table.setRowCount(len(self.file_paths))
        for row, path in enumerate(self.file_paths):
            filename = os.path.basename(path)

            item_fn = QTableWidgetItem(filename)
            item_fn.setToolTip(path)
            item_preview = QTableWidgetItem("-")
            item_preview.setToolTip("タイトル取得後に変更後のファイル名を表示します")
            item_id = QTableWidgetItem("-")
            item_title = QTableWidgetItem("-")
            item_status = QTableWidgetItem("未取得")

            self.table.setItem(row, 0, item_fn)
            self.table.setItem(row, 1, item_preview)
            self.table.setItem(row, 2, item_id)
            self.table.setItem(row, 3, item_title)
            self.table.setItem(row, 4, item_status)

        self.status_label.setText(f"{len(self.file_paths)} 件のファイルが選択されています。")

    def _start_fetch_titles(self):
        if not self.file_paths:
            QMessageBox.warning(self, "警告", "対象となるファイルが選択されていません。")
            return
        if self.has_running_workers():
            return

        lang = self.combo_lang.currentData()
        self.fetch_titles_btn.setEnabled(False)
        self.exec_rename_btn.setEnabled(False)
        self._set_editing_enabled(False)
        self.cancel_btn.setEnabled(True)

        self.progress_bar.setRange(0, len(self.file_paths))
        self.progress_bar.setValue(0)
        self.status_label.setText("タイトル取得中...")

        self.fetch_worker = FetchTitlesWorker(
            file_paths=list(self.file_paths),
            lang=lang,
            bin_dir=self.get_bin_dir(),
            cookie_opts=self.get_cookie_opts() or {},
            parent=self
        )
        self.fetch_worker.item_updated_signal.connect(self._on_fetch_item_updated)
        self.fetch_worker.log_signal.connect(self.log_signal.emit)
        self.fetch_worker.finished_signal.connect(self._on_fetch_finished)
        self.fetch_worker.start()
        self.action_state_changed.emit()

    def _preview_filename(self, row: int, new_title: str, actual_file_id: str) -> str:
        """リネーム後のファイル名プレビュー（衝突時の連番は含まない目安表示）"""
        if row >= len(self.file_paths):
            return "-"
        path = self.file_paths[row]
        _, ext = os.path.splitext(os.path.basename(path))
        clean_id = actual_file_id if is_valid_media_id(actual_file_id) else ""
        id_part = f" [{clean_id}]" if clean_id else ""
        max_title_len = max(1, 240 - len(ext) - len(id_part))
        clean_title = sanitize_filename(new_title, max_length=max_title_len) or "Untitled"
        return f"{clean_title}{id_part}{ext}"

    def _on_fetch_item_updated(self, row: int, display_id: str, actual_file_id: str, new_title: str, status: str, source_url: str = ""):
        if row < self.table.rowCount():
            id_item = QTableWidgetItem(display_id)
            id_item.setData(Qt.UserRole, source_url)
            id_item.setData(Qt.UserRole + 1, actual_file_id if is_valid_media_id(actual_file_id) else "")
            self.table.setItem(row, 2, id_item)
            self.table.setItem(row, 3, QTableWidgetItem(new_title))
            status_item = QTableWidgetItem(status)
            if status == "取得完了":
                status_item.setForeground(QColor("#7ee787"))
            elif status in ("取得失敗", "ID検出失敗", "エラー"):
                status_item.setForeground(QColor("#ff7b72"))
            elif status in ("タイトル取得中", "ID検索中"):
                status_item.setForeground(QColor("#ffa657"))
            self.table.setItem(row, 4, status_item)
            preview_text = self._preview_filename(row, new_title, actual_file_id) if status == "取得完了" else "-"
            self.table.setItem(row, 1, QTableWidgetItem(preview_text))
            self.progress_bar.setValue(row + 1)

    def _on_fetch_finished(self):
        self.fetch_titles_btn.setEnabled(True)
        self.exec_rename_btn.setEnabled(True)
        self._set_editing_enabled(True)
        self.cancel_btn.setEnabled(False)
        self.status_label.setText("タイトル取得完了。確認後「タイトル変更を実行」を押してください。")
        self.log_signal.emit("タイトル検索・取得処理が完了しました。")
        self.action_state_changed.emit()

    def _exec_rename(self):
        if self.has_running_workers():
            return
        items_to_rename = []
        for row in range(self.table.rowCount()):
            if row >= len(self.file_paths):
                break
            path = self.file_paths[row]
            file_id_item = self.table.item(row, 2)
            title_item = self.table.item(row, 3)

            actual_file_id = ""
            source_url = None
            if file_id_item:
                stored_id = file_id_item.data(Qt.UserRole + 1)
                if is_valid_media_id(stored_id):
                    actual_file_id = stored_id
                source_url = file_id_item.data(Qt.UserRole)
            new_title = title_item.text() if title_item else ""

            has_valid_source = bool(actual_file_id) or bool(source_url)
            if has_valid_source and new_title and new_title not in ("-", "取得失敗", "N/A", "取得中...", "タイトル取得中..."):
                items_to_rename.append({
                    'row': row,
                    'path': path,
                    'file_id': actual_file_id or None,
                    'source_url': source_url,
                    'new_title': new_title
                })

        if not items_to_rename:
            QMessageBox.warning(self, "警告", "リネーム可能な項目がありません。まずタイトルを検索・取得してください。")
            return

        confirm = QMessageBox.question(
            self,
            "確認",
            f"選択された {len(items_to_rename)} 件のファイルを新しいタイトルにリネームしますか？",
            QMessageBox.Yes | QMessageBox.No
        )
        if confirm != QMessageBox.Yes:
            return

        self.fetch_titles_btn.setEnabled(False)
        self.exec_rename_btn.setEnabled(False)
        self._set_editing_enabled(False)
        self.cancel_btn.setEnabled(True)

        self.progress_bar.setRange(0, len(items_to_rename))
        self.progress_bar.setValue(0)
        self.status_label.setText("リネーム実行中...")

        self.rename_worker = RenameExecWorker(
            items_to_rename=items_to_rename,
            bin_dir=self.get_bin_dir(),
            parent=self
        )
        self.rename_worker.item_renamed_signal.connect(self._on_item_renamed)
        self.rename_worker.log_signal.connect(self.log_signal.emit)
        self.rename_worker.finished_signal.connect(self._on_rename_finished)
        self.rename_worker.start()
        self.action_state_changed.emit()

    def _on_item_renamed(self, row: int, new_path: str, status: str):
        if row < len(self.file_paths):
            self.file_paths[row] = new_path
            new_filename = os.path.basename(new_path)
            item_fn = QTableWidgetItem(new_filename)
            item_fn.setToolTip(new_path)
            self.table.setItem(row, 0, item_fn)
            self.table.setItem(row, 1, QTableWidgetItem(new_filename))
            self.table.setItem(row, 4, QTableWidgetItem(status))
            self.progress_bar.setValue(self.progress_bar.value() + 1)

    def _on_rename_finished(self, success_count: int, fail_count: int):
        self.fetch_titles_btn.setEnabled(True)
        self.exec_rename_btn.setEnabled(True)
        self._set_editing_enabled(True)
        self.cancel_btn.setEnabled(False)
        self.status_label.setText(f"リネーム処理完了 (成功: {success_count}件, 失敗: {fail_count}件)")
        QMessageBox.information(self, "完了", f"リネーム処理が完了しました。\n成功: {success_count} 件 / 失敗: {fail_count} 件")
        self.log_signal.emit(f"リネーム処理完了 (成功: {success_count}, 失敗: {fail_count})")
        self.action_state_changed.emit()

    def _cancel_process(self):
        if self.fetch_worker and self.fetch_worker.isRunning():
            self.fetch_worker.cancel()
        if self.rename_worker and self.rename_worker.isRunning():
            self.rename_worker.cancel()
        self.cancel_btn.setEnabled(False)
        self.status_label.setText("キャンセルのシグナルを送信しました...")
