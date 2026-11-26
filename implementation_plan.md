# 機能改修・実装計画: サイト別タイトル言語取得 および 並列分割ダウンロード高速化

## 概要
本計画では、以下の2つの主要な改修・拡張を yt-dlp GUI に実装します：

1. **サイト別タイトル言語取得の実装およびデバッグ**:
   - 現在の言語指定取得が YouTube の動画 ID を前提とした固定処理となっており、Bilibili、ニコニコ動画、Vimeo 等で無関係なタイトル取得やエラーが発生する問題を解消。
   - 各サイトに応じた適切な言語ヘッダーおよび抽出メタデータの活用、リネーム機能の URL/サイト対応を実施。

2. **並列分割ダウンロードの実装（単一ファイルの分割ダウンロードによる高速化）**:
   - 1つの動画/音声ファイルを複数の接続・フラグメントに分割して同時に並列ダウンロードすることで、サーバーの帯域制限を回避しダウンロード完了までの時間を大幅に短縮（高速化）。
   - yt-dlp 組み込みのフラグメント並列機能（`concurrent_fragment_downloads`）を標準対応し、外部依存なしで YouTube / DASH / HLS ストリームを最大速度で取得。
   - 単一ストリームや追加高速化のため、環境内に `aria2c` が存在する場合の外部ダウンローダ連携（マルチコネクション分割）にも対応。
   - UI から並列分割数（スレッド数: 1 / 2 / 4 / 8 / 16 等）を柔軟に切り替え可能にし、設定ファイルへの保存にも対応。

---

## 提案する変更内容

### I. サイト別タイトル言語取得ロジックの改善

#### 1. サイト判別とサイト別タイトル言語取得ロジックの共通化 (`core/renamer.py` または `core/title_fetcher.py`)
- **サイト判別ロジック**:
  - URL や `info['extractor_key']` から対象サイト（YouTube、Bilibili、ニコニコ動画、その他一般サイト）を正確に判別。
- **言語コードに応じた HTTP ヘッダー構築**:
  - 指定された言語（`ja`, `en`, `ko`, `zh-TW`, `zh-CN`, `es`, `fr`, `de` 等）に応じて、標準的な `Accept-Language` ヘッダーを生成（例: `zh-TW` → `zh-TW,zh;q=0.9,en;q=0.8`）。
- **サイト別タイトル取得処理**:
  - **YouTube の場合**:
    - yt-dlp オプション（`extractor_args`: `youtube:lang`, `youtubetab:lang`）を設定。
    - yt-dlp 単体でタイトルローカライズが返らないケースがあるため、YouTube と判別された場合のみ `fetch_youtube_localized_title` を実行して公式ローカライズタイトルを取得。
  - **YouTube 以外のサイトの場合**:
    - YouTube 専用スクレイピングは絶対に実行しない。
    - 適切な `Accept-Language` を指定して yt-dlp からメタデータを抽出。
    - 抽出された `info` 内の多言語項目（`title`, `alt_title`, 多言語辞書等）を検査し、最適なタイトルを採用。

#### 2. メタデータ解析の改善 (`core/parser.py`)
- `VideoMetadataParser.parse_url`:
  - サイト種別の判定を導入し、YouTube の場合のみ `fetch_youtube_localized_title` を呼ぶよう修正。
  - YouTube 以外のサイトでは、サイトに適したヘッダーとオプションで解析を行い、誤ったタイトル上書きを防ぐ。

#### 3. リネーム機能でのサイト対応と URL 活用 (`core/renamer.py`, `ui/rename_tab.py`)
- `FileRenamer.extract_file_id` を拡張し、ID だけでなくメタデータに記録されている動画 URL（`purl` や `comment`、`description` 等）を検出できるようにする（`extract_source_info`）。
- `fetch_title_for_id` を拡張し、URL が存在する場合はその URL を直接解析。ID のみの場合も ID 形式（YouTube ID、ニコニコの `sm...`、Bilibili の `BV...` など）を判別して適切な URL / サイト用ハンドラでタイトルを再取得できるようにする。

---

### II. 並列分割ダウンロード（単一ファイルの分割高速化）の実装

#### 1. ダウンローダコアでの並列ダウンロードオプション構築 (`core/downloader.py`)
- **yt-dlp ネイティブ並列フラグメントダウンロード**:
  - `concurrent_fragment_downloads` パラメータを `ydl_opts` に設定。
  - YouTube、ニコニコ、Bilibili などの主要サイトにおける DASH / HLS ストリーム（映像・音声がチャンク化されている配信）で、複数チャンクを同時に並列ダウンロードして通信帯域をフル活用する。
- **外部ダウンローダ (`aria2c`) 連携の自動判定**:
  - `bin/aria2c.exe`（またはシステム PATH 上の `aria2c`）が存在するか確認。
  - 単一ファイルダウンロード時やユーザーが外部ダウンローダを有効にした際、`external_downloader: {'default': 'aria2c'}` および `external_downloader_args: {'aria2c': ['-s', N, '-x', N, '-k', '1M', '-j', N]}` を適用。
  - ※トリミング（download-sections）や一部サイトで外部ダウンローダと競合・エラーが発生する場合は、自動的にネイティブダウンローダ（`concurrent_fragment_downloads`）へフォールバックする安全機構を組み込む。
