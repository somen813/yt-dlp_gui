import os
import re
import sys
import json
import logging
import subprocess
from typing import Optional, Dict, Any, Tuple, List
from core.paths import BIN_DIR
from core.ytdlp_cli import dump_json, common_extract_args

logger = logging.getLogger(__name__)

# OSでファイル名として使用できない文字の置換用テーブル
INVALID_FILENAME_CHARS = r'[\\/:*?"<>|]'
# メタデータに埋め込まれたファイルIDとして許容する文字列（サイト非依存）
VALID_MEDIA_ID_PATTERN = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
YT_ID_TAG_PATTERN = re.compile(r'yt_id[:=]\s*([^\s|,;"\']+)', re.IGNORECASE)
# ファイル名末尾の [ID] として許容するサイト別パターン（汎用 [a-zA-Z0-9_-]{8,16} は使わない）
FILENAME_ID_SUFFIX_RE = re.compile(
    r'\[([A-Za-z0-9_-]{11}|(?:sm|so|nm)\d+|BV[A-Za-z0-9]{10}|av\d+)\]$',
    re.IGNORECASE
)
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
# ローカライズタイトル取得のインメモリキャッシュ: (video_id, lang) -> title
_LOCALIZED_TITLE_CACHE: Dict[Tuple[str, str], str] = {}


def sanitize_filename(filename: str, replace_char: str = "_", max_length: int = 200) -> str:
    """OSで不正な文字・制御文字を除去し、安全で長さ制限内のファイル名にする"""
    if filename is None:
        return ""
    sanitized = re.sub(r'[\x00-\x1f\x7f]', '', str(filename))
    sanitized = re.sub(INVALID_FILENAME_CHARS, replace_char, sanitized)
    # 前後の空白やドットを削除
    sanitized = sanitized.strip(" .")
    if not sanitized:
        return ""
    # Windows 予約名（CON, PRN, AUX, NUL, COM1-9, LPT1-9）を回避
    stem = sanitized.split('.', 1)[0].strip().upper()
    if stem in WINDOWS_RESERVED_NAMES:
        sanitized = f"_{sanitized}"
    if max_length and len(sanitized) > max_length:
        sanitized = sanitized[:max_length].rstrip(" .")
    return sanitized


def is_valid_media_id(candidate: Optional[str]) -> bool:
    """ファイルIDとして妥当な文字列か判定する"""
    if not candidate:
        return False
    cand = candidate.strip()
    if not cand or cand.lower().startswith("http"):
        return False
    return bool(VALID_MEDIA_ID_PATTERN.match(cand))


def extract_media_id_from_url(url: Optional[str]) -> Optional[str]:
    """URL からサイト別の動画ID（YouTube / ニコニコ / Bilibili）を抽出する"""
    if not url:
        return None
    s = url.strip()
    # YouTube
    m = re.search(r'(?:[?&]v=|youtu\.be/|youtube\.com/(?:shorts|embed|live)/)([A-Za-z0-9_-]{11})(?:[&?/#]|$)', s)
    if m:
        return m.group(1)
    # ニコニコ動画
    m = re.search(r'(?:nicovideo\.jp/watch/|nico\.ms/)((?:sm|so|nm)\d+)', s, re.IGNORECASE)
    if m:
        return m.group(1)
    # Bilibili
    m = re.search(r'bilibili\.com/video/(BV[A-Za-z0-9]{10}|av\d+)', s, re.IGNORECASE)
    if m:
        return m.group(1)
    return None


