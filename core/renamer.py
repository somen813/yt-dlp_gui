import os
import re
import sys
import json
import logging
import subprocess
from typing import Optional, Dict, Any, Tuple
import yt_dlp

logger = logging.getLogger(__name__)

# OSでファイル名として使用できない文字の置換用テーブル
INVALID_FILENAME_CHARS = r'[\\/:*?"<>|]'

def sanitize_filename(filename: str, replace_char: str = "_") -> str:
    """OSで不正な文字を置換し、安全なファイル名にする"""
    sanitized = re.sub(INVALID_FILENAME_CHARS, replace_char, filename)
    # 前後の空白やドットを削除
    return sanitized.strip(" .")


def build_accept_language_header(lang_code: Optional[str]) -> str:
    """言語コードに基づいて適切な Accept-Language ヘッダー文字列を生成する"""
    if not lang_code or not lang_code.strip():
        return "ja,en-US;q=0.8,en;q=0.7"
    lang = lang_code.strip()
    if lang == "ja":
        return "ja,en-US;q=0.8,en;q=0.7"
    elif lang == "en":
        return "en-US,en;q=0.9,ja;q=0.8"
    elif lang in ("zh-TW", "zh-HK"):
        return f"{lang},zh;q=0.9,en;q=0.8,ja;q=0.7"
    elif lang == "zh-CN":
        return "zh-CN,zh;q=0.9,en;q=0.8,ja;q=0.7"
    elif lang == "ko":
        return "ko-KR,ko;q=0.9,en;q=0.8,ja;q=0.7"
    else:
        return f"{lang},en-US;q=0.8,en;q=0.7,ja;q=0.6"


def detect_site_from_url_or_id(url_or_id: str) -> Tuple[str, str]:
    """
    URL または ID 文字列から、サイト種別（'youtube', 'niconico', 'bilibili', 'general'）と
    正規化された解析用 URL を判定して返す。
    """
    s = url_or_id.strip()
    # URL 形式の場合
    if s.startswith("http://") or s.startswith("https://"):
        if re.search(r'(?:youtube\.com|youtu\.be)', s, re.IGNORECASE):
            return 'youtube', s
        elif re.search(r'(?:nicovideo\.jp|nico\.ms)', s, re.IGNORECASE):
            return 'niconico', s
        elif re.search(r'bilibili\.com', s, re.IGNORECASE):
            return 'bilibili', s
        else:
            return 'general', s

    # ID 形式の場合
    if re.match(r'^(?:sm|so|nm)\d+$', s, re.IGNORECASE):
        return 'niconico', f"https://www.nicovideo.jp/watch/{s}"
    elif re.match(r'^BV[a-zA-Z0-9]+$', s, re.IGNORECASE) or re.match(r'^av\d+$', s, re.IGNORECASE):
        return 'bilibili', f"https://www.bilibili.com/video/{s}"
    elif re.match(r'^[a-zA-Z0-9_-]{11}$', s):
        return 'youtube', f"https://www.youtube.com/watch?v={s}"
    
    # 不明な場合は YouTube URL またはそのまま検索を試みる
    return 'general', s


