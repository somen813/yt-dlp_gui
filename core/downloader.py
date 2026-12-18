import os
import sys
import logging
import shutil
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Any, Optional, List

from PySide6.QtCore import QThread, Signal
import yt_dlp

from core.paths import BIN_DIR, LOGS_DIR
from core.cookie_helper import clean_ansi_codes, format_friendly_error
from core.renamer import FileRenamer, build_accept_language_header, detect_site_from_url_or_id

logger = logging.getLogger(__name__)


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


class DownloadCancelled(Exception):
    """ユーザーによるダウンロードキャンセルを示す例外"""


@dataclass
class DownloadResult:
    success: bool
    message: str
    cancelled: bool = False
    file_path: Optional[str] = None


def build_yt_dlp_opts(
    url: str,
    output_dir: str,
    mode: str = "video",
    ext: str = "mp4",
    height: Optional[str] = None,
    fps: Optional[str] = None,
    audio_bitrate: Optional[str] = None,
    section_start: Optional[str] = None,
    section_end: Optional[str] = None,
    bin_dir: Optional[str] = None,
    lang: Optional[str] = None,
    concurrent_fragments: int = 4,
    cookie_opts: Optional[Dict[str, Any]] = None,
    progress_hook=None,
) -> Dict[str, Any]:
    """yt-dlp に渡すオプション辞書を構築する（Qt 非依存）"""
    bin_path = bin_dir or str(BIN_DIR)
    outtmpl = os.path.join(output_dir, '%(title)s [%(id)s].%(ext)s')

    ydl_opts: Dict[str, Any] = {
        'outtmpl': outtmpl,
        'ignoreerrors': False,
        'quiet': False,
        'no_color': True,
        'noplaylist': True,
        'writethumbnail': False,
        'postprocessors': [{
            'key': 'FFmpegMetadata',
            'add_chapters': True,
            'add_metadata': True,
        }]
    }
    if progress_hook:
        ydl_opts['progress_hooks'] = [progress_hook]

    if cookie_opts:
        ydl_opts.update(cookie_opts)

    # 並列分割ダウンロード（concurrent_fragment_downloads & aria2c サポート）
    if concurrent_fragments and int(concurrent_fragments) > 1:
        cf_val = int(concurrent_fragments)
        ydl_opts['concurrent_fragment_downloads'] = cf_val

        aria2c_bin = os.path.join(bin_path, "aria2c.exe") if sys.platform == "win32" else os.path.join(bin_path, "aria2c")
        aria2c_exec = aria2c_bin if os.path.exists(aria2c_bin) else "aria2c"
        has_aria2c = os.path.exists(aria2c_bin) or bool(shutil.which("aria2c"))
        # トリミング時は外部ダウンローダと競合するためネイティブ優先
        if has_aria2c and not (section_start or section_end):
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
    site_type, _ = detect_site_from_url_or_id(url)
    if lang and lang.strip():
        lang_code = lang.strip()
        ydl_opts['http_headers'] = {
            'Accept-Language': build_accept_language_header(lang_code)
        }
        if site_type == 'youtube':
            ydl_opts['extractor_args'] = {
                'youtube': {
                    'lang': [lang_code]
                }
            }

    # ffmpeg パスの指定
    ffmpeg_bin = os.path.join(bin_path, "ffmpeg.exe") if sys.platform == "win32" else os.path.join(bin_path, "ffmpeg")
    if os.path.exists(ffmpeg_bin):
        ydl_opts['ffmpeg_location'] = bin_path

    # フォーマット指定の構築
    if mode == "audio":
        ydl_opts['format'] = 'bestaudio/best'
        extract_audio_pp = {
            'key': 'FFmpegExtractAudio',
            'preferredcodec': ext,
            'preferredquality': '192',
        }
        if audio_bitrate and audio_bitrate != "最高音質":
            extract_audio_pp['preferredquality'] = audio_bitrate.replace('k', '')
        ydl_opts.setdefault('postprocessors', []).append(extract_audio_pp)
    else:
        height_filter = ""
        if height and height != "最高画質":
            h_val = height.replace('p', '')
            height_filter = f"[height<={h_val}]"

        fps_filter = ""
        if fps and fps != "指定なし":
            fps_filter = f"[fps<={fps}]"

        audio_filter = ""
        if audio_bitrate and audio_bitrate != "最高音質":
            b_val = audio_bitrate.replace('k', '')
            audio_filter = f"[abr<={b_val}]"

        # 指定拡張子を優先し、該当フォーマットが無い場合は自動的に最高画質へフォールバックする
        ext_lower = (ext or "").lower()
        if ext_lower == "webm":
            pref_video_ext, pref_audio_ext = "webm", "webm"
        else:
            pref_video_ext, pref_audio_ext = "mp4", "m4a"

        pref_video = f"bestvideo[ext={pref_video_ext}]{height_filter}{fps_filter}"
        pref_audio = f"bestaudio[ext={pref_audio_ext}]{audio_filter}"
        any_video = f"bestvideo{height_filter}{fps_filter}"
        any_audio = f"bestaudio{audio_filter}"

        primary_fmt = (
            f"{pref_video}+{pref_audio}/"
            f"{any_video}+{any_audio}/"
            f"{any_video}+bestaudio/"
            f"best{height_filter}{fps_filter}{audio_filter}/"
            f"best{height_filter}{fps_filter}/best"
        )
        ydl_opts['format'] = primary_fmt
        ydl_opts['merge_output_format'] = ext

    # トリミング指定 (download_ranges)
    if section_start or section_end:
        start_sec: Optional[float] = 0.0
        end_sec: Optional[float] = float('inf')
        if section_start and str(section_start).strip():
            start_sec = parse_time_to_seconds(section_start)
            if start_sec is None:
                raise ValueError(f"開始位置の時刻形式が不正です: {section_start}")
            if start_sec < 0:
                raise ValueError("開始位置は 0 秒以上を指定してください。")
        if section_end and str(section_end).strip():
            end_sec = parse_time_to_seconds(section_end)
            if end_sec is None:
                raise ValueError(f"終了位置の時刻形式が不正です: {section_end}")
            if end_sec < 0:
                raise ValueError("終了位置は 0 秒以上を指定してください。")
        if start_sec >= end_sec:
            raise ValueError("開始位置は終了位置より前に指定してください。")
        ydl_opts['download_ranges'] = yt_dlp.utils.download_range_func(None, [(start_sec, end_sec)])
        ydl_opts['force_keyframes_at_cuts'] = True

    return ydl_opts


