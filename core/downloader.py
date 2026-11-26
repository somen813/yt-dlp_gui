import os
import sys
import logging
from datetime import datetime
from typing import Dict, Any, Optional, Callable
from PySide6.QtCore import QObject, Signal, QThread
import yt_dlp

import shutil
from core.renamer import FileRenamer, build_accept_language_header, detect_site_from_url_or_id

logger = logging.getLogger(__name__)

import re

ANSI_ESCAPE_PATTERN = re.compile(r'\x1b\[[0-9;]*[a-zA-Z]|\x1b\(B')

def clean_ansi_codes(text: str) -> str:
    """ANSI エスケープコード（カラーコード等）を除去する"""
    if not text:
        return ""
    return ANSI_ESCAPE_PATTERN.sub('', text)


def parse_time_to_seconds(time_str: Optional[str]) -> Optional[float]:
    """hh:mm:ss または mm:ss または 秒数文字列を float の秒数に変換"""
    if not time_str or not str(time_str).strip():
        return None
    parts = str(time_str).strip().split(':')
    try:
        parts = [float(p) for p in parts if p.strip()]
        if len(parts) == 3:
            return parts[0] * 3600.0 + parts[1] * 60.0 + parts[2]
        elif len(parts) == 2:
            return parts[0] * 60.0 + parts[1]
        elif len(parts) == 1:
            return parts[0]
    except ValueError:
        pass
    return None