- **ダウンロード進捗フックの整合性維持**:
  - 並列ダウンロード時にも進捗率（%）、ダウンロード速度（MB/s）、残り時間（ETA）が GUI に正しくリアルタイム表示されるよう、進捗計算ロジックの安定化。

#### 2. UI への「並列ダウンロード（分割数）」設定の追加 (`ui/single_download_tab.py`, `ui/batch_download_tab.py`)
- **分割数選択コンボボックスの追加**:
  - 選択肢: `1 (分割なし / 通常)`, `2 (2分割並列)`, `4 (4分割並列 - 推奨)`, `8 (8分割並列 - 高速)`, `16 (16分割並列 - 最高速)`。
  - デフォルト値は安全かつ高速な `4` または `8` に設定。
- **単体ダウンロード画面**:
  - ダウンロード詳細設定エリアに「並列分割数:」項目を追加。
- **一括ダウンロード画面**:
  - リストダウンロードの一括設定エリアにも「並列分割数:」項目を追加し、キュー内の全動画に対して並列分割ダウンロードを適用。

#### 3. 設定ファイルへの並列数保存・復元 (`data/settings.json`, `ui/main_window.py`)
- `default_concurrent_fragments`（初期値: 4）を `settings.json` に追加。
- アプリ再起動時にも前回の並列数設定が保持されるようにする。

---

## 変更対象ファイル

- [MODIFY] [core/downloader.py](file:///d:/Projects/1_Git-Repositry/yt-dlp_gui/core/downloader.py)
  - `concurrent_fragment_downloads` の設定処理の追加
  - `aria2c` の検出と安全な外部ダウンローダオプション設定
  - 並列分割数パラメータ（`concurrent_fragments`）の受け取り
  - サイト別タイトル取得と言語設定の反映
- [MODIFY] [core/parser.py](file:///d:/Projects/1_Git-Repositry/yt-dlp_gui/core/parser.py)
  - サイト種別判定と多言語タイトルの適切な解析
- [MODIFY] [core/renamer.py](file:///d:/Projects/1_Git-Repositry/yt-dlp_gui/core/renamer.py)
  - サイト別言語ヘッダー生成関数の追加
  - メタデータからの URL / サイト情報抽出機能の強化
  - 各サイト対応の `fetch_title` 実装
- [MODIFY] [ui/single_download_tab.py](file:///d:/Projects/1_Git-Repositry/yt-dlp_gui/ui/single_download_tab.py)
  - 並列分割数（スレッド数）指定コンボボックスの UI 追加
  - `DownloadWorker` への並列数引数の受け渡し
- [MODIFY] [ui/batch_download_tab.py](file:///d:/Projects/1_Git-Repositry/yt-dlp_gui/ui/batch_download_tab.py)
  - 一括ダウンロード設定への並列分割数コンボボックスの UI 追加
  - 各ダウンロードタスクへの並列数パラメータの適用
- [MODIFY] [ui/rename_tab.py](file:///d:/Projects/1_Git-Repositry/yt-dlp_gui/ui/rename_tab.py)
  - URL やサイト情報を考慮したタイトル再取得の連携
- [MODIFY] [ui/main_window.py](file:///d:/Projects/1_Git-Repositry/yt-dlp_gui/ui/main_window.py)
  - `settings.json` におけるデフォルト並列数の読み込み・保存
- [MODIFY] [data/settings.json](file:///d:/Projects/1_Git-Repositry/yt-dlp_gui/data/settings.json)
  - `default_concurrent_fragments`: 4 のキー追加

---

## 検証計画

### 1. 並列分割ダウンロードの検証
- **速度・動作検証**:
  - 同一の動画（1080p等、長めの動画）で「分割なし (1)」と「4分割」「8分割」を実行し、ダウンロード速度（MB/s）の向上および並列ダウンロードが正しく動作することを確認。
- **進捗表示の検証**:
  - 並列ダウンロード中もプログレスバー、パーセント表示、ダウンロード速度、ETA（残り時間）が不自然に乱れず正確に更新されるか確認。
- **結合・正常性テスト**:
  - 分割ダウンロードされた各フラグメントが破損なくマージされ、生成された動画/音声ファイルが正常に再生できるか確認。
- **トリミング機能との併用テスト**:
  - 範囲指定トリミングを設定した状態でも並列ダウンロードが破綻せず正常に完了することを確認。

### 2. サイト別タイトル言語取得の検証
- **YouTube 動画のテスト**:
  - 多言語タイトルが存在する動画（例: TED Talks等）で、日本語・英語・スペイン語等に切り替えてタイトルが正しく取得されるか確認。
- **YouTube 以外のサイトのテスト**:
  - ニコニコ動画、Bilibili、Wikimedia Commons 等の動画 URL を入力し、YouTube 用スクレイピングが暴発せず、それぞれのサイトから適切なタイトルが取得されるか確認。
- **リネーム機能のテスト**:
  - YouTube および他サイトからダウンロードしたメタデータ付きファイルを用意し、リネーム機能で各言語のタイトルが正しく再取得できるか確認。

### 3. GUI 手動検証・動作確認
- 単体ダウンロードタブおよび一括ダウンロードタブで、並列分割数コンボボックスの変更、設定保持、ダウンロード完了までの一連の流れをテスト。