def _build_progress_info(d: Dict[str, Any]) -> Dict[str, Any]:
    status = d.get('status')
    if status == 'downloading':
        total_bytes = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
        downloaded_bytes = d.get('downloaded_bytes', 0)
        percent = (downloaded_bytes / total_bytes) * 100.0 if total_bytes > 0 else 0.0
        speed = d.get('speed', 0) or 0
        speed_mb = speed / (1024 * 1024) if speed else 0.0
        eta = d.get('eta', 0) or 0
        return {
            'status': 'downloading',
            'percent': percent,
            'downloaded_bytes': downloaded_bytes,
            'total_bytes': total_bytes,
            'speed': f"{speed_mb:.2f} MB/s" if speed else "N/A",
            'eta': f"{eta}秒" if eta else "不明",
            'filename': os.path.basename(d.get('filename', '')),
            'raw': d
        }
    return {
        'status': 'finished',
        'percent': 100.0,
        'filename': os.path.basename(d.get('filename', '')),
        'raw': d
    }


def _resolve_downloaded_file(
    ydl,
    info: Optional[Dict[str, Any]],
    finished_files: List[str],
    output_dir: str,
    ext: str,
    mode: str
) -> Optional[str]:
    """ダウンロード・マージ後の実ファイルパスを特定する"""
    candidates: List[str] = []

    def add(path: Any):
        if isinstance(path, str) and path and path not in candidates:
            candidates.append(path)

    if isinstance(info, dict):
        add(info.get('filepath'))
        for rd in info.get('requested_downloads') or []:
            if isinstance(rd, dict):
                add(rd.get('filepath'))
                add(rd.get('_filename'))
        add(info.get('_filename'))
        add(info.get('filename'))
    for path in finished_files:
        add(path)

    def is_existing_final(path: str) -> bool:
        return os.path.exists(path) and not path.endswith(('.part', '.ytdl', '.temp'))

    for path in candidates:
        if is_existing_final(path):
            return path

    # フォールバック: prepare_filename から拡張子候補を探索（.mkv フォールバック含む）
    base_path: Optional[str] = None
    if isinstance(info, dict) and ydl is not None:
        try:
            prepared = ydl.prepare_filename(info)
            if prepared:
                base_path = os.path.splitext(prepared)[0]
        except Exception:
            base_path = None

    fallback_paths: List[str] = []
    if base_path:
        exts: List[str] = []
        for candidate_ext in (
            ext, 'mp4', 'mkv', 'webm', 'm4a', 'mp3', 'wav', 'opus', 'ogg', 'flac', 'aac'
        ):
            if candidate_ext and candidate_ext not in exts:
                exts.append(candidate_ext)
        fallback_paths = [f"{base_path}.{candidate_ext}" for candidate_ext in exts]
        if isinstance(info, dict):
            orig = info.get('_filename')
            if isinstance(orig, str):
                fallback_paths.insert(0, orig)

    for path in fallback_paths:
        if is_existing_final(path):
            return path

    return None


