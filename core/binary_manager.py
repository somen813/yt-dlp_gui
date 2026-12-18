import os
import re
import sys
import json
import time
import shutil
import hashlib
import zipfile
import logging
import platform
import subprocess
import urllib.request
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple, Callable

from core.paths import APP_DIR, BIN_DIR, BACKUP_DIR, TEMP_DIR, get_app_version

logger = logging.getLogger(__name__)

# リリース取得元URL定数
FFMPEG_RELEASES_API = "https://api.github.com/repos/BtbN/FFmpeg-Builds/releases"
YTDLP_RELEASES_API = "https://api.github.com/repos/yt-dlp/yt-dlp/releases"
RELEASE_CACHE_FILE = TEMP_DIR / "release_cache.json"
CACHE_EXPIRY_SECONDS = 3600  # 1時間

INSTALLED_STATE_FILENAME = "installed.json"
BACKUP_METADATA_FILENAME = "backup.json"

FFMPEG_VERSION_RE = re.compile(r'ffmpeg\s+version\s+(\S+)', re.IGNORECASE)
DATE_SEPARATED_RE = re.compile(r'(?<!\d)(20\d{2})[-_./](\d{2})[-_./](\d{2})(?!\d)')
DATE_COMPACT_RE = re.compile(r'(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)')


def extract_ffmpeg_version(version_output: Optional[str]) -> Optional[str]:
    """`ffmpeg -version` の出力先頭行からバージョン文字列のみを抽出する。"""
    if not version_output:
        return None
    for line in str(version_output).splitlines():
        m = FFMPEG_VERSION_RE.search(line)
        if m:
            token = m.group(1).strip()
            if token:
                return token
    return None


def _extract_date_token(value: Optional[str]) -> Optional[str]:
    """バージョン/タグ文字列から YYYYMMDD 形式の日付部分を抽出する。"""
    if not value:
        return None
    s = str(value)
    for match in DATE_SEPARATED_RE.finditer(s):
        y, mo, d = match.groups()
        if 1 <= int(mo) <= 12 and 1 <= int(d) <= 31:
            return f"{y}{mo}{d}"
    for match in DATE_COMPACT_RE.finditer(s):
        y, mo, d = match.groups()
        if 1 <= int(mo) <= 12 and 1 <= int(d) <= 31:
            return f"{y}{mo}{d}"
    return None


def normalize_binary_version(value: Optional[str]) -> str:
    """比較用にバージョン文字列を正規化する。"""
    return (value or "").strip().lstrip("vV").lower()


def is_update_available(
    current_version: Optional[str],
    latest_tag: Optional[str],
    installed_info: Optional[Dict[str, Any]] = None
) -> bool:
    """現在のバイナリ版と最新リリースタグを比較し、更新が必要かを判定する。"""
    if not latest_tag or not str(latest_tag).strip():
        return False
    tag = str(latest_tag).strip()
    if not current_version or not str(current_version).strip():
        return True

    if installed_info:
        recorded_tag = installed_info.get("release_tag")
        recorded_ver = installed_info.get("version")
        same_tag = bool(recorded_tag) and str(recorded_tag).strip() == tag
        same_ver = (not recorded_ver) or str(recorded_ver).strip() == str(current_version).strip()
        if same_tag and same_ver:
            return False

    cur_date = _extract_date_token(current_version)
    tag_date = _extract_date_token(tag)
    if cur_date and tag_date:
        return tag_date > cur_date

    cur_norm = normalize_binary_version(current_version)
    tag_norm = normalize_binary_version(tag)
    if cur_norm == tag_norm or tag_norm in cur_norm or cur_norm in tag_norm:
        return False
    return True


def _safe_dir_name(value: str, max_length: int = 80) -> str:
    """バックアップフォルダ名として安全な文字列に整形する。"""
    sanitized = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', "_", str(value or "")).strip(" .")
    sanitized = re.sub(r'_+', '_', sanitized)
    if max_length and len(sanitized) > max_length:
        sanitized = sanitized[:max_length].rstrip(" ._")
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    if sanitized.split(".", 1)[0].upper() in reserved:
        sanitized = f"_{sanitized}"
    return sanitized or "unknown"

DEFAULT_HEADERS = {
    "User-Agent": f"YtdlpGUI-BinaryManager/{get_app_version()} (compatible; MSIE 9.0; Windows NT 10.0)"
}