def parse_media_info_from_tags(tags: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """
    ffprobe の format.tags（または同等の辞書）から (ファイルID, 元URL) を抽出する。
    サイトを問わず yt_id タグを読み取り、ID が無ければ URL から補完する。
    """
    detected_id: Optional[str] = None
    detected_url: Optional[str] = None

    lower_tags: Dict[str, Any] = {}
    for k, v in (tags or {}).items():
        if isinstance(k, str):
            lower_tags[k.lower()] = v

    for key in ('purl', 'comment', 'description', 'synopsis'):
        val = lower_tags.get(key)
        if val and isinstance(val, str):
            if not detected_url:
                m_http = re.search(r'(https?://[^\s|]+)', val)
                if m_http:
                    detected_url = m_http.group(1).rstrip('.,;)')
            if not detected_id:
                m_yt = YT_ID_TAG_PATTERN.search(val)
                if m_yt and is_valid_media_id(m_yt.group(1)):
                    detected_id = m_yt.group(1).strip()

    if not detected_id:
        for val in lower_tags.values():
            if isinstance(val, str):
                m_yt = YT_ID_TAG_PATTERN.search(val)
                if m_yt and is_valid_media_id(m_yt.group(1)):
                    detected_id = m_yt.group(1).strip()
                    break

    if not detected_id and detected_url:
        detected_id = extract_media_id_from_url(detected_url)

    return detected_id, detected_url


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
            # [ID] パターンを検索 (YouTube 11桁, ニコニコ sm/so/nm, Bilibili BV/av)
            m = FILENAME_ID_SUFFIX_RE.search(base_name)
            if m and is_valid_media_id(m.group(1)):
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
        bin_path = bin_dir or str(BIN_DIR)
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
                file_path
            ]
            kwargs: Dict[str, Any] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "ignore",
                "timeout": 10,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            result = subprocess.run(cmd, **kwargs)
            if result.returncode == 0 and result.stdout:
                data = json.loads(result.stdout)
                tags = data.get("format", {}).get("tags", {})
                detected_id, detected_url = parse_media_info_from_tags(tags)
                if detected_id or detected_url:
                    return detected_id, detected_url
        except Exception as e:
            logger.debug(f"ffprobe metadata extraction failed: {e}")

        # フォールバック: ffmpeg -i の標準エラー出力からタグ読み取り
        exec_ffmpeg = ffmpeg_bin if os.path.exists(ffmpeg_bin) else "ffmpeg"
        try:
            cmd = [exec_ffmpeg, "-i", file_path]
            kwargs = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "ignore",
                "timeout": 10,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            result = subprocess.run(cmd, **kwargs)
            output = result.stderr or ""

            detected_id, detected_url = parse_media_info_from_tags({'comment': output})
            if not detected_id:
                m_http = re.search(r'(https?://[^\s|\n\r]+)', output)
                if m_http:
                    detected_url = m_http.group(1)
                    detected_id = extract_media_id_from_url(detected_url)
        except Exception as e:
            logger.debug(f"ffmpeg metadata extraction failed: {e}")

        return detected_id, detected_url

    @staticmethod
    def _extract_yt_initial_data(html: str) -> Optional[Dict[str, Any]]:
        """YouTube HTML から ytInitialData の JSON オブジェクトを安全に抽出する"""
        if not html:
            return None
        decoder = json.JSONDecoder()
        markers = (
            "var ytInitialData = ",
            'window["ytInitialData"] = ',
            "window['ytInitialData'] = ",
        )
        for marker in markers:
            idx = html.find(marker)
            if idx < 0:
                continue
            start = idx + len(marker)
            while start < len(html) and html[start].isspace():
                start += 1
            try:
                data, _ = decoder.raw_decode(html, start)
                if isinstance(data, dict):
                    return data
            except Exception:
                continue
        return None

    @staticmethod
    def _cookie_header_from_opts(cookie_opts: Optional[Dict[str, Any]]) -> str:
        """Cookieファイル(cookiefile)から YouTube 用 Cookie ヘッダーを生成する（ブラウザ直読みは非対応）"""
        if not cookie_opts:
            return ""
        path = cookie_opts.get("cookiefile")
        if not path or not os.path.isfile(path):
            return ""
        pairs: List[str] = []
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split("\t")
                    if len(parts) >= 7:
                        domain, name, value = parts[0].lower(), parts[5], parts[6]
                        if "youtube.com" in domain and name and value:
                            pairs.append(f"{name}={value}")
        except Exception as e:
            logger.debug(f"Cookieファイル読み込み失敗: {e}")
        return "; ".join(pairs)

    @staticmethod
    def fetch_youtube_localized_title(
        video_id: str,
        lang_code: str,
        cookie_opts: Optional[Dict[str, Any]] = None
    ) -> Optional[str]:
        """YouTube Web ページ上の ytInitialData から指定言語の公式ローカライズタイトルを取得"""
        import urllib.request
        cache_key = (str(video_id), str(lang_code))
        if cache_key in _LOCALIZED_TITLE_CACHE:
            return _LOCALIZED_TITLE_CACHE[cache_key]

        url = f"https://www.youtube.com/watch?v={video_id}"
        cookie_header = f"PREF=hl={lang_code};"
        file_cookie = FileRenamer._cookie_header_from_opts(cookie_opts)
        if file_cookie:
            cookie_header = f"{cookie_header} {file_cookie}"
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept-Language': build_accept_language_header(lang_code),
            'Cookie': cookie_header,
        }
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as resp:
                html = resp.read().decode('utf-8', errors='ignore')

            data = FileRenamer._extract_yt_initial_data(html)
            if data:
                results = data.get('contents', {}).get('twoColumnWatchNextResults', {}).get('results', {}).get('results', {}).get('contents', [])
                for c in results:
                    if 'videoPrimaryInfoRenderer' in c:
                        runs = c['videoPrimaryInfoRenderer'].get('title', {}).get('runs', [])
                        if runs and 'text' in runs[0]:
                            title = runs[0]['text'].strip()
                            if title:
                                FileRenamer._cache_localized_title(cache_key, title)
                                return title
        except Exception as e:
            logger.debug(f"Localized title fetch failed for YouTube {video_id}: {e}")
        return None

    @staticmethod
    def _cache_localized_title(cache_key: Tuple[str, str], title: str):
        """ローカライズタイトルのキャッシュを上限付きで保存する"""
        if len(_LOCALIZED_TITLE_CACHE) >= 256 and cache_key not in _LOCALIZED_TITLE_CACHE:
            try:
                _LOCALIZED_TITLE_CACHE.pop(next(iter(_LOCALIZED_TITLE_CACHE)))
            except StopIteration:
                pass
        _LOCALIZED_TITLE_CACHE[cache_key] = title

    @staticmethod
    def fetch_title_for_id(
        file_id: str,
        lang: Optional[str] = None,
        bin_dir: Optional[str] = None,
        source_url: Optional[str] = None,
        cookie_opts: Optional[Dict[str, Any]] = None,
        is_cancelled=None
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
            yt_id = extract_media_id_from_url(target_str) or file_id
            if yt_id and re.fullmatch(r'[A-Za-z0-9_-]{11}', yt_id):
                loc_title = FileRenamer.fetch_youtube_localized_title(yt_id, lang.strip(), cookie_opts=cookie_opts)
                if loc_title:
                    return loc_title

        # 2. yt-dlp CLI による汎用メタデータ取得
        accept_header = None
        if lang and lang.strip():
            accept_header = f"Accept-Language: {build_accept_language_header(lang.strip())}"

        ffmpeg_location = None
        if bin_dir:
            ffmpeg_bin = os.path.join(bin_dir, "ffmpeg.exe") if sys.platform == "win32" else os.path.join(bin_dir, "ffmpeg")
            if os.path.exists(ffmpeg_bin):
                ffmpeg_location = bin_dir

        extra_args = common_extract_args(
            lang=lang,
            site_type=site_type,
            cookie_opts=cookie_opts,
            ffmpeg_location=ffmpeg_location,
            accept_language_header=accept_header,
        )

        try:
            info = dump_json(target_url, extra_args=extra_args, bin_dir=bin_dir, is_cancelled=is_cancelled)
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
    def merge_metadata_tags(
        existing_tags: Optional[Dict[str, Any]],
        file_id: Optional[str] = None,
        url: Optional[str] = None,
        title: Optional[str] = None
    ) -> Dict[str, str]:
        """
        既存タグを保持したまま、必要なメタデータのみを統合したタグ辞書を返す。
        - description: 既存値があれば保持（空の場合のみ URL を設定）
        - comment: 既存文言を維持し、yt_id:<id> と URL が未含なら追記
        - purl: 有効な http(s) URL のときのみ設定
        - title: 明示指定時のみ更新
        """
        merged: Dict[str, str] = {}
        key_lookup: Dict[str, str] = {}
        for k, v in (existing_tags or {}).items():
            if k is None:
                continue
            key = str(k)
            val = "" if v is None else str(v)
            merged[key] = val
            key_lookup[key.lower()] = key

        def get_tag(name: str) -> str:
            actual = key_lookup.get(name.lower())
            return merged.get(actual, "") if actual else ""

        def set_tag(name: str, value: str):
            actual = key_lookup.get(name.lower(), name)
            merged[actual] = value
            key_lookup[name.lower()] = actual

        if title:
            set_tag("title", str(title))

        def _is_http_url(value: Optional[str]) -> bool:
            return bool(value and re.match(r'^https?://', str(value).strip(), re.IGNORECASE))

        fid = str(file_id).strip() if file_id else ""
        if fid and fid.upper() not in ("NA", "N/A") and is_valid_media_id(fid):
            existing_comment = get_tag("comment")
            parts: List[str] = []
            working = existing_comment
            yt_tag = f"yt_id:{fid}"
            if yt_tag.lower() not in working.lower():
                parts.append(yt_tag)
            if _is_http_url(url) and url.strip().lower() not in working.lower() and url.strip().lower() not in " ".join(parts).lower():
                parts.append(url.strip())
            if parts:
                if existing_comment.strip():
                    set_tag("comment", f"{existing_comment} | {' | '.join(parts)}")
                else:
                    set_tag("comment", " | ".join(parts))
        elif _is_http_url(url):
            existing_comment = get_tag("comment")
            clean_url = url.strip()
            if clean_url.lower() not in existing_comment.lower():
                if existing_comment.strip():
                    set_tag("comment", f"{existing_comment} | {clean_url}")
                else:
                    set_tag("comment", clean_url)

        clean_url = (url or "").strip()
        if _is_http_url(clean_url):
            set_tag("purl", clean_url)

            existing_desc = get_tag("description")
            if not existing_desc.strip():
                set_tag("description", clean_url)

        return merged

    @staticmethod
    def _read_metadata_tags(file_path: str, bin_dir: Optional[str] = None) -> Tuple[Dict[str, str], bool]:
        """ffprobe で既存の format.tags を取得する。戻り値: (tags, 読み取り成功フラグ)"""
        bin_path = bin_dir or str(BIN_DIR)
        ffprobe_bin = os.path.join(bin_path, "ffprobe.exe") if sys.platform == "win32" else os.path.join(bin_path, "ffprobe")
        probe_cmd = ffprobe_bin if os.path.exists(ffprobe_bin) else "ffprobe"
        try:
            cmd = [
                probe_cmd,
                "-v", "quiet",
                "-print_format", "json",
                "-show_format",
                file_path
            ]
            kwargs: Dict[str, Any] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": 'utf-8',
                "errors": 'ignore',
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            proc = subprocess.Popen(cmd, **kwargs)
            try:
                stdout, _ = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                return {}, False
            if proc.returncode == 0 and stdout:
                data = json.loads(stdout)
                raw_tags = data.get("format", {}).get("tags", {}) or {}
                return {str(k): "" if v is None else str(v) for k, v in raw_tags.items()}, True
        except Exception as e:
            logger.debug(f"ffprobe tag read failed: {e}")
        return {}, False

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

        # ファイルIDとして妥当なものだけを使用する（URLの表示文字列等は使わない）
        clean_id: Optional[str] = None
        if file_id and str(file_id).strip() and str(file_id).strip() != "不明":
            candidate_id = str(file_id).strip()
            if is_valid_media_id(candidate_id):
                clean_id = candidate_id

        id_part = f" [{clean_id}]" if clean_id else ""
        max_title_len = max(1, 240 - len(ext) - len(id_part))
        clean_title = sanitize_filename(new_title, max_length=max_title_len)
        if not clean_title:
            clean_title = "Untitled"

        new_filename = f"{clean_title}{id_part}{ext}"
        new_file_path = os.path.join(directory, new_filename)

        # URLの決定
        url = source_url
        if not url and clean_id:
            _, url = detect_site_from_url_or_id(clean_id)

        # 同一ファイル名の場合はパス
        if os.path.abspath(file_path) == os.path.abspath(new_file_path):
            meta_ok = FileRenamer.write_metadata_to_file(
                new_file_path, file_id=clean_id, url=url, title=clean_title, bin_dir=bin_dir
            )
            if meta_ok:
                return True, new_file_path, "変更なし (既に同じファイル名です。メタデータを更新しました)。"
            return True, new_file_path, "変更なし (メタデータ更新は失敗しました)。"

        # ファイル移動 (リネーム)
        try:
            # 既存の同名ファイルがある場合の重複回避
            counter = 1
            target_path = new_file_path
            while os.path.exists(target_path) and os.path.abspath(target_path) != os.path.abspath(file_path):
                alt_id_part = f" [{clean_id}]" if clean_id else ""
                alt_title = sanitize_filename(new_title, max_length=max(1, 240 - len(ext) - len(alt_id_part) - len(f" ({counter})")))
                if not alt_title:
                    alt_title = "Untitled"
                new_filename = f"{alt_title} ({counter}){alt_id_part}{ext}"
                target_path = os.path.join(directory, new_filename)
                counter += 1

            os.rename(file_path, target_path)

            # メタデータタイトルの更新 (FFmpeg が使える場合)
            meta_ok = FileRenamer.write_metadata_to_file(
                target_path, file_id=clean_id, url=url, title=clean_title, bin_dir=bin_dir
            )
            if meta_ok:
                return True, target_path, f"リネーム成功: {os.path.basename(target_path)}"
            return True, target_path, f"リネーム成功 (メタデータ更新は失敗): {os.path.basename(target_path)}"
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
        FFmpeg を使ってファイルのメタデータ (comment, purl, title, description) を
        既存タグを保持しつつ更新する。変更対象が無ければ再エンコードせず成功とする。
        """
        if not os.path.exists(file_path):
            return False

        bin_path = bin_dir or str(BIN_DIR)
        ffmpeg_bin = os.path.join(bin_path, "ffmpeg.exe") if sys.platform == "win32" else os.path.join(bin_path, "ffmpeg")
        exec_ffmpeg = ffmpeg_bin if os.path.exists(ffmpeg_bin) else "ffmpeg"

        existing_tags, read_ok = FileRenamer._read_metadata_tags(file_path, bin_dir=bin_dir)
        merged = FileRenamer.merge_metadata_tags(existing_tags, file_id=file_id, url=url, title=title)

        existing_by_lower = {str(k).lower(): "" if v is None else str(v) for k, v in existing_tags.items()}
        updates: Dict[str, str] = {}
        for managed_key in ("title", "comment", "purl", "description"):
            actual_key = next((k for k in merged if k.lower() == managed_key), None)
            if actual_key is None:
                continue
            value = merged[actual_key]
            # タグ読み取りに失敗した場合、既存 description を確実に破壊しないよう更新しない
            if managed_key == "description" and not read_ok:
                continue
            if read_ok and existing_by_lower.get(managed_key) == value:
                continue
            updates[managed_key] = value

        if not updates:
            return True

        directory, filename = os.path.split(file_path)
        temp_file = os.path.join(directory, f"_temp_meta_{os.getpid()}_{filename}")

        cmd = [exec_ffmpeg, "-y", "-i", file_path, "-c", "copy"]
        for key, value in updates.items():
            cmd.extend(["-metadata", f"{key}={value}"])
        cmd.append(temp_file)

        try:
            run_kwargs: Dict[str, Any] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "timeout": 600,
            }
            if sys.platform == "win32":
                run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            res = subprocess.run(cmd, **run_kwargs)
            if res.returncode == 0 and os.path.exists(temp_file) and os.path.getsize(temp_file) > 0:
                # 同一ディレクトリ内の一時ファイルからアトミックに置換（失敗時も元ファイルを保持）
                os.replace(temp_file, file_path)
                return True
        except subprocess.TimeoutExpired:
            logger.debug(f"Metadata write timed out: {file_path}")
        except Exception as e:
            logger.debug(f"Metadata write failed: {e}")

        if os.path.exists(temp_file):
            try:
                os.remove(temp_file)
            except Exception:
                pass

        return False