def execute_download(
    url: str,
    output_dir: str,
    mode: str = "video",
    ext: str = "mp4",
    height: Optional[str] = None,
    fps: Optional[str] = None,
    audio_bitrate: Optional[str] = None,
    section_start: Optional[str] = None,
    section_end: Optional[str] = None,
    bin_dir: Optional[str] = None,
    lang: Optional[str] = None,
    concurrent_fragments: int = 4,
    cookie_opts: Optional[Dict[str, Any]] = None,
    progress_cb=None,
    log_cb=None,
    is_cancelled=None,
) -> DownloadResult:
    """1件のダウンロードを実行し、結果を DownloadResult で返す（Qt 非依存）"""
    bin_path = bin_dir or str(BIN_DIR)

    def emit_log(msg: str):
        if log_cb:
            cleaned = clean_ansi_codes(msg)
            if cleaned:
                log_cb(cleaned)

    def cancelled() -> bool:
        return bool(is_cancelled and is_cancelled())

    finished_files: List[str] = []

    def progress_hook(d: Dict[str, Any]):
        if cancelled():
            raise DownloadCancelled("ユーザーによってキャンセルされました。")
        status = d.get('status')
        info = _build_progress_info(d)
        if progress_cb:
            progress_cb(info)
        if status == 'finished':
            fn = d.get('filename')
            if fn:
                finished_files.append(fn)
            emit_log(f"ダウンロード完了: {fn}")

    class CustomLogger:
        def debug(self, msg):
            if not str(msg).startswith('[debug] '):
                emit_log(msg)

        def info(self, msg):
            emit_log(msg)

        def warning(self, msg):
            emit_log(f"[警告] {msg}")

        def error(self, msg):
            emit_log(f"[エラー] {msg}")

    emit_log(f"ダウンロード開始: {url}")
    file_path: Optional[str] = None
    if cancelled():
        return DownloadResult(False, "ダウンロードがキャンセルされました。", cancelled=True)
    if not output_dir or not os.path.isdir(output_dir):
        return DownloadResult(False, "保存先フォルダが存在しません。")
    if not os.access(output_dir, os.W_OK):
        return DownloadResult(False, "保存先フォルダに書き込み権限がありません。")
    try:
        opts = build_yt_dlp_opts(
            url=url,
            output_dir=output_dir,
            mode=mode,
            ext=ext,
            height=height,
            fps=fps,
            audio_bitrate=audio_bitrate,
            section_start=section_start,
            section_end=section_end,
            bin_dir=bin_path,
            lang=lang,
            concurrent_fragments=concurrent_fragments,
            cookie_opts=cookie_opts,
            progress_hook=progress_hook,
        )
        opts['logger'] = CustomLogger()

        with yt_dlp.YoutubeDL(opts) as ydl:
            # 事前の extract_info は行わず、1回の extract_info(download=True) に統一
            info = ydl.extract_info(url, download=True)
            if cancelled():
                return DownloadResult(False, "ダウンロードがキャンセルされました。", cancelled=True)

            video_id = info.get('id') if isinstance(info, dict) else None
            webpage_url = (info.get('webpage_url') if isinstance(info, dict) else None) or url
            file_path = _resolve_downloaded_file(ydl, info, finished_files, output_dir, ext, mode)

            if info and file_path:
                loc_title = None
                site_type, _ = detect_site_from_url_or_id(url)
                extractor_key = str(info.get('extractor_key', '')).lower()
                is_youtube = (site_type == 'youtube') or ('youtube' in extractor_key)
                if is_youtube and lang and lang.strip() and video_id:
                    loc_title = FileRenamer.fetch_youtube_localized_title(
                        video_id, lang.strip(), cookie_opts=cookie_opts
                    )

                metadata_attempted = False
                if loc_title:
                    succ_rn, new_p, msg_rn = FileRenamer.rename_file(
                        file_path=file_path,
                        new_title=loc_title,
                        file_id=video_id,
                        bin_dir=bin_path,
                        source_url=webpage_url,
                    )
                    if succ_rn:
                        emit_log(f"タイトルの言語反映: {loc_title}")
                        file_path = new_p
                        metadata_attempted = True
                        if "メタデータ更新は失敗" in msg_rn:
                            emit_log("[警告] メタデータの書き込みに失敗しました。")
                    else:
                        emit_log(f"[警告] タイトルの言語反映に失敗しました: {msg_rn}")

                if not metadata_attempted:
                    succ = FileRenamer.write_metadata_to_file(
                        file_path=file_path,
                        file_id=video_id,
                        url=webpage_url,
                        title=loc_title,
                        bin_dir=bin_path,
                    )
                    if succ:
                        emit_log(f"メタデータ書き込み完了 (ID: {video_id}, URL: {webpage_url})")
                    else:
                        emit_log("[警告] メタデータの書き込みに失敗しました。")
            elif info:
                emit_log("[警告] ダウンロード後の出力ファイルを特定できませんでした。")

        if cancelled():
            return DownloadResult(False, "ダウンロードがキャンセルされました。", cancelled=True)
        return DownloadResult(True, "ダウンロードが完了しました。", file_path=file_path)

    except DownloadCancelled:
        return DownloadResult(False, "ダウンロードがキャンセルされました。", cancelled=True, file_path=file_path)
    except Exception as e:
        if cancelled():
            return DownloadResult(False, "ダウンロードがキャンセルされました。", cancelled=True, file_path=file_path)
        raw_err = str(e)
        friendly_err = format_friendly_error(raw_err)
        logger.error(f"Download error: {friendly_err}")
        emit_log(f"エラー発生: {clean_ansi_codes(raw_err)}")
        return DownloadResult(False, f"エラーが発生しました:\n{friendly_err}", cancelled=False, file_path=file_path)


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
        section_start: Optional[str] = None,
        section_end: Optional[str] = None,
        bin_dir: Optional[str] = None,
        lang: Optional[str] = None,
        concurrent_fragments: int = 4,
        cookie_opts: Optional[Dict[str, Any]] = None,
        parent: Optional[QThread] = None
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
        self.bin_dir = bin_dir or str(BIN_DIR)
        self.lang = lang
        self.concurrent_fragments = concurrent_fragments
        self.cookie_opts = cookie_opts or {}
        self._is_cancelled = False

    def cancel(self):
        self._is_cancelled = True

    def _logger_callback(self, msg: str):
        cleaned_msg = clean_ansi_codes(msg)
        if cleaned_msg:
            self.log_signal.emit(cleaned_msg)
            self._write_to_logfile(cleaned_msg)

    def _write_to_logfile(self, msg: str):
        try:
            log_dir = str(LOGS_DIR)
            os.makedirs(log_dir, exist_ok=True)
            today_str = datetime.now().strftime("%Y-%m-%d")
            log_path = os.path.join(log_dir, f"{today_str}.log")

            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"[{timestamp}] {msg}\n")
        except Exception as e:
            logger.error(f"Failed to write log: {e}")

    def build_yt_dlp_opts(self) -> Dict[str, Any]:
        return build_yt_dlp_opts(
            url=self.url,
            output_dir=self.output_dir,
            mode=self.mode,
            ext=self.ext,
            height=self.height,
            fps=self.fps,
            audio_bitrate=self.audio_bitrate,
            section_start=self.section_start,
            section_end=self.section_end,
            bin_dir=self.bin_dir,
            lang=self.lang,
            concurrent_fragments=self.concurrent_fragments,
            cookie_opts=self.cookie_opts,
        )

    def run(self):
        try:
            result = execute_download(
                url=self.url,
                output_dir=self.output_dir,
                mode=self.mode,
                ext=self.ext,
                height=self.height,
                fps=self.fps,
                audio_bitrate=self.audio_bitrate,
                section_start=self.section_start,
                section_end=self.section_end,
                bin_dir=self.bin_dir,
                lang=self.lang,
                concurrent_fragments=self.concurrent_fragments,
                cookie_opts=self.cookie_opts,
                progress_cb=self.progress_signal.emit,
                log_cb=self._logger_callback,
                is_cancelled=lambda: self._is_cancelled,
            )
            self.finished_signal.emit(result.success, result.message)
        except Exception as e:
            logger.error(f"DownloadWorker unexpected error: {e}", exc_info=True)
            self.finished_signal.emit(False, f"エラーが発生しました:\n{format_friendly_error(str(e))}")