def _run_subprocess_no_window(args: List[str], timeout: int = 10) -> subprocess.CompletedProcess:
    """CREATE_NO_WINDOW でサブプロセスを呼び出す"""
    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout
    }
    if sys.platform == "win32":
        # subprocess.CREATE_NO_WINDOW (0x08000000)
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.run(args, **kwargs)


def _fetch_json_with_cache(url: str, cache_key: str) -> List[Dict[str, Any]]:
    """
    GitHub Releases API を呼び出し、1時間キャッシュする。
    rate limit 等で失敗した場合はキャッシュがあればフォールバック利用する。
    """
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    cache: Dict[str, Any] = {}
    if RELEASE_CACHE_FILE.exists():
        try:
            with open(RELEASE_CACHE_FILE, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except Exception as e:
            logger.warning(f"リリースキャッシュ読み込みエラー: {e}")

    now = time.time()
    cached_entry = cache.get(cache_key)
    if cached_entry:
        cached_time = cached_entry.get("timestamp", 0)
        if (now - cached_time) < CACHE_EXPIRY_SECONDS and "data" in cached_entry:
            return cached_entry["data"]

    req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                cache[cache_key] = {"timestamp": now, "data": data}
                try:
                    with open(RELEASE_CACHE_FILE, "w", encoding="utf-8") as f:
                        json.dump(cache, f, ensure_ascii=False, indent=2)
                except Exception as e:
                    logger.warning(f"リリースキャッシュ保存エラー: {e}")
                return data
    except Exception as e:
        logger.error(f"GitHub Releases API 取得失敗 ({url}): {e}")
        if cached_entry and "data" in cached_entry:
            logger.info("古いキャッシュデータをフォールバックとして使用します")
            return cached_entry["data"]
        # API制限やネットワーク不通時の案内を含めて例外送出
        msg = str(e)
        if "403" in msg:
            raise RuntimeError("GitHub API の呼び出し制限(Rate Limit)に達しました。しばらく待ってから再試行してください。") from e
        raise RuntimeError(f"リリース情報の取得に失敗しました: {e}") from e

    return []


class BinarySpec(ABC):
    """バイナリ仕様（yt-dlp / ffmpeg）の抽象基底クラス"""
    name: str
    files: List[str]

    @abstractmethod
    def current_version(self, target_dir: Optional[Path] = None) -> Optional[str]:
        """現在インストールされているバージョンを取得する。失敗時 None"""
        pass

    @abstractmethod
    def list_remote(self, include_prerelease: bool = False, **kwargs) -> List[Dict[str, Any]]:
        """リモートで利用可能なリリース一覧 [{'tag': str, 'name': str, 'prerelease': bool, 'assets': ...}] を返す"""
        pass

    @abstractmethod
    def get_asset_info(self, release: Dict[str, Any], **kwargs) -> Dict[str, Any]:
        """リリースからダウンロード対象アセット情報 {'name': str, 'url': str, 'checksum_url': Optional[str]} を特定"""
        pass

    @abstractmethod
    def extract(self, download_file: Path, extract_dir: Path) -> List[Path]:
        """ダウンロードしたファイルを展開・配置し、対象バイナリファイルのパスリストを返す"""
        pass

    @abstractmethod
    def verify(self, target_dir: Path) -> Tuple[bool, Optional[str]]:
        """展開後のディレクトリ内バイナリを起動して検証する。戻り値: (成功フラグ, 検出バージョン)"""
        pass


class FfmpegSpec(BinarySpec):
    name = "ffmpeg"
    files = ["ffmpeg.exe", "ffprobe.exe"] if sys.platform == "win32" else ["ffmpeg", "ffprobe"]

    def current_version(self, target_dir: Optional[Path] = None) -> Optional[str]:
        base_dir = target_dir or BIN_DIR
        exe_path = base_dir / self.files[0]
        if not exe_path.exists():
            return None
        try:
            res = _run_subprocess_no_window([str(exe_path), "-version"], timeout=10)
            if res.returncode == 0:
                # 1行目全体ではなく "ffmpeg version <token>" のバージョン部分のみ返す
                version_token = extract_ffmpeg_version(res.stdout)
                if version_token:
                    return version_token
        except Exception as e:
            logger.warning(f"ffmpeg バージョン確認エラー: {e}")
        return None

    def list_remote(self, include_prerelease: bool = False, **kwargs) -> List[Dict[str, Any]]:
        releases = _fetch_json_with_cache(FFMPEG_RELEASES_API, "ffmpeg")
        results = []
        for r in releases:
            if not include_prerelease and r.get("prerelease", False):
                continue
            tag = r.get("tag_name", "").strip()
            if not tag:
                continue
            results.append({
                "tag": tag,
                "name": r.get("name") or tag,
                "prerelease": r.get("prerelease", False),
                "published_at": r.get("published_at", ""),
                "raw": r
            })
        return results

    def get_asset_info(self, release: Dict[str, Any], variant: str = "master-latest-win64-gpl", **kwargs) -> Dict[str, Any]:
        raw = release.get("raw", release)
        assets = raw.get("assets", [])

        # variant パターンで検索。例: ffmpeg-master-latest-win64-gpl.zip or *win64-gpl.zip
        target_suffix = f"{variant}.zip" if not variant.endswith(".zip") else variant
        chosen_asset = None
        sha256_url = None

        for a in assets:
            name = a.get("name", "")
            if name.endswith(target_suffix) or (f"-{variant}" in name and name.endswith(".zip")):
                chosen_asset = a
            elif name.endswith(".sha256") and (f"-{variant}" in name or chosen_asset and chosen_asset["name"] in name):
                sha256_url = a.get("browser_download_url")

        if not chosen_asset:
            # フォールバック: win64-gpl.zip に一致するもの
            for a in assets:
                name = a.get("name", "")
                if "win64-gpl" in name and name.endswith(".zip"):
                    chosen_asset = a
                    break

        if not chosen_asset:
            raise ValueError(f"ffmpeg のアセット (variant: {variant}) が見つかりませんでした。")

        download_url = chosen_asset.get("browser_download_url", "")
        if not download_url.startswith("https://github.com/"):
            raise ValueError(f"不正なダウンロードURLです: {download_url}")

        return {
            "name": chosen_asset.get("name", ""),
            "url": download_url,
            "size": chosen_asset.get("size", 0),
            "checksum_url": sha256_url
        }

    def extract(self, download_file: Path, extract_dir: Path) -> List[Path]:
        """zipファイルからパストラバーサルを防止しつつ ffmpeg.exe と ffprobe.exe のみ固定名で展開"""
        extract_dir.mkdir(parents=True, exist_ok=True)
        extracted_paths = []

        if not zipfile.is_zipfile(download_file):
            raise ValueError("ダウンロードされたファイルが有効な ZIP 形式ではありません。")

        with zipfile.ZipFile(download_file, 'r') as zf:
            namelist = zf.namelist()
            for required_file in self.files:
                matched_member = None
                for member_name in namelist:
                    # パストラバーサルチェック
                    normalized = os.path.normpath(member_name)
                    if normalized.startswith("..") or os.path.isabs(normalized):
                        continue
                    if normalized.endswith(required_file) or os.path.basename(normalized) == required_file:
                        matched_member = member_name
                        break

                if not matched_member:
                    raise ValueError(f"アーカイブ内に必須バイナリ '{required_file}' が見つかりませんでした。")

                dest_file = extract_dir / required_file
                with zf.open(matched_member) as source, open(dest_file, "wb") as target:
                    shutil.copyfileobj(source, target)

                if sys.platform != "win32":
                    dest_file.chmod(0o755)
                extracted_paths.append(dest_file)

        return extracted_paths

    def verify(self, target_dir: Path) -> Tuple[bool, Optional[str]]:
        for req in self.files:
            p = target_dir / req
            if not p.exists():
                return False, None

        ver = self.current_version(target_dir)
        # ffprobe も実行可能か確認
        probe_path = target_dir / self.files[1]
        try:
            res_probe = _run_subprocess_no_window([str(probe_path), "-version"], timeout=10)
            if res_probe.returncode != 0:
                return False, None
        except Exception:
            return False, None

        return (ver is not None, ver)


def yt_dlp_asset_name() -> str:
    """現在のプラットフォーム向け yt-dlp リリースアセット名を返す"""
    machine = (platform.machine() or "").lower()
    if sys.platform == "win32":
        if "arm64" in machine:
            return "yt-dlp_arm64.exe"
        if machine in ("x86", "i386", "i686"):
            return "yt-dlp_x86.exe"
        return "yt-dlp.exe"
    if sys.platform == "darwin":
        return "yt-dlp_macos"
    if "aarch64" in machine or "arm64" in machine:
        return "yt-dlp_linux_aarch64"
    return "yt-dlp_linux"


YTDLP_VERSION_RE = re.compile(r"\d{4}\.\d{1,2}\.\d{1,2}")


class YtDlpSpec(BinarySpec):
    """yt-dlp 単体実行ファイル（GitHub Releases）の仕様"""

    name = "yt-dlp"
    files = ["yt-dlp.exe"] if sys.platform == "win32" else ["yt-dlp"]

    def current_version(self, target_dir: Optional[Path] = None) -> Optional[str]:
        base_dir = target_dir or BIN_DIR
        exe_path = base_dir / self.files[0]
        if exe_path.exists():
            try:
                res = _run_subprocess_no_window([str(exe_path), "--version"], timeout=15)
                if res.returncode == 0:
                    for line in (res.stdout or "").splitlines():
                        m = YTDLP_VERSION_RE.search(line)
                        if m:
                            return m.group(0)
                    text = (res.stdout or "").strip()
                    if text:
                        return text.splitlines()[0].strip()
            except Exception as e:
                logger.warning(f"yt-dlp バージョン確認エラー: {e}")
            return None
        # exe が無い場合は pip 版（ソース実行時のフォールバック）の版を表示する
        if target_dir is None:
            try:
                from importlib import metadata
                return metadata.version("yt-dlp")
            except Exception:
                return None
        return None

    def list_remote(self, include_prerelease: bool = False, **kwargs) -> List[Dict[str, Any]]:
        releases = _fetch_json_with_cache(YTDLP_RELEASES_API, "yt-dlp")
        results = []
        for r in releases:
            if r.get("draft", False):
                continue
            if not include_prerelease and r.get("prerelease", False):
                continue
            tag = r.get("tag_name", "").strip()
            if not tag:
                continue
            results.append({
                "tag": tag,
                "name": r.get("name") or tag,
                "prerelease": r.get("prerelease", False),
                "published_at": r.get("published_at", ""),
                "raw": r
            })
        return results

    def get_asset_info(self, release: Dict[str, Any], variant: str = "", **kwargs) -> Dict[str, Any]:
        raw = release.get("raw", release)
        assets = raw.get("assets", [])
        target_name = yt_dlp_asset_name()
        chosen_asset = None
        sha256_url = None
        for a in assets:
            name = a.get("name", "")
            if name == target_name:
                chosen_asset = a
            elif name == "SHA2-256SUMS":
                sha256_url = a.get("browser_download_url")
        if not chosen_asset:
            raise ValueError(f"yt-dlp のアセット ({target_name}) が見つかりませんでした。")
        download_url = chosen_asset.get("browser_download_url", "")
        if not download_url.startswith("https://github.com/"):
            raise ValueError(f"不正なダウンロードURLです: {download_url}")
        return {
            "name": chosen_asset.get("name", ""),
            "url": download_url,
            "size": chosen_asset.get("size", 0),
            "checksum_url": sha256_url
        }

    def extract(self, download_file: Path, extract_dir: Path) -> List[Path]:
        """単一実行ファイルを配置する（zipアセットの場合も展開対応）"""
        extract_dir.mkdir(parents=True, exist_ok=True)
        dest_file = extract_dir / self.files[0]
        if zipfile.is_zipfile(download_file):
            with zipfile.ZipFile(download_file, 'r') as zf:
                matched = None
                for member_name in zf.namelist():
                    normalized = os.path.normpath(member_name)
                    if normalized.startswith("..") or os.path.isabs(normalized):
                        continue
                    if os.path.basename(normalized) in (self.files[0], yt_dlp_asset_name()):
                        matched = member_name
                        break
                if not matched:
                    raise ValueError("アーカイブ内に yt-dlp 実行ファイルが見つかりませんでした。")
                with zf.open(matched) as source, open(dest_file, "wb") as target:
                    shutil.copyfileobj(source, target)
        else:
            shutil.copy2(download_file, dest_file)
        if sys.platform != "win32":
            dest_file.chmod(0o755)
        return [dest_file]

    def verify(self, target_dir: Path) -> Tuple[bool, Optional[str]]:
        exe_path = target_dir / self.files[0]
        if not exe_path.exists():
            return False, None
        ver = self.current_version(target_dir)
        return (ver is not None, ver)


class BinaryManager:
    """
    外部バイナリ（yt-dlp / ffmpeg / ffprobe）の更新、バックアップ、ロールバック、検証を一括管理するマネージャー。
    """

    def __init__(self):
        self.specs: Dict[str, BinarySpec] = {
            "ffmpeg": FfmpegSpec(),
            "yt-dlp": YtDlpSpec()
        }
        # current_version() の結果キャッシュ（exeの起動コスト対策）
        # キーは (name, base_dir, mtime_ns, size) で、ファイル置換時に自動で無効化される
        self._version_cache: Dict[Tuple[Any, ...], Optional[str]] = {}
        BIN_DIR.mkdir(parents=True, exist_ok=True)
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)

    def has_ffmpeg(self) -> bool:
        """bin/ またはシステム PATH 上に ffmpeg と ffprobe が利用可能か判定する"""
        spec = self.get_spec("ffmpeg")
        if all((BIN_DIR / f).exists() for f in spec.files):
            valid, _ = spec.verify(BIN_DIR)
            if valid:
                return True
        return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

    def has_ytdlp(self) -> bool:
        """bin/yt-dlp(.exe) が利用可能か判定する"""
        spec = self.get_spec("yt-dlp")
        if (BIN_DIR / spec.files[0]).exists():
            return self.current_version("yt-dlp") is not None
        return bool(shutil.which("yt-dlp"))

    def get_spec(self, name: str) -> BinarySpec:
        if name not in self.specs:
            raise ValueError(f"未対応のバイナリ名: {name}")
        return self.specs[name]

    def current_version(self, name: str, target_dir: Optional[Path] = None) -> Optional[str]:
        spec = self.get_spec(name)
        base_dir = target_dir or BIN_DIR
        cache = getattr(self, "_version_cache", None)
        if cache is None:
            cache = self._version_cache = {}
        exe_path = base_dir / spec.files[0]
        cache_key = None
        try:
            st = exe_path.stat()
            cache_key = (name, str(base_dir), st.st_mtime_ns, st.st_size)
        except OSError:
            cache_key = None
        if cache_key is not None and cache_key in cache:
            return cache[cache_key]
        version = spec.current_version(target_dir)
        if cache_key is not None:
            cache[cache_key] = version
        return version

    def list_remote(self, name: str, include_prerelease: bool = False) -> List[Dict[str, Any]]:
        return self.get_spec(name).list_remote(include_prerelease=include_prerelease)

    def _state_dir(self, name: str) -> Path:
        return BACKUP_DIR / name

    def _installed_state_path(self, name: str) -> Path:
        return self._state_dir(name) / INSTALLED_STATE_FILENAME

    def get_installed_info(self, name: str) -> Dict[str, Any]:
        """installed.json に記録された現在のインストール情報を返す。"""
        path = self._installed_state_path(name)
        if not path.exists():
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception as e:
            logger.warning(f"installed.json の読み込みに失敗しました ({path}): {e}")
            return {}

    def _save_installed_info(self, name: str, info: Dict[str, Any]):
        state_dir = self._state_dir(name)
        state_dir.mkdir(parents=True, exist_ok=True)
        path = self._installed_state_path(name)
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(info, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"installed.json の保存に失敗しました ({path}): {e}")

    def is_update_available(
        self,
        name: str,
        latest_tag: Optional[str],
        current_version: Optional[str] = None
    ) -> bool:
        """共通のバージョン比較ロジックで更新可否を判定する。"""
        cur = current_version if current_version is not None else self.current_version(name)
        return is_update_available(cur, latest_tag, self.get_installed_info(name))

    def list_backups(self, name: str) -> List[str]:
        """bin_versions/<name>/ 配下の世代一覧を新しい順で取得する。"""
        backup_base = self._state_dir(name)
        if not backup_base.exists():
            return []
        entries: List[Tuple[float, str]] = []
        for p in backup_base.iterdir():
            if not p.is_dir():
                continue
            created_ts: Optional[float] = None
            meta_path = p / BACKUP_METADATA_FILENAME
            if meta_path.exists():
                try:
                    with open(meta_path, "r", encoding="utf-8") as f:
                        meta = json.load(f)
                    created_at = meta.get("created_at") if isinstance(meta, dict) else None
                    if created_at:
                        created_ts = datetime.fromisoformat(str(created_at)).timestamp()
                except Exception:
                    created_ts = None
            if created_ts is None:
                try:
                    created_ts = p.stat().st_mtime
                except OSError:
                    created_ts = 0.0
            entries.append((created_ts, p.name))
        entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [v for _, v in entries]

    def prune_backups(self, name: str, keep_generations: int = 3):
        """指定世代数を超えたバックアップを削除"""
        keep = max(1, int(keep_generations))
        versions = self.list_backups(name)
        if len(versions) > keep:
            to_remove = versions[keep:]
            for ver in to_remove:
                target_dir = self._state_dir(name) / ver
                try:
                    shutil.rmtree(target_dir, ignore_errors=True)
                    logger.info(f"古いバックアップを削除しました: {target_dir}")
                except Exception as e:
                    logger.warning(f"バックアップ削除失敗 ({target_dir}): {e}")

    def backup_current(self, name: str, release_tag: Optional[str] = None) -> Optional[Path]:
        """
        現行ファイルを bin_versions/<name>/<version>/ にバックアップ。
        バージョン不明時は unknown_<日時> とする。
        同名バックアップが既に存在すればスキップ。
        """
        spec = self.get_spec(name)
        # バイナリが一つも存在しなければバックアップ不要
        has_any = any((BIN_DIR / f).exists() for f in spec.files)
        if not has_any:
            return None

        ver = spec.current_version()
        if not ver:
            ver = f"unknown_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        safe_ver = _safe_dir_name(ver)

        dest_dir = self._state_dir(name) / safe_ver
        if dest_dir.exists():
            return dest_dir

        if not release_tag:
            prev_info = self.get_installed_info(name)
            if prev_info and str(prev_info.get("version", "")).strip() == str(ver).strip():
                release_tag = prev_info.get("release_tag")

        dest_dir.mkdir(parents=True, exist_ok=True)
        copied_files: List[str] = []
        for f in spec.files:
            src = BIN_DIR / f
            if src.exists():
                shutil.copy2(src, dest_dir / f)
                copied_files.append(f)

        # backup.json に作成日時・元バージョン・リリースタグを記録
        try:
            meta = {
                "name": name,
                "version": ver,
                "release_tag": release_tag,
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "files": copied_files,
            }
            with open(dest_dir / BACKUP_METADATA_FILENAME, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"backup.json の保存に失敗しました ({dest_dir}): {e}")

        logger.info(f"{name} の現行版バックアップを作成しました: {dest_dir}")
        return dest_dir

    def _verify_checksum_if_available(self, file_path: Path, checksum_url: Optional[str]):
        """チェックサムファイルが提供されていれば SHA-256 を照合"""
        if not checksum_url:
            return
        try:
            req = urllib.request.Request(checksum_url, headers=DEFAULT_HEADERS)
            with urllib.request.urlopen(req, timeout=15) as resp:
                content = resp.read().decode("utf-8", errors="ignore")
            # SHA256 の計算
            sha256 = hashlib.sha256()
            with open(file_path, "rb") as f:
                while chunk := f.read(65536):
                    sha256.update(chunk)
            digest = sha256.hexdigest().lower()

            target_filename = file_path.name
            matched = False
            for line in content.splitlines():
                if target_filename in line and digest in line.lower():
                    matched = True
                    break
            if not matched and digest in content.lower():
                matched = True

            if not matched:
                raise ValueError(f"チェックサム(SHA-256)の検証に失敗しました。ファイルが破損している可能性があります。")
            logger.info(f"チェックサム照合成功: {target_filename}")
        except Exception as e:
            if "検証に失敗しました" in str(e):
                raise
            logger.warning(f"チェックサム確認をスキップしました (取得失敗: {e})")

    def update(
        self,
        name: str,
        release: Optional[Dict[str, Any]] = None,
        variant: str = "master-latest-win64-gpl",
        include_prerelease: bool = False,
        keep_generations: int = 3,
        progress_cb: Optional[Callable[[int, str], None]] = None,
        is_cancelled: Optional[Callable[[], bool]] = None
    ) -> Tuple[bool, str]:
        """
        更新手順:
        1. 対象リリースを決定 (未指定なら最新)
        2. 現行ファイルをバックアップ
        3. TEMP_DIR にダウンロード
        4. extract (パストラバーサル防止)
        5. 一時領域で verify
        6. os.replace で bin/ を置換
        7. 再度バージョン確認 & prune_backups
        8. 一時領域クリーンアップ
        失敗時はバックアップから復元。
        """
        spec = self.get_spec(name)
        backup_path: Optional[Path] = None
        work_tmp = TEMP_DIR / f"work_{name}_{int(time.time())}"

        try:
            # 1. 対象リリースを決定
            if not release:
                remotes = spec.list_remote(include_prerelease=include_prerelease)
                if not remotes:
                    raise RuntimeError(f"{name} のリリースが見つかりませんでした。")
                release = remotes[0]

            tag = release.get("tag", "最新版")
            if progress_cb:
                progress_cb(5, f"{name} ({tag}) のダウンロード準備中...")

            asset_info = spec.get_asset_info(release, variant=variant)
            download_url = asset_info["url"]
            asset_name = asset_info["name"]

            # 2. 現行ファイルをバックアップ
            backup_path = self.backup_current(name)

            if is_cancelled and is_cancelled():
                raise RuntimeError("処理がキャンセルされました。")

            # 3. TEMP_DIR にダウンロード
            work_tmp.mkdir(parents=True, exist_ok=True)
            download_dest = work_tmp / asset_name

            if progress_cb:
                progress_cb(10, f"{name} をダウンロード中...")

            req = urllib.request.Request(download_url, headers=DEFAULT_HEADERS)
            with urllib.request.urlopen(req, timeout=30) as resp, open(download_dest, "wb") as f_out:
                total_size = int(resp.headers.get("content-length", 0))
                downloaded = 0
                block_size = 65536
                while True:
                    if is_cancelled and is_cancelled():
                        raise RuntimeError("ダウンロードがキャンセルされました。")
                    buf = resp.read(block_size)
                    if not buf:
                        break
                    f_out.write(buf)
                    downloaded += len(buf)
                    if total_size > 0 and progress_cb:
                        pct = 10 + int((downloaded / total_size) * 60)
                        progress_cb(pct, f"ダウンロード中 ({int(downloaded / 1024 / 1024)}MB / {int(total_size / 1024 / 1024)}MB)...")

            # チェックサム照合
            self._verify_checksum_if_available(download_dest, asset_info.get("checksum_url"))

            if is_cancelled and is_cancelled():
                raise RuntimeError("処理がキャンセルされました。")

            if progress_cb:
                progress_cb(75, "ファイルを展開・検証中...")

            # 4. 展開
            extracted_dir = work_tmp / "extracted"
            extracted_files = spec.extract(download_dest, extracted_dir)

            # 5. verify (一時領域で実行してバージョン取得)
            valid, detected_ver = spec.verify(extracted_dir)
            if not valid:
                raise RuntimeError(f"{name} の検証に失敗しました。バイナリが破損しているか起動できません。")

            if is_cancelled and is_cancelled():
                raise RuntimeError("処理がキャンセルされました。")

            if progress_cb:
                progress_cb(85, "バイナリを配置中...")

            # 6. os.replace で bin/ を置換
            BIN_DIR.mkdir(parents=True, exist_ok=True)
            for f in spec.files:
                if is_cancelled and is_cancelled():
                    raise RuntimeError("処理がキャンセルされました。")
                src_file = extracted_dir / f
                if not src_file.exists():
                    raise RuntimeError(f"必須ファイル '{f}' が見つかりません。")
                dest_file = BIN_DIR / f
                # Windows で使用中ロックの場合は PermissionError が発生する
                try:
                    # 既存ファイルがある場合は安全に置き換え
                    if dest_file.exists():
                        # replace は宛先が存在してもアトミックに置換可能
                        os.replace(src_file, dest_file)
                    else:
                        shutil.copy2(src_file, dest_file)
                except PermissionError as pe:
                    raise PermissionError(
                        f"ファイル '{f}' を置換できませんでした。別プロセス（ブラウザ、動画再生プレイヤー、バックグラウンドの yt-dlp/ffmpeg 等）で使用中の可能性があります。\nプロセスを終了して再試行してください。"
                    ) from pe

            # 7. 再度バージョンを確認 & prune_backups
            final_ver = spec.current_version()
            recorded_ver = final_ver or detected_ver or tag
            self._save_installed_info(name, {
                "name": name,
                "version": recorded_ver,
                "release_tag": tag,
                "installed_at": datetime.now().isoformat(timespec="seconds"),
            })
            self.prune_backups(name, keep_generations=keep_generations)

            if progress_cb:
                progress_cb(100, f"{name} の更新が完了しました ({final_ver or tag})。")

            return True, f"{name} を更新しました (バージョン: {final_ver or tag})"

        except Exception as e:
            logger.error(f"{name} の更新中にエラー発生: {e}", exc_info=True)
            # 失敗時はバックアップから復元
            if backup_path and backup_path.exists():
                logger.info(f"バックアップから復元を試みます: {backup_path}")
                try:
                    for f in spec.files:
                        bk_file = backup_path / f
                        if bk_file.exists():
                            shutil.copy2(bk_file, BIN_DIR / f)
                except Exception as restore_err:
                    logger.error(f"復元処理にも失敗しました: {restore_err}")
            raise

        finally:
            # 8. 一時領域を削除
            if work_tmp.exists():
                try:
                    shutil.rmtree(work_tmp, ignore_errors=True)
                except Exception:
                    pass

    def rollback(
        self,
        name: str,
        target_generation: str,
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> Tuple[bool, str]:
        """
        ダウングレード:
        対象世代を一時領域にコピー → verify → 置換。失敗時は直前の版から復元する。
        """
        spec = self.get_spec(name)
        if (
            not target_generation
            or Path(target_generation).name != target_generation
            or target_generation in (".", "..")
        ):
            raise FileNotFoundError(f"不正な世代名です: {target_generation}")
        backup_src = self._state_dir(name) / target_generation
        if not backup_src.is_dir():
            raise FileNotFoundError(f"指定された世代 '{target_generation}' が見つかりません。")

        prev_backup = self.backup_current(name)
        work_tmp = TEMP_DIR / f"rollback_{name}_{int(time.time())}"

        try:
            work_tmp.mkdir(parents=True, exist_ok=True)
            for f in spec.files:
                src_f = backup_src / f
                if not src_f.exists():
                    raise FileNotFoundError(f"バックアップ内に必須ファイル '{f}' がありません。")
                shutil.copy2(src_f, work_tmp / f)

            # verify
            valid, ver = spec.verify(work_tmp)
            if not valid:
                raise RuntimeError(f"復元対象バイナリの検証に失敗しました。")

            if is_cancelled and is_cancelled():
                raise RuntimeError("処理がキャンセルされました。")

            # 置換
            for f in spec.files:
                if is_cancelled and is_cancelled():
                    raise RuntimeError("処理がキャンセルされました。")
                dest_file = BIN_DIR / f
                try:
                    if dest_file.exists():
                        os.replace(work_tmp / f, dest_file)
                    else:
                        shutil.copy2(work_tmp / f, dest_file)
                except PermissionError as pe:
                    raise PermissionError(
                        f"ファイル '{f}' を置換できませんでした。プロセスで使用中の可能性があります。"
                    ) from pe

            # ロールバック後のバージョン情報を recorded state に保存
            backed_up_tag = None
            meta_path = backup_src / BACKUP_METADATA_FILENAME
            if meta_path.exists():
                try:
                    with open(meta_path, "r", encoding="utf-8") as f:
                        meta = json.load(f)
                    if isinstance(meta, dict):
                        backed_up_tag = meta.get("release_tag")
                except Exception:
                    backed_up_tag = None
            self._save_installed_info(name, {
                "name": name,
                "version": ver or target_generation,
                "release_tag": backed_up_tag,
                "installed_at": datetime.now().isoformat(timespec="seconds"),
            })

            return True, f"{name} を世代 '{target_generation}' (バージョン: {ver}) に切り替えました。"

        except Exception as e:
            logger.error(f"{name} のロールバック失敗: {e}", exc_info=True)
            if prev_backup and prev_backup.exists():
                for f in spec.files:
                    bk_f = prev_backup / f
                    if bk_f.exists():
                        try:
                            shutil.copy2(bk_f, BIN_DIR / f)
                        except Exception:
                            pass
            raise

        finally:
            if work_tmp.exists():
                shutil.rmtree(work_tmp, ignore_errors=True)
