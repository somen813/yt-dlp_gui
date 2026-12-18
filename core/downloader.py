import os
import sys
import logging
import shutil
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Any, Optional, List

from PySide6.QtCore import QThread, Signal

from core.paths import BIN_DIR, LOGS_DIR
from core.cookie_helper import clean_ansi_codes, format_friendly_error
from core.renamer import FileRenamer, build_accept_language_header, detect_site_from_url_or_id
from core.ytdlp_cli import (
    run_cli_process,
    resolve_ytdlp_command,
    parse_progress_line,
    cookie_opts_to_args,
    YtDlpCancelled,
    YtDlpCliError,
)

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
        ydl_opts['download_sections'] = (start_sec, end_sec)
        ydl_opts['force_keyframes_at_cuts'] = True

    return ydl_opts


def opts_to_cli_args(opts: Dict[str, Any]) -> List[str]:
    """build_yt_dlp_opts() の辞書を yt-dlp CLI 引数リストへ変換する"""
    args: List[str] = []
    if opts.get('noplaylist'):
        args.append('--no-playlist')
    if opts.get('no_color'):
        args.append('--no-color')
    if opts.get('outtmpl'):
        args += ['-o', str(opts['outtmpl'])]
    if opts.get('format'):
        args += ['-f', str(opts['format'])]
    if opts.get('merge_output_format'):
        args += ['--merge-output-format', str(opts['merge_output_format'])]
    if opts.get('concurrent_fragment_downloads'):
        args += ['--concurrent-fragments', str(int(opts['concurrent_fragment_downloads']))]
    if opts.get('ffmpeg_location'):
        args += ['--ffmpeg-location', str(opts['ffmpeg_location'])]

    # Cookie
    args += cookie_opts_to_args(opts)

    # HTTPヘッダー
    for key, value in (opts.get('http_headers') or {}).items():
        args += ['--add-header', f"{key}: {value}"]

    # extractor-args（例: youtube:lang=ja）
    for extractor, params in (opts.get('extractor_args') or {}).items():
        parts = []
        for pk, pv in (params or {}).items():
            if isinstance(pv, (list, tuple)):
                parts.extend(f"{pk}={v}" for v in pv)
            else:
                parts.append(f"{pk}={pv}")
        if parts:
            args += ['--extractor-args', f"{extractor}:" + ";".join(parts)]

    # ポストプロセッサ
    for pp in opts.get('postprocessors') or []:
        if not isinstance(pp, dict):
            continue
        key = pp.get('key')
        if key == 'FFmpegMetadata':
            args.append('--embed-metadata')
            if pp.get('add_chapters'):
                args.append('--embed-chapters')
        elif key == 'FFmpegExtractAudio':
            args.append('--extract-audio')
            if pp.get('preferredcodec'):
                args += ['--audio-format', str(pp['preferredcodec'])]
            quality = pp.get('preferredquality')
            if quality:
                q = str(quality)
                if q.isdigit() and int(q) > 10:
                    q = f"{q}K"
                args += ['--audio-quality', q]

    # 外部ダウンローダ (aria2c)
    external = opts.get('external_downloader') or {}
    if isinstance(external, dict) and external.get('http'):
        downloader_name = os.path.basename(str(external['http'])).rsplit('.', 1)[0]
        args += ['--external-downloader', str(external['http'])]
        ed_args = (opts.get('external_downloader_args') or {}).get(downloader_name.lower())
        if ed_args:
            args += ['--external-downloader-args', f"{downloader_name}:" + " ".join(str(a) for a in ed_args)]

    # トリミング範囲
    sections = opts.get('download_sections')
    if sections:
        start_sec, end_sec = sections
        start_str = str(int(start_sec)) if float(start_sec) == int(start_sec) else str(start_sec)
        if end_sec is None or end_sec == float('inf'):
            section_str = f"*{start_str}-inf"
        else:
            end_str = str(int(end_sec)) if float(end_sec) == int(end_sec) else str(end_sec)
            section_str = f"*{start_str}-{end_str}"
        args += ['--download-sections', section_str]
    if opts.get('force_keyframes_at_cuts'):
        args.append('--force-keyframes-at-cuts')

    return args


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

    # フォールバック: 出力先で [id] を含む最終ファイル（拡張子候補）を探索する
    # IDが不明な場合は無関係な既存ファイルを拾わないよう探索しない
    video_id = str(info.get('id') or '') if isinstance(info, dict) else ''
    if video_id and video_id.upper() not in ("NA", "N/A") and output_dir and os.path.isdir(output_dir):
        exts: List[str] = []
        for candidate_ext in (
            ext, 'mp4', 'mkv', 'webm', 'm4a', 'mp3', 'wav', 'opus', 'ogg', 'flac', 'aac'
        ):
            if candidate_ext and candidate_ext not in exts:
                exts.append(candidate_ext)
        try:
            names = os.listdir(output_dir)
        except OSError:
            names = []
        for name in names:
            if f"[{video_id}]" not in name:
                continue
            full = os.path.join(output_dir, name)
            if is_existing_final(full):
                cand_ext = os.path.splitext(name)[1].lstrip('.').lower()
                if cand_ext in [e.lower() for e in exts]:
                    return full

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
    collected_info: Dict[str, Any] = {}

    def on_cli_line(source: str, line: str):
        if cancelled():
            raise YtDlpCancelled("ユーザーによってキャンセルされました。")
        text = line.rstrip("\r\n")
        stripped = text.strip()
        if stripped.startswith("YTDLP_PROGRESS:"):
            parsed = parse_progress_line(stripped)
            if parsed is not None and progress_cb:
                progress_cb(parsed)
            return
        if stripped.startswith("YTDLP_FILE:"):
            path = stripped[len("YTDLP_FILE:"):].strip()
            if path:
                finished_files.append(path)
            return
        if stripped.startswith("YTDLP_INFO:"):
            payload = stripped[len("YTDLP_INFO:"):]
            parts = payload.split("|", 2)
            if len(parts) == 3:
                def _clean(v: str) -> Optional[str]:
                    value = v.strip()
                    return None if value in ("", "NA", "N/A") else value
                collected_info.update({
                    'id': _clean(parts[0]),
                    'webpage_url': _clean(parts[1]),
                    'extractor_key': _clean(parts[2]) or '',
                })
            return
        parsed = parse_progress_line(text)
        if parsed is not None:
            if progress_cb:
                progress_cb(parsed)
            return
        if stripped and not stripped.startswith("[debug] "):
            emit_log(text)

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
        )

        command = resolve_ytdlp_command(bin_path)
        if command is None:
            return DownloadResult(
                False,
                "エラーが発生しました:\nyt-dlp 実行ファイルが見つかりません。設定の『バイナリ管理』から yt-dlp を取得してください。",
            )

        cli_args = opts_to_cli_args(opts)
        cli_args += [
            '--newline',
            '--progress',
            '--progress-template',
            'download:YTDLP_PROGRESS:%(progress._percent_str)s|%(progress.speed)s|%(progress.eta)s|%(progress.filename)s',
            '--print', 'after_move:YTDLP_FILE:%(filepath)s',
            '--print', 'before_dl:YTDLP_INFO:%(id)s|%(webpage_url)s|%(extractor_key)s',
            url,
        ]

        result = run_cli_process(
            command + cli_args,
            on_line=on_cli_line,
            is_cancelled=cancelled,
        )
        if result.cancelled or cancelled():
            return DownloadResult(False, "ダウンロードがキャンセルされました。", cancelled=True, file_path=file_path)
        if result.timed_out:
            raise YtDlpCliError("ダウンロードがタイムアウトしました。")
        if result.returncode != 0:
            detail = (result.stderr_text or "").strip()
            if not detail:
                # stdout側に混ざったエラーメッセージ末尾を使う
                tail_lines = [ln.strip() for ln in result.stdout_lines
                              if ln.strip() and not ln.strip().startswith("YTDLP_")]
                detail = "\n".join(tail_lines[-10:])
            raise YtDlpCliError(detail or f"yt-dlp がエラーコード {result.returncode} で終了しました。")

        info: Dict[str, Any] = dict(collected_info)
        if finished_files:
            info['filepath'] = finished_files[-1]

        video_id = info.get('id') or None
        webpage_url = info.get('webpage_url') or url
        file_path = _resolve_downloaded_file(info, finished_files, output_dir, ext, mode)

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
        if not file_path:
            return DownloadResult(
                False,
                "エラーが発生しました:\nダウンロードは終了しましたが、出力ファイルを特定できませんでした。",
                file_path=None,
            )
        return DownloadResult(True, "ダウンロードが完了しました。", file_path=file_path)

    except YtDlpCancelled:
        return DownloadResult(False, "ダウンロードがキャンセルされました。", cancelled=True, file_path=file_path)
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
