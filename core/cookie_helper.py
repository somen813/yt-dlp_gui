import os
import re
import logging
from typing import Dict, Any, Optional, Tuple
import yt_dlp

logger = logging.getLogger(__name__)

# ANSI エスケープシーケンス除去用正規表現
ANSI_ESCAPE_RE = re.compile(r'\x1b\[[0-9;]*[a-zA-Z]|\[[0-9;]+m')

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
    
    # YouTube Bot検知 (Sign in to confirm you're not a bot)
    lower_msg = cleaned.lower()
    if "sign in to confirm you’re not a bot" in lower_msg or "sign in to confirm you're not a bot" in lower_msg:
        advice = (
            "\n\n【解決策のご案内】\n"
            "YouTube側のBotアクセス判定（認証要求）が発生しました。\n"
            "画面上部『共通設定』の『Cookie設定』から、ログイン済みブラウザ\n"
            "（Chrome/Edge/Firefox等）またはエクスポートしたCookieファイル(.txt)\n"
            "を指定することで解決できます。"
        )
        return cleaned + advice
        
    return cleaned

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

def test_youtube_connection(cookie_opts: Dict[str, Any], test_url: str = "https://www.youtube.com/watch?v=xl6b644XzKM") -> Tuple[bool, str]:
    """
    指定された Cookie オプションを用いて YouTube への疎通・情報取得をテストする。
    戻り値: (成功フラグ, メッセージ)
    """
    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'skip_download': True,
        'extract_flat': True,
    }
    ydl_opts.update(cookie_opts)
    
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(test_url, download=False)
            if info:
                title = info.get('title', '取得成功')
                return True, f"接続・認証に成功しました！\n動画タイトル: {title}"
            return False, "動画情報の取得に失敗しました。"
    except Exception as e:
        err = clean_ansi_codes(str(e))
        return False, f"接続テスト失敗:\n{err}"