class DownloadWorker(QThread):
    """バックグラウンドでダウンロードを実行するスレッドクラス"""
    progress_signal = Signal(dict)
    log_signal = Signal(str)
    finished_signal = Signal(bool, str)

    def __init__(
        self,
        url: str,
        output_dir: str,
        mode: str = "video",  # "video" or "audio"
        ext: str = "mp4",
        height: Optional[str] = None,
        fps: Optional[str] = None,
        audio_bitrate: Optional[str] = None,
        section_start: Optional[str] = None,  # hh:mm:ss or mm:ss or seconds
        section_end: Optional[str] = None,
        bin_dir: Optional[str] = None,
        lang: Optional[str] = None,
        concurrent_fragments: int = 4,
        cookie_opts: Optional[Dict[str, Any]] = None,
        parent: Optional[QObject] = None
    ):
        super().__init__(parent)
        self.url = url
        self.output_dir = output_dir
        self.mode = mode
        self.ext = ext
        self.height = height
        self.fps = fps
        self.audio_bitrate = audio_bitrate
        self.section_start = section_start
        self.section_end = section_end
        self.bin_dir = bin_dir or os.path.join(os.getcwd(), "bin")
        self.lang = lang
        self.concurrent_fragments = concurrent_fragments
        self.cookie_opts = cookie_opts or {}
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True

    def _progress_hook(self, d: Dict[str, Any]):
        if self._is_cancelled:
            raise yt_dlp.utils.DownloadError("ユーザーによってキャンセルされました。")

        status = d.get('status')
        if status == 'downloading':
            total_bytes = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
            downloaded_bytes = d.get('downloaded_bytes', 0)
            
            percent = 0.0
            if total_bytes > 0:
                percent = (downloaded_bytes / total_bytes) * 100.0
                
            speed = d.get('speed', 0) or 0
            speed_mb = speed / (1024 * 1024) if speed else 0.0
            eta = d.get('eta', 0) or 0

            speed_str = f"{speed_mb:.2f} MB/s" if speed else "N/A"
            eta_str = f"{eta}秒" if eta else "不明"
            
            filename = os.path.basename(d.get('filename', ''))
            
            info = {
                'status': 'downloading',
                'percent': percent,
                'downloaded_bytes': downloaded_bytes,
                'total_bytes': total_bytes,
                'speed': speed_str,
                'eta': eta_str,
                'filename': filename,
                'raw': d
            }
            self.progress_signal.emit(info)

        elif status == 'finished':
            info = {
                'status': 'finished',
                'percent': 100.0,
                'filename': os.path.basename(d.get('filename', '')),
                'raw': d
            }
            self.progress_signal.emit(info)
            self.log_signal.emit(f"ダウンロード完了: {d.get('filename')}")

    def _logger_callback(self, msg: str):
        cleaned_msg = clean_ansi_codes(msg).strip()
        if cleaned_msg:
            self.log_signal.emit(cleaned_msg)
            # ログファイル書き込み
            self._write_to_logfile(cleaned_msg)

    def _write_to_logfile(self, msg: str):
        try:
            log_dir = os.path.join(os.getcwd(), "data", "logs")
            os.makedirs(log_dir, exist_ok=True)
            today_str = datetime.now().strftime("%Y-%m-%d")
            log_path = os.path.join(log_dir, f"{today_str}.log")
            
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"[{timestamp}] {msg}\n")
        except Exception as e:
            logger.error(f"Failed to write log: {e}")

    def build_yt_dlp_opts(self) -> Dict[str, Any]:
        outtmpl = os.path.join(self.output_dir, '%(title)s [%(id)s].%(ext)s')
        
        ydl_opts: Dict[str, Any] = {
            'outtmpl': outtmpl,
            'progress_hooks': [self._progress_hook],
            'nocheckcertificate': True,
            'ignoreerrors': False,
            'logtostderr': False,
            'quiet': False,
            'no_color': True,
            'color': 'never',
            'addmetadata': True,
            'writethumbnail': False,
            'postprocessors': [{
                'key': 'FFmpegMetadata',
                'add_chapters': True,
                'add_metadata': True,
            }]
        }

        # Cookie オプションの適用
        if self.cookie_opts:
            ydl_opts.update(self.cookie_opts)

        # 並列分割ダウンロード（concurrent_fragment_downloads & aria2c サポート）
        if self.concurrent_fragments and int(self.concurrent_fragments) > 1:
            cf_val = int(self.concurrent_fragments)
            ydl_opts['concurrent_fragment_downloads'] = cf_val

            # aria2c の存在確認（bin ディレクトリまたは システムPATH）
            aria2c_bin = os.path.join(self.bin_dir, "aria2c.exe") if sys.platform == "win32" else os.path.join(self.bin_dir, "aria2c")
            aria2c_exec = aria2c_bin if os.path.exists(aria2c_bin) else "aria2c"
            has_aria2c = os.path.exists(aria2c_bin) or bool(shutil.which("aria2c"))
            # トリミング時は外部ダウンローダと競合するためネイティブ優先、それ以外で利用可能なら設定
            if has_aria2c and not (self.section_start or self.section_end):
                cf_str = str(min(cf_val, 16))
                ydl_opts['external_downloader'] = {
                    'http': aria2c_exec,
                    'https': aria2c_exec,
                    'ftp': aria2c_exec
                }
                ydl_opts['external_downloader_args'] = {
                    'aria2c': ['-s', cf_str, '-x', cf_str, '-k', '1M', '-j', cf_str]
                }

        # 言語指定およびサイト別ヘッダー
        site_type, _ = detect_site_from_url_or_id(self.url)
        if self.lang and self.lang.strip():
            lang_code = self.lang.strip()
            ydl_opts['http_headers'] = {
                'Accept-Language': build_accept_language_header(lang_code)
            }
            if site_type == 'youtube':
                ydl_opts['extractor_args'] = {
                    'youtube': {
                        'lang': [lang_code]
                    }
                }

        # comment タグに yt_id:<id> を明示的に付与
        ydl_opts['postprocessor_args'] = {
            'ffmpeg': ['-metadata', 'comment=yt_id:%(id)s']
        }

        # ffmpeg パスの指定
        ffmpeg_bin = os.path.join(self.bin_dir, "ffmpeg.exe") if sys.platform == "win32" else os.path.join(self.bin_dir, "ffmpeg")
        if os.path.exists(ffmpeg_bin):
            ydl_opts['ffmpeg_location'] = self.bin_dir

        # フォーマット指定の構築
        if self.mode == "audio":
            ydl_opts['format'] = 'bestaudio/best'
            extract_audio_pp = {
                'key': 'FFmpegExtractAudio',
                'preferredcodec': self.ext,  # 'mp3' or 'wav'
                'preferredquality': '192',
            }
            if self.audio_bitrate and self.audio_bitrate != "最高音質":
                bitrate_clean = self.audio_bitrate.replace('k', '')
                extract_audio_pp['preferredquality'] = bitrate_clean
            ydl_opts.setdefault('postprocessors', []).append(extract_audio_pp)
        else:
            # 動画モード
            # 画質フィルタ
            height_filter = ""
            if self.height and self.height != "最高画質":
                h_val = self.height.replace('p', '')
                height_filter = f"[height<={h_val}]"
                
            # FPSフィルタ
            fps_filter = ""
            if self.fps and self.fps != "指定なし":
                fps_filter = f"[fps<={self.fps}]"
                
            # ビットレートフィルタ
            audio_filter = ""
            if self.audio_bitrate and self.audio_bitrate != "最高音質":
                b_val = self.audio_bitrate.replace('k', '')
                audio_filter = f"[abr<={b_val}]"
            
            # yt-dlp フォーマット選択文字列
            # コーデック縛りを外して指定解像度以下の最良ストリームを確実に選択し、指定拡張子にマージ
            primary_fmt = f"bestvideo{height_filter}{fps_filter}+bestaudio{audio_filter}/bestvideo{height_filter}{fps_filter}+bestaudio/best{height_filter}{fps_filter}/best"
            ydl_opts['format'] = primary_fmt
            ydl_opts['merge_output_format'] = self.ext

        # トリミング指定 (download-sections)
        if self.section_start or self.section_end:
            start_sec = parse_time_to_seconds(self.section_start) or 0.0
            end_sec = parse_time_to_seconds(self.section_end) or float('inf')
            
            ydl_opts['download_ranges'] = yt_dlp.utils.download_range_func(None, [(start_sec, end_sec)])
            ydl_opts['force_keyframes_at_cuts'] = True

        return ydl_opts

    def run(self):
        try:
            self.log_signal.emit(f"ダウンロード開始: {self.url}")
            opts = self.build_yt_dlp_opts()
            
            from core.cookie_helper import clean_ansi_codes, format_friendly_error

            class CustomLogger:
                def __init__(self, callback):
                    self.callback = callback
                def debug(self, msg):
                    if not msg.startswith('[debug] '):
                        self.callback(clean_ansi_codes(msg))
                def info(self, msg):
                    self.callback(clean_ansi_codes(msg))
                def warning(self, msg):
                    self.callback(f"[警告] {clean_ansi_codes(msg)}")
                def error(self, msg):
                    self.callback(f"[エラー] {clean_ansi_codes(msg)}")
                    
            opts['logger'] = CustomLogger(self._logger_callback)

            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(self.url, download=False)
                video_id = info.get('id') if info else None
                webpage_url = info.get('webpage_url') if info else self.url
                
                # ダウンロード実行
                ydl.download([self.url])

                # 完了時・既存スキップ時のメタデータ追記処理
                if info and not self._is_cancelled:
                    expected_filepath = ydl.prepare_filename(info)
                    
                    # 拡張子が変更されているケース (audio抽出等) の探索
                    base_path, _ = os.path.splitext(expected_filepath)
                    possible_paths = [
                        expected_filepath,
                        f"{base_path}.{self.ext}",
                        f"{base_path}.mp4",
                        f"{base_path}.m4a",
                        f"{base_path}.mp3",
                        f"{base_path}.webm"
                    ]
                    
                    # ローカライズタイトルがある場合はリネーム・メタデータ更新
                    loc_title = None
                    site_type, _ = detect_site_from_url_or_id(self.url)
                    extractor_key = str(info.get('extractor_key', '')).lower() if info else ''
                    is_youtube = (site_type == 'youtube') or ('youtube' in extractor_key)
                    if is_youtube and self.lang and self.lang.strip() and video_id:
                        loc_title = FileRenamer.fetch_youtube_localized_title(video_id, self.lang.strip())

                    for p in possible_paths:
                        if os.path.exists(p):
                            if loc_title:
                                succ_rn, new_p, msg_rn = FileRenamer.rename_file(
                                    file_path=p,
                                    new_title=loc_title,
                                    file_id=video_id,
                                    bin_dir=self.bin_dir
                                )
                                if succ_rn:
                                    self.log_signal.emit(f"タイトルの言語反映: {loc_title}")
                                    p = new_p

                            succ = FileRenamer.write_metadata_to_file(
                                file_path=p,
                                file_id=video_id,
                                url=webpage_url,
                                title=loc_title,
                                bin_dir=self.bin_dir
                            )
                            if succ:
                                self.log_signal.emit(f"メタデータ書き込み完了 (ID: {video_id}, URL: {webpage_url})")
                            break
                
            if not self._is_cancelled:
                self.finished_signal.emit(True, "ダウンロードが完了しました。")
        except Exception as e:
            raw_err = str(e)
            friendly_err = format_friendly_error(raw_err)
            logger.error(f"Download error: {friendly_err}")
            self.log_signal.emit(f"エラー発生: {clean_ansi_codes(raw_err)}")
            self.finished_signal.emit(False, f"エラーが発生しました:\n{friendly_err}")
