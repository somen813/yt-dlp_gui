import os
import re
import logging
from typing import Dict, Any, Optional, Tuple

logger = logging.getLogger(__name__)

# ANSI エスケープシーケンス除去用正規表現
ANSI_ESCAPE_RE = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]|\x1b\([A-Za-z]|\x1b[@-_]|\[[0-9;]+m')

YOUTUBE_TEST_VIDEO_URL = "https://www.youtube.com/watch?v=xl6b644XzKM"


def clean_ansi_codes(text: str) -> str:
    """テキストからANSIエスケープシーケンスやカラーコード（例: [0;31m）を除去する"""
    if not text:
        return ""
    # エスケープ文字 \x1b だけでなく、生で出力された [0;31m 等のパターンも除去
    cleaned = ANSI_ESCAPE_RE.sub('', text)
    # [0;31m などのプレフィックス残存に対応
    cleaned = re.sub(r'\[\d+;\d+m', '', cleaned)
    cleaned = re.sub(r'\[0m', '', cleaned)
    return cleaned.strip()


def format_friendly_error(err_msg: str) -> str:
    """エラーメッセージを整形し、Bot判定などの既知エラーに対して対処法を付記する"""
    cleaned = clean_ansi_codes(err_msg)
    lower_msg = cleaned.lower()

    # YouTube Bot検知 (Sign in to confirm you're not a bot)
    if "sign in to confirm you’re not a bot" in lower_msg or "sign in to confirm you're not a bot" in lower_msg:
        advice = (
            "\n\n【解決策のご案内】\n"
            "YouTube側のBotアクセス判定（認証要求）が発生しました。\n"
            "画面上部『共通設定』の『Cookie設定』から、ログイン済みブラウザ\n"
            "（Chrome/Edge/Firefox等）またはエクスポートしたCookieファイル(.txt)\n"
            "を指定することで解決できます。"
        )
        return cleaned + advice

    # HTTP 429 / 403 などのアクセス制限
    if "429" in lower_msg or "too many requests" in lower_msg:
        return cleaned + "\n\n【ヒント】アクセスが集中しています。しばらく時間をおいて再試行してください。"
    if "403" in lower_msg or "forbidden" in lower_msg:
        return cleaned + "\n\n【ヒント】アクセスが拒否されました。Cookie設定やURLが有効か確認してください。"

    # ネットワーク系
    if any(k in lower_msg for k in ("timed out", "timeout", "connection", "network is unreachable", "getaddrinfo")):
        return cleaned + "\n\n【ヒント】ネットワーク接続を確認し、しばらくしてから再試行してください。"

    # ffmpeg 不在
    if "ffmpeg" in lower_msg and any(k in lower_msg for k in ("not found", "not installed", "no such file", "please install")):
        return cleaned + "\n\n【ヒント】ffmpeg / ffprobe が見つかりません。設定の『バイナリ管理』から自動取得してください。"

    return cleaned


def validate_cookie_settings(settings: Optional[Dict[str, Any]]) -> Optional[str]:
    """Cookie設定の妥当性を検証し、問題があれば警告メッセージを返す（正常時 None）"""
    if not settings:
        return None
    mode = settings.get("cookie_mode", "none")
    if mode == "file":
        path = (settings.get("cookie_file_path") or "").strip()
        if not path:
            return "Cookieファイルモードが選択されていますが、ファイルパスが指定されていません。"
        if not os.path.isfile(path):
            return f"指定されたCookieファイルが見つかりません:\n{path}"
    elif mode == "browser":
        browser = (settings.get("cookie_browser") or "").strip()
        if not browser:
            return "Cookie取得元のブラウザが指定されていません。"
    return None

def get_cookie_ydl_opts(settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    settings 辞書から yt-dlp に渡す Cookie 関連オプションを生成する。
    
    対応モード:
    - none: Cookieを使用しない
    - browser: 指定したブラウザからCookieを自動取得
    - file: 指定した cookies.txt ファイルを使用
    """
    if not settings:
        return {}
        
    mode = settings.get("cookie_mode", "none")
    opts: Dict[str, Any] = {}
    
    if mode == "browser":
        browser_name = settings.get("cookie_browser", "chrome").lower()
        if browser_name:
            # yt-dlp の cookiesfrombrowser: (browser, profile, keyring, container)
            opts['cookiesfrombrowser'] = (browser_name, None, None, None)
    elif mode == "file":
        cookie_path = settings.get("cookie_file_path", "")
        if cookie_path and os.path.isfile(cookie_path):
            opts['cookiefile'] = cookie_path
            
    return opts

def test_youtube_connection(cookie_opts: Dict[str, Any], test_url: str = YOUTUBE_TEST_VIDEO_URL, is_cancelled=None) -> Tuple[bool, str]:
    """
    指定された Cookie オプションを用いて YouTube への疎通・情報取得をテストする。
    戻り値: (成功フラグ, メッセージ)
    """
    from core.ytdlp_cli import dump_json, cookie_opts_to_args, YtDlpCancelled

    extra_args = cookie_opts_to_args(cookie_opts) + ["--flat-playlist"]
    try:
        info = dump_json(test_url, extra_args=extra_args, timeout=60, is_cancelled=is_cancelled)
        if info:
            title = info.get('title', '取得成功')
            return True, f"接続・認証に成功しました！\n動画タイトル: {title}"
        return False, "動画情報の取得に失敗しました。"
    except YtDlpCancelled:
        return False, "接続テストがキャンセルされました。"
    except Exception as e:
        err = clean_ansi_codes(str(e))
        return False, f"接続テスト失敗:\n{err}"