class FileRenamer:
    """ダウンロード済み動画/音声ファイルのファイルID検出、言語指定タイトル取得、リネームを行うクラス"""

    @staticmethod
    def extract_source_info(file_path: str, bin_dir: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
        """
        ファイルパスから (ファイルID, 元動画URL) のタプルを抽出する。
        メタデータ (purl, comment, description 等) およびファイル名を解析する。
        """
        file_id, url = FileRenamer._extract_info_from_metadata(file_path, bin_dir)
        if not file_id:
            filename = os.path.basename(file_path)
            base_name, _ = os.path.splitext(filename)
            base_name = base_name.strip()
            # [ID] パターンを検索 (YouTube 11桁, ニコニコ sm/so, Bilibili BV)
            m = re.search(r'\[([a-zA-Z0-9_-]{8,16}|(?:sm|so|nm)\d+|BV[a-zA-Z0-9]+)\]$', base_name)
            if m:
                file_id = m.group(1)
        return file_id, url

    @staticmethod
    def extract_file_id(file_path: str, bin_dir: Optional[str] = None) -> Optional[str]:
        """
        ファイルパスからファイルID（YouTube動画ID等）を抽出する（後方互換性用）。
        """
        file_id, _ = FileRenamer.extract_source_info(file_path, bin_dir)
        return file_id

    @staticmethod
    def _extract_info_from_metadata(file_path: str, bin_dir: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
        """ffprobe または ffmpeg を使ってメタデータからファイルIDおよび元URLを抽出"""
        bin_path = bin_dir or os.path.join(os.getcwd(), "bin")
        ffprobe_bin = os.path.join(bin_path, "ffprobe.exe") if sys.platform == "win32" else os.path.join(bin_path, "ffprobe")
        ffmpeg_bin = os.path.join(bin_path, "ffmpeg.exe") if sys.platform == "win32" else os.path.join(bin_path, "ffmpeg")

        probe_cmd = ffprobe_bin if os.path.exists(ffprobe_bin) else "ffprobe"

        detected_id: Optional[str] = None
        detected_url: Optional[str] = None

        try:
            cmd = [
                probe_cmd,
                "-v", "quiet",
                "-print_format", "json",
                "-show_format",
                "-show_streams",
                file_path
            ]
            result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='ignore')
            if result.returncode == 0 and result.stdout:
                data = json.loads(result.stdout)
                tags = data.get("format", {}).get("tags", {})

                # URL を含むタグの検索
                for key in ('purl', 'PURL', 'comment', 'COMMENT', 'description', 'DESCRIPTION', 'synopsis'):
                    val = tags.get(key)
                    if val and isinstance(val, str):
                        m_http = re.search(r'(https?://[^\s|]+)', val)
                        if m_http and not detected_url:
                            detected_url = m_http.group(1)

                        m_yt = re.search(r'yt_id[:=]([a-zA-Z0-9_-]{11})', val, re.IGNORECASE)
                        if m_yt and not detected_id:
                            detected_id = m_yt.group(1)

                tag_values = []
                for k, v in tags.items():
                    if isinstance(v, str):
                        tag_values.append(f"{k}:{v}")
                tag_str = " ".join(tag_values)

                if not detected_id:
                    yt_id_match = re.search(r'yt_id[:=]([a-zA-Z0-9_-]{11})', tag_str, re.IGNORECASE)
                    if yt_id_match:
                        detected_id = yt_id_match.group(1)

                if not detected_id:
                    url_match = re.search(r'(?:watch\?v=|youtu\.be/)([a-zA-Z0-9_-]{11})', tag_str)
                    if url_match:
                        detected_id = url_match.group(1)

                return detected_id, detected_url
        except Exception as e:
            logger.debug(f"ffprobe metadata extraction failed: {e}")

        # フォールバック: ffmpeg -i の標準エラー出力からタグ読み取り
        exec_ffmpeg = ffmpeg_bin if os.path.exists(ffmpeg_bin) else "ffmpeg"
        try:
            cmd = [exec_ffmpeg, "-i", file_path]
            result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='ignore')
            output = result.stderr or ""
            
            m_http = re.search(r'(https?://[^\s|\n\r]+)', output)
            if m_http and not detected_url:
                detected_url = m_http.group(1)

            yt_id_match = re.search(r'yt_id[:=]([a-zA-Z0-9_-]{11})', output, re.IGNORECASE)
            if yt_id_match:
                detected_id = yt_id_match.group(1)
            else:
                url_match = re.search(r'(?:watch\?v=|youtu\.be/)([a-zA-Z0-9_-]{11})', output)
                if url_match:
                    detected_id = url_match.group(1)
        except Exception as e:
            logger.debug(f"ffmpeg metadata extraction failed: {e}")

        return detected_id, detected_url

    @staticmethod
    def fetch_youtube_localized_title(video_id: str, lang_code: str) -> Optional[str]:
        """YouTube Web ページ上の ytInitialData から指定言語の公式ローカライズタイトルを取得"""
        import urllib.request
        url = f"https://www.youtube.com/watch?v={video_id}"
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept-Language': build_accept_language_header(lang_code),
            'Cookie': f'PREF=hl={lang_code};'
        }
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as resp:
                html = resp.read().decode('utf-8', errors='ignore')
                
            m = re.search(r'var ytInitialData = ({.*?});</script>', html)
            if m:
                data = json.loads(m.group(1))
                results = data.get('contents', {}).get('twoColumnWatchNextResults', {}).get('results', {}).get('results', {}).get('contents', [])
                for c in results:
                    if 'videoPrimaryInfoRenderer' in c:
                        runs = c['videoPrimaryInfoRenderer'].get('title', {}).get('runs', [])
                        if runs and 'text' in runs[0]:
                            return runs[0]['text'].strip()
        except Exception as e:
            logger.debug(f"Localized title fetch failed for YouTube {video_id}: {e}")
        return None

    @staticmethod
    def fetch_title_for_id(
        file_id: str,
        lang: Optional[str] = None,
        bin_dir: Optional[str] = None,
        source_url: Optional[str] = None,
        cookie_opts: Optional[Dict[str, Any]] = None
    ) -> Optional[str]:
        """
        ファイルIDまたは元URLから、指定された言語で最新の動画タイトルを取得する。
        YouTube以外のサイトではYouTube専用スクレイピングを実行せず、サイトに適したヘッダーで取得する。
        """
        target_str = source_url if (source_url and source_url.strip()) else file_id
        site_type, target_url = detect_site_from_url_or_id(target_str)

        # 1. YouTube かつ言語指定がある場合のみ、YouTube ローカライズタイトル取得を試みる
        if site_type == 'youtube' and lang and lang.strip():
            # video_id の抽出
            yt_m = re.search(r'(?:v=|youtu\.be/|watch\?v=|^)([a-zA-Z0-9_-]{11})(?:&|$)', target_str)
            yt_id = yt_m.group(1) if yt_m else file_id
            if len(yt_id) == 11:
                loc_title = FileRenamer.fetch_youtube_localized_title(yt_id, lang.strip())
                if loc_title:
                    return loc_title

        # 2. yt-dlp による汎用メタデータ取得
        ydl_opts: Dict[str, Any] = {
            'quiet': True,
            'no_warnings': True,
            'skip_download': True,
            'extract_flat': False,
        }

        # Cookie オプションの適用
        if cookie_opts:
            ydl_opts.update(cookie_opts)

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

        if bin_dir:
            ffmpeg_bin = os.path.join(bin_dir, "ffmpeg.exe") if sys.platform == "win32" else os.path.join(bin_dir, "ffmpeg")
            if os.path.exists(ffmpeg_bin):
                ydl_opts['ffmpeg_location'] = bin_dir

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(target_url, download=False)
                if info:
                    # 言語付きタイトルやalt_title等の多言語候補を検査
                    if 'title' in info and info['title']:
                        return info['title']
                    elif 'alt_title' in info and info['alt_title']:
                        return info['alt_title']
        except Exception as e:
            from core.cookie_helper import clean_ansi_codes
            logger.error(f"Failed to fetch title for {target_url} (Site: {site_type}): {clean_ansi_codes(str(e))}")

        return None

    @staticmethod
    def rename_file(
        file_path: str,
        new_title: str,
        file_id: Optional[str] = None,
        bin_dir: Optional[str] = None,
        source_url: Optional[str] = None
    ) -> Tuple[bool, str, str]:
        """
        ファイルを新しいタイトルにリネームし、ファイル名およびメタデータを更新する。
        戻り値: (成功フラグ, 新しいファイルパス, メッセージ)
        """
        if not os.path.exists(file_path):
            return False, file_path, "指定されたファイルが存在しません。"

        directory, old_filename = os.path.split(file_path)
        base_name, ext = os.path.splitext(old_filename)

        clean_title = sanitize_filename(new_title)
        if not clean_title:
            clean_title = "Untitled"

        if file_id and file_id.strip() and file_id != "不明":
            clean_id = file_id.strip()
            new_filename = f"{clean_title} [{clean_id}]{ext}"
        else:
            clean_id = None
            new_filename = f"{clean_title}{ext}"
        new_file_path = os.path.join(directory, new_filename)

        # URLの決定
        url = source_url
        if not url and clean_id:
            _, url = detect_site_from_url_or_id(clean_id)

        # 同一ファイル名の場合はパス
        if os.path.abspath(file_path) == os.path.abspath(new_file_path):
            # メタデータのみ更新
            FileRenamer.write_metadata_to_file(new_file_path, file_id=clean_id, url=url, title=clean_title, bin_dir=bin_dir)
            return True, new_file_path, "変更なし (既に同じファイル名です。メタデータを更新しました)。"

        # ファイル移動 (リネーム)
        try:
            # 既存の同名ファイルがある場合の重複回避
            counter = 1
            target_path = new_file_path
            while os.path.exists(target_path) and os.path.abspath(target_path) != os.path.abspath(file_path):
                id_part = f" [{clean_id}]" if clean_id else ""
                new_filename = f"{clean_title} ({counter}){id_part}{ext}"
                target_path = os.path.join(directory, new_filename)
                counter += 1

            os.rename(file_path, target_path)
            
            # メタデータタイトルの更新 (FFmpeg が使える場合)
            FileRenamer.write_metadata_to_file(target_path, file_id=clean_id, url=url, title=clean_title, bin_dir=bin_dir)

            return True, target_path, f"リネーム成功: {os.path.basename(target_path)}"
        except Exception as e:
            logger.error(f"Rename failed for {file_path}: {e}")
            return False, file_path, f"リネーム失敗: {e}"

    @staticmethod
    def write_metadata_to_file(
        file_path: str,
        file_id: Optional[str] = None,
        url: Optional[str] = None,
        title: Optional[str] = None,
        bin_dir: Optional[str] = None
    ) -> bool:
        """
        FFmpeg を使ってファイルのメタデータ (comment, purl, title) に ID と元 URL を追記・埋め込む
        """
        if not os.path.exists(file_path):
            return False

        bin_path = bin_dir or os.path.join(os.getcwd(), "bin")
        ffmpeg_bin = os.path.join(bin_path, "ffmpeg.exe") if sys.platform == "win32" else os.path.join(bin_path, "ffmpeg")
        exec_ffmpeg = ffmpeg_bin if os.path.exists(ffmpeg_bin) else "ffmpeg"

        directory, filename = os.path.split(file_path)
        temp_file = os.path.join(directory, f"_temp_meta_{filename}")

        cmd = [exec_ffmpeg, "-y", "-i", file_path, "-c", "copy"]

        if title:
            cmd.extend(["-metadata", f"title={title}"])

        comment_val = f"yt_id:{file_id}" if file_id else ""
        if url:
            if comment_val:
                comment_val += f" | {url}"
            else:
                comment_val = url
            cmd.extend(["-metadata", f"purl={url}"])
            cmd.extend(["-metadata", f"description={url}"])

        if comment_val:
            cmd.extend(["-metadata", f"comment={comment_val}"])

        cmd.append(temp_file)

        try:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if res.returncode == 0 and os.path.exists(temp_file) and os.path.getsize(temp_file) > 0:
                os.remove(file_path)
                os.rename(temp_file, file_path)
                return True
        except Exception as e:
            logger.debug(f"Metadata write failed: {e}")

        if os.path.exists(temp_file):
            try:
                os.remove(temp_file)
            except Exception:
                pass

        return False
