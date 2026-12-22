import asyncio
import os
import uuid
import time
import threading
import yt_dlp
import discord
from concurrent.futures import ThreadPoolExecutor
from collections import deque
from typing import Optional, List, Callable, Any
from dataclasses import dataclass

from ..config import get_settings
from .. import db as history_db
from ..logging import get_logger

# 設定を取得
settings = get_settings()

# ロガーを設定
logger = get_logger(__name__)

# 「いま鳴っている曲」を Discord（Presence / VC ステータス）に映すフック。bot.py が登録する。
# シグネチャ: async fn(guild, song_or_None)
_now_playing_hook = None


def register_now_playing_hook(fn) -> None:
    global _now_playing_hook
    _now_playing_hook = fn

def get_ytdl_format_options() -> dict:
    """
    yt-dlp の設定オプションを取得

    YouTube認証とPO Token生成の設定:
    - bgutil-ytdlp-pot-provider: PO Token（Proof of Origin）を自動生成
    - cookies: YouTube Premiumアカウントの認証に使用
    - player-client: web クライアントを使用（Premium機能利用のため）

    参考: https://github.com/yt-dlp/yt-dlp/wiki/PO-Token-Guide
    """
    # フォーマット選択: 確実に取得できるようにフォールバックを多く設定
    # 音声だけの形式を先に選ぶ。bestaudio* を先頭にすると動画付きの 18（約 129kbps）が選ばれる（2026-12-22 実測）
    format_string = 'bestaudio/bestaudio*/best'

    # bgutil-ytdlp-pot-provider のスクリプトパス
    # Docker環境: /opt/bgutil-pot/server/build/generate_once.js
    pot_script_path = '/opt/bgutil-pot/server/build/generate_once.js'

    options = {
        'format': format_string,
        'outtmpl': f'{settings.music.directory}/%(title)s-%(id)s.%(ext)s',
        'restrictfilenames': True,
        'nocheckcertificate': True,
        'ignoreerrors': False,  # エラーを検出するためFalseに
        'no_warnings': True,  # 既知の警告（SABR等）を抑制
        'default_search': 'auto',
        'source_address': '0.0.0.0',
        'retries': 5,
        'fragment_retries': 5,
        'socket_timeout': 60,
        'extractor_retries': 5,
        # ログ出力を抑制（本番環境向け）
        'quiet': True,
        'verbose': False,
        # プログレス表示を無効化（サーバー環境向け）
        'noprogress': True,
        # プレイリスト処理を無効化（単一動画のみ）
        'noplaylist': True,
        # YouTube署名解読用のJavaScriptランタイム設定
        'js_runtimes': {
            'node': {},
            'deno': {},
        },
    }

    # bgutil-ytdlp-pot-provider のスクリプトパス設定
    # Docker環境（Cloud Run）の場合のみ設定
    if os.path.exists(pot_script_path):
        options['extractor_args'] = {
            'youtubepot-bgutilscript': {
                'script_path': [pot_script_path]
            }
        }
        logger.info(f"PO Token provider script configured: {pot_script_path}")

    # YouTube認証用クッキーファイル（環境変数COOKIES_FILEで設定）
    cookies_path = settings.music.cookies_file
    logger.info(f"COOKIES_FILE env value: '{cookies_path}'")
    if cookies_path:
        actual_cookies_path = None

        if os.path.isfile(cookies_path):
            # 直接ファイルが指定された場合
            actual_cookies_path = cookies_path
        elif os.path.isdir(cookies_path):
            # ディレクトリの場合（Cloud Run Secret Manager）
            # ディレクトリ内のファイルを探す
            for filename in os.listdir(cookies_path):
                file_path = os.path.join(cookies_path, filename)
                if os.path.isfile(file_path):
                    actual_cookies_path = file_path
                    break

        if actual_cookies_path:
            options['cookiefile'] = actual_cookies_path
            logger.info(f"YouTube cookies file loaded: {actual_cookies_path}")
            # デバッグ: cookiesファイルの最初の行を表示
            try:
                with open(actual_cookies_path, 'r') as f:
                    first_line = f.readline().strip()
                    file_size = os.path.getsize(actual_cookies_path)
                    logger.info(f"Cookies file size: {file_size} bytes, first line: {first_line[:80]}...")
            except Exception as e:
                logger.warning(f"Could not read cookies file: {e}")
        else:
            logger.warning(f"Cookies file NOT FOUND at: {cookies_path}")
    else:
        logger.info("COOKIES_FILE not set, skipping cookies authentication")

    return options

def get_ffmpeg_options(is_local_file: bool = False) -> dict:
    """FFmpeg の設定オプションを取得"""
    if is_local_file:
        # ローカルファイル用のオプション（reconnectオプションは不要）
        return {
            'before_options': '-analyzeduration 0',
            'options': '-vn'
        }
    else:
        # ストリーミング用のオプション
        return {
            'before_options': '-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -analyzeduration 0',
            'options': '-vn'
        }

# yt-dlp インスタンス（遅延初期化、スレッドセーフ）
_ytdl_instance = None
_ytdl_lock = threading.Lock()

def get_ytdl():
    """yt-dlpインスタンスを遅延初期化して取得（スレッドセーフ）"""
    global _ytdl_instance
    if _ytdl_instance is None:
        with _ytdl_lock:
            if _ytdl_instance is None:
                options = get_ytdl_format_options()
                _ytdl_instance = yt_dlp.YoutubeDL(options)
                print(f"[STARTUP] yt-dlp initialized with cookiefile: {options.get('cookiefile', 'NOT SET')}")
    return _ytdl_instance


def build_temp_ytdl_with_format(format_selector: str) -> yt_dlp.YoutubeDL:
    """指定したフォーマットで一時的な yt-dlp インスタンスを生成する"""
    options = get_ytdl_format_options()
    options['format'] = format_selector
    return yt_dlp.YoutubeDL(options)


def extract_info_with_fallback(url: str, download: bool = False) -> tuple[dict, yt_dlp.YoutubeDL]:
    """format指定を切り替えながら情報取得を行う。"""
    fallback_formats = [
        None,  # 通常設定
        'bestaudio*/best',
        'best',
    ]

    last_error = None
    for fmt in fallback_formats:
        ydl = get_ytdl() if fmt is None else build_temp_ytdl_with_format(fmt)
        try:
            if fmt is not None:
                logger.warning(f"yt-dlp フォーマットフォールバックを試行: {fmt}")
            info = ydl.extract_info(url, download=download)
            if info is None:
                raise Exception("動画情報の取得に失敗しました")
            return info, ydl

        except Exception as e:
            last_error = e
            message = str(e)
            retriable = (
                'The page needs to be reloaded' in message
                or 'Requested format is not available' in message
                or 'HTTP Error 403' in message
            )
            if not retriable or fmt == fallback_formats[-1]:
                raise
            logger.warning(f"yt-dlp抽出失敗 (format={fmt}): {message}")

    # 到達しない想定
    raise last_error or Exception('yt-dlp抽出に失敗しました')

# 後方互換性のための定数
MUSIC_DIR = settings.music.directory
OAUTH2_USERNAME = settings.music.oauth2_username
OAUTH2_PASSWORD = settings.music.oauth2_password

@dataclass
class Song:
    """音楽トラックを表すデータクラス"""
    source: Optional[str]  # 実際の再生に使うファイルパス
    title: str
    url: str  # YouTube等のURL、またはローカル絶対パス
    thumbnail: str
    artist: str
    added_by: Optional[Any] = None  # User オブジェクトまたは None
    video_id: Optional[str] = None  # YouTubeのビデオID（キャッシュ検索用）
    pending: bool = False  # 追加直後で yt-dlp の情報取得がまだ終わっていないプレースホルダ
    start_offset: float = 0.0  # 再生開始位置（秒）。デプロイ跨ぎのレジューム用
    resumed: bool = False  # 保存済み状態から復元した曲（「音楽が流れ始めました」通知を出さない）

    def __post_init__(self):
        # デフォルト値の設定
        if not self.title:
            self.title = "Unknown Title"
        if not self.artist:
            self.artist = "Unknown Artist"
        if not self.thumbnail:
            self.thumbnail = ""

class MusicPlayer:
    """音楽プレイヤークラス"""

    def __init__(self, bot, guild, guild_id: str, notify_clients: Callable):
        self.bot = bot
        self.guild = guild
        self.guild_id = guild_id
        self.notify_clients = notify_clients

        self.queue: deque[Song] = deque()
        self.history: deque[Song] = deque(maxlen=50)
        self.next = asyncio.Event()
        self.current: Optional[Song] = None
        self.volume: float = 1.0  # ボリューム（0.0 - 1.0）

        self.voice_client = guild.voice_client
        self.executor = ThreadPoolExecutor(max_workers=3)
        self.shutdown_flag = False  # シャットダウンフラグ

        # 状態バージョン管理（フロントエンドとの同期用）
        self.state_version: int = 0
        self._song_finished: bool = False
        # 再生位置トラッキング（デプロイ跨ぎのレジューム用）
        self._elapsed_base: float = 0.0      # 一時停止までに再生済みの秒数（+ start_offset）
        self._play_started_at: Optional[float] = None  # 再生中なら monotonic 時刻
        # True の間は状態を保存しない。シャットダウン時の最終保存のあと、voice_client の teardown で
        # after コールバック（play_next_song）が走って良いスナップショットを上書きするのを防ぐ
        self._state_frozen: bool = False
        # プレイヤーインスタンスごとの世代ID。bot再起動やVC再参加で MusicPlayer が作り直されると
        # state_version が 0 に戻るため、クライアントはこの epoch が変わったら version 比較をリセットする
        self.state_epoch: str = uuid.uuid4().hex
        # 音源準備中（yt-dlp 抽出/ダウンロード中）フラグ。UI のバッファリング表示用
        self.is_preparing: bool = False

        logger.info(f"音楽プレイヤーを初期化 (Guild: {guild.name}, ID: {guild_id})")
        
        # 非同期で音楽ループを開始
        self.bot.loop.create_task(self.player_loop())
        # 再生位置の定期スナップショット（デプロイ/クラッシュ跨ぎのレジューム用）
        self.bot.loop.create_task(self._periodic_state_save())

    async def player_loop(self):
        """メインの音楽再生ループ"""
        await self.bot.wait_until_ready()
        logger.info(f"音楽プレイヤーループを開始 (Guild: {self.guild_id})")

        consecutive_errors = 0  # 連続エラーカウンター
        max_consecutive_errors = 5  # 連続エラー上限

        while not self.bot.is_closed() and not self.shutdown_flag:
            self.next.clear()

            # Voice client の状態確認
            # guild.voice_client から最新の参照を取得
            if self.guild.voice_client:
                self.voice_client = self.guild.voice_client

            if not self.voice_client or not self.voice_client.is_connected():
                # 初回のみログ出力（スパム防止）
                if not hasattr(self, '_vc_wait_logged'):
                    logger.warning("Voice clientが接続されていません。接続待機中...")
                    self._vc_wait_logged = True
                # 接続待機（最大30秒）
                for _ in range(30):
                    await asyncio.sleep(1)
                    if self.guild.voice_client and self.guild.voice_client.is_connected():
                        self.voice_client = self.guild.voice_client
                        logger.info("Voice client接続を検出")
                        self._vc_wait_logged = False
                        break
                    if self.shutdown_flag:
                        break
                continue

            if not self.queue:
                await self.next.wait()
                continue

            # イントロクイズ中は流さない（クイズが VC を使っている。終わったら続きから）
            from .intro_quiz import busy as _quiz_busy
            if _quiz_busy(self.guild_id):
                await asyncio.sleep(1)
                continue

            song = self.queue[0]
            if song.pending:
                # 先頭がまだ情報取得中のプレースホルダ → 差し替え/削除されるまで少し待つ
                await asyncio.sleep(0.3)
                continue

            if song.source is None:
                try:
                    logger.debug(f"音源を準備中: {song.title}")
                    self.is_preparing = True
                    await self.notify_clients(self.guild_id)
                    song = await self.bot.loop.run_in_executor(self.executor, self.prepare_source, song)
                    self.queue[0] = song
                    consecutive_errors = 0  # 成功したらリセット
                except Exception as e:
                    self.is_preparing = False
                    logger.error(f"音源準備中にエラー: {e}", exc_info=True)
                    consecutive_errors += 1
                    if consecutive_errors >= max_consecutive_errors:
                        logger.error(f"連続エラー上限 ({max_consecutive_errors}) に達しました。一時停止します。")
                        await asyncio.sleep(10)  # 10秒待機
                        consecutive_errors = 0
                    self.queue.popleft()
                    await self.notify_clients(self.guild_id)
                    continue

            self.is_preparing = False
            self.current = song
            logger.info(f"再生準備: {song.title} ({song.source})")

            if self.voice_client.is_playing():
                logger.debug("既に再生中 - 停止します")
                self.voice_client.stop()

            try:
                # ファイルパスの絶対パス化
                source_path = song.source
                if not source_path.startswith(('http://', 'https://')) and not os.path.isabs(source_path):
                    source_path = os.path.abspath(source_path)
                
                # ローカルファイルの存在確認
                if not source_path.startswith(('http://', 'https://')) and not os.path.exists(source_path):
                    logger.error(f"ファイルが見つかりません: {source_path}")
                    self.queue.popleft()
                    continue

                # ローカルファイルかどうかを判定
                is_local = not source_path.startswith(('http://', 'https://'))
                ffmpeg_opts = get_ffmpeg_options(is_local_file=is_local)
                before_options = ffmpeg_opts['before_options']
                resume_offset = max(0.0, float(song.start_offset or 0.0))
                if resume_offset >= 3.0:
                    # レジューム: 保存済み位置から再生（3秒未満は頭から）
                    before_options = f"-ss {resume_offset:.1f} " + before_options
                    logger.info(f"再生位置レジューム: {song.title} ({resume_offset:.0f}秒から)")
                else:
                    resume_offset = 0.0
                song.start_offset = 0.0  # 再利用時（previous等）に再適用しない
                audio_source = discord.FFmpegPCMAudio(
                    source_path,
                    before_options=before_options,
                    options=ffmpeg_opts['options']
                )
                
                transformed_source = discord.PCMVolumeTransformer(audio_source, volume=self.volume)
                
                if self.current:
                    self.history.append(self.current)
                
                logger.info(f"再生開始: {song.title}")
                self.voice_client.play(
                    transformed_source,
                    after=lambda e: self.bot.loop.call_soon_threadsafe(
                        lambda: self.play_next_song(e)
                    )
                )
                self._elapsed_base = resume_offset
                self._play_started_at = time.monotonic()
                await self._record_play_history(song)
                await self.notify_clients(self.guild_id)
                self._emit_now_playing(song)
                await asyncio.to_thread(self._save_state_sync)
            except Exception as e:
                logger.error(f"再生エラー: {e}", exc_info=True)
                self.queue.popleft()
                continue

            # 曲が本当に終わる（after コールバック）まで待つ。
            # 曲追加などによる next.set() で早起きしても、再生中なら待ち直す（以前は現在の曲が飛んでいた）
            self._song_finished = False
            while not self.shutdown_flag:
                await self.next.wait()
                if self._song_finished:
                    break
                vc = self.guild.voice_client or self.voice_client
                if not vc or not vc.is_connected() or (not vc.is_playing() and not vc.is_paused()):
                    break  # 切断/停止済みなら抜ける
                self.next.clear()

        logger.info(f"音楽プレイヤーループを終了 (Guild: {self.guild_id})")

    def play_next_song(self, error):
        """次の曲を再生する（voice_client の after コールバック。曲の終了/停止時にのみ呼ばれる）"""
        if error:
            logger.error(f"再生中にエラーが発生: {error}")
        # シャットダウン中（デプロイ再起動）は ffmpeg が強制終了されてこのコールバックが発火するが、
        # それを「曲が終わった」と誤認して current をクリア/保存すると、レジューム用スナップショットが
        # 壊れる（current=None, position=0 で保存される）。シャットダウン中は状態を触らない。
        if self.shutdown_flag:
            return
        if self.queue:
            self.queue.popleft()
        self._finish_history()
        # 再生終了時に現在の曲をリセットする
        self.current = None
        self._song_finished = True
        self._elapsed_base = 0.0
        self._play_started_at = None
        # キューが空になった場合も含めて状態を保存/掃除（after コールバックは非イベントループ文脈）
        self.bot.loop.create_task(asyncio.to_thread(self._save_state_sync))
        self.bot.loop.create_task(self.notify_clients_wrapper())
        if not self.queue:
            self._emit_now_playing(None)  # 次の曲があれば「再生開始」側で上書きされる
        self.next.set()

    async def notify_clients_wrapper(self):
        """クライアント通知のラッパー"""
        await self.notify_clients(self.guild_id)

    def _emit_now_playing(self, song) -> None:
        """Presence / VC ステータス更新（登録されていれば）。失敗しても再生に影響させない"""
        if _now_playing_hook is None:
            return
        try:
            self.bot.loop.create_task(_now_playing_hook(self.guild, song))
        except Exception as e:
            logger.debug(f"now_playing hook scheduling failed: {e}")

    async def set_volume(self, volume: float):
        """ボリュームを設定する（0.0 - 1.0）"""
        if not 0.0 <= volume <= 1.0:
            raise ValueError("Volume must be between 0.0 and 1.0")
        
        self.volume = volume
        
        # 現在再生中の場合はボリュームを即座に適用
        if self.voice_client and hasattr(self.voice_client.source, 'volume'):
            self.voice_client.source.volume = volume
        
        await self.notify_clients(self.guild_id)
        logger.info(f"ボリュームを{int(volume * 100)}%に設定しました (Guild: {self.guild_id})")

    def get_volume(self) -> float:
        """現在のボリュームを取得する"""
        return self.volume

    def prepare_source(self, song: Song, max_retries: int = 3) -> Song:
        """音楽ソースを準備する（リトライ機能付き）"""
        import glob as glob_module
        last_error = None

        for attempt in range(max_retries):
            try:
                if self.is_local_path(song.url):
                    if not os.path.exists(song.url):
                        raise FileNotFoundError(f"ファイルが存在しません: {song.url}")
                    song.source = song.url
                    logger.debug(f"ローカルファイルを使用: {song.url}")
                else:
                    if attempt > 0:
                        logger.info(f"ダウンロードリトライ ({attempt + 1}/{max_retries}): {song.title}")

                    # キャッシュチェック: video_idを使ってファイルを検索（extract_info不要）
                    if song.video_id:
                        cache_pattern = os.path.join(
                            settings.music.directory,
                            f"*-{song.video_id}.*"
                        )
                        cached_files = glob_module.glob(cache_pattern)
                        if cached_files:
                            # 最新のキャッシュファイルを使用
                            cached_file = cached_files[0]
                            logger.info(f"キャッシュを使用: {cached_file}")
                            song.source = cached_file
                            return song

                    logger.debug(f"音楽をダウンロード中: {song.title} ({song.url})")

                    # ダウンロード実行（1回のextract_info呼び出しのみ）
                    info, used_ytdl = extract_info_with_fallback(song.url, download=True)
                    if info is None:
                        raise Exception("動画情報の取得に失敗しました")

                    if 'entries' in info:
                        info = info['entries'][0] if info['entries'] else None
                        if info is None:
                            raise Exception("プレイリストに有効な動画がありません")

                    # 元のファイル名をそのまま使用（拡張子変換なし）
                    filename = used_ytdl.prepare_filename(info)

                    if not os.path.exists(filename):
                        logger.error(f"ダウンロードされたファイルが見つかりません: {filename}")
                        raise FileNotFoundError(f"ダウンロードされたファイルが見つかりません: {filename}")

                    song.source = filename

                logger.debug(f"音源準備完了: {song.source}")
                return song

            except Exception as e:
                last_error = e
                logger.warning(f"ソース準備エラー (試行 {attempt + 1}/{max_retries}): {e}")
                if attempt < max_retries - 1:
                    import time
                    time.sleep(2 ** attempt)  # 指数バックオフ: 1秒, 2秒, 4秒...

        logger.error(f"ソース準備に{max_retries}回失敗しました: {last_error}", exc_info=True)
        raise last_error

    def is_local_path(self, path: str) -> bool:
        """パスがローカルファイルパスかどうか判定する"""
        return os.path.isabs(path)

    async def add_to_queue(self, url: str, added_by=None) -> None:
        """楽曲をキューに追加する。

        同時に何曲も追加されても「追加した順」がキューの順になるように、
        まずプレースホルダ（pending=True）を即座に追加してからバックグラウンドで情報を取得し、
        取得できたら同じ位置に差し替える。失敗したらプレースホルダを取り除く。
        プレースホルダは即座にクライアントへ通知されるので、UI には「読み込み中」として見える。
        """
        placeholder = Song(
            source=None,
            title="読み込み中…",
            url=url,
            thumbnail="",
            artist="",
            added_by=added_by,
            pending=True,
        )
        self.queue.append(placeholder)
        await self.notify_clients(self.guild_id)

        loop = asyncio.get_event_loop()
        try:
            songs = await loop.run_in_executor(self.executor, self.get_song_info, url, added_by)
            if not songs:
                raise Exception("楽曲情報が空でした")
        except Exception as e:
            logger.error(f"曲の追加に失敗（プレースホルダを削除）: {url}: {e}")
            self._replace_in_queue(placeholder, [])
            await self.notify_clients(self.guild_id)
            if self.voice_client and not self.voice_client.is_playing() and not self.voice_client.is_paused():
                self.next.set()
            raise

        self._replace_in_queue(placeholder, songs)
        await self.notify_clients(self.guild_id)
        await asyncio.to_thread(self._save_state_sync)
        # 再生中/一時停止中でなければ再生ループを再開する（一時停止中に起こすと現在の曲が飛ぶ）
        if self.voice_client and not self.voice_client.is_playing() and not self.voice_client.is_paused():
            self.next.set()

    def _replace_in_queue(self, placeholder: "Song", songs: List["Song"]) -> None:
        """キュー内のプレースホルダを songs（0件なら削除）に置き換える。見つからなければ末尾に追加"""
        items = list(self.queue)
        try:
            idx = next(i for i, s in enumerate(items) if s is placeholder)
        except StopIteration:
            idx = None
        if idx is None:
            items.extend(songs)
        else:
            items[idx:idx + 1] = songs
        self.queue.clear()
        self.queue.extend(items)

    def get_song_info(self, url: str, added_by=None) -> List[Song]:
        """URLから楽曲情報を取得する"""
        logger.info(f"楽曲情報を取得中: {url}")

        # 検索用URLの場合、"ytsearch:"スキームを"ytsearch1:"に置換する
        if url.startswith("ytsearch:"):
            # "ytsearch:"の場合、結果数が1件になるように変更
            if not url.startswith("ytsearch1:"):
                url = "ytsearch1:" + url[len("ytsearch:"):]
            try:
                search_result, _ = extract_info_with_fallback(url, download=False)
                if search_result is None:
                    raise Exception(f"検索結果が取得できません: {url}")
                if 'entries' in search_result and search_result['entries']:
                    info = search_result['entries'][0]
                    if info is None:
                        raise Exception("検索結果のエントリが無効です")
                else:
                    raise Exception("検索結果が見つかりません")
                return [self.build_song(info, added_by)]
            except Exception as e:
                logger.error(f"検索エラー: {e}", exc_info=True)
                raise

        # 通常の処理
        if self.is_local_path(url):
            filename = os.path.basename(url)
            return [Song(
                source=None,
                title=filename,
                url=url,
                thumbnail="",
                artist="LocalFile",
                added_by=added_by
            )]

        # YouTube/外部URLの処理
        try:
            logger.debug(f"yt-dlpで情報を取得中: {url}")
            info, _ = extract_info_with_fallback(url, download=False)

            if info is None:
                logger.error(f"yt-dlpがNoneを返しました: {url} (プレイリストやラジオURLの場合、個別の曲URLを使用してください)")
                raise Exception(f"動画情報の取得に失敗しました: {url}")

            # プレイリストの場合
            if 'entries' in info:
                songs = []
                entries = info.get('entries', [])
                if not entries:
                    raise Exception("プレイリストに有効なエントリがありません")

                for entry in entries:
                    if entry is None:
                        logger.warning("プレイリスト内の無効なエントリをスキップ")
                        continue
                    try:
                        songs.append(self.build_song(entry, added_by))
                    except Exception as e:
                        logger.warning(f"エントリの処理に失敗: {e}")
                        continue

                if not songs:
                    raise Exception("プレイリストから有効な曲を取得できませんでした")

                logger.info(f"プレイリストから {len(songs)} 曲を取得")
                return songs
            else:
                # 単一の動画
                logger.info(f"単一動画を取得: {info.get('title', 'Unknown')}")
                return [self.build_song(info, added_by)]

        except yt_dlp.utils.DownloadError as e:
            logger.error(f"yt-dlp ダウンロードエラー: {e}", exc_info=True)
            raise Exception(f"動画のダウンロードに失敗しました: {str(e)}")
        except Exception as e:
            logger.error(f"楽曲情報取得エラー: {e}", exc_info=True)
            raise

    def build_song(self, info: dict, added_by=None) -> Song:
        """yt-dlp の情報から Song オブジェクトを構築する"""
        title = info.get('title', 'Unknown Title')
        webpage_url = info.get('webpage_url', '')
        thumbnail = info.get('thumbnail', '')
        artist = info.get('uploader', 'Unknown Artist')
        video_id = info.get('id', '')  # YouTubeのビデオIDを保存
        return Song(
            source=None,
            title=title,
            url=webpage_url,
            thumbnail=thumbnail,
            artist=artist,
            added_by=added_by,
            video_id=video_id
        )

    async def remove_from_queue(self, position: int) -> None:
        """指定した位置のトラックをキューから削除する"""
        if 0 <= position < len(self.queue):
            queue_list = list(self.queue)
            del queue_list[position]
            self.queue = deque(queue_list)
            await asyncio.to_thread(self._save_state_sync)

    async def pause(self) -> None:
        """再生を一時停止する"""
        if self.voice_client and self.voice_client.is_playing():
            self._elapsed_base = self.current_position()
            self._play_started_at = None
            self.voice_client.pause()
            await self.notify_clients(self.guild_id)
            await asyncio.to_thread(self._save_state_sync)

    async def resume(self) -> None:
        """再生を再開する"""
        if self.voice_client and self.voice_client.is_paused():
            self._play_started_at = time.monotonic()
            self.voice_client.resume()
            await self.notify_clients(self.guild_id)
            await asyncio.to_thread(self._save_state_sync)

    async def skip(self) -> None:
        """現在の曲をスキップする（一時停止中でも効く）"""
        if self.voice_client and (self.voice_client.is_playing() or self.voice_client.is_paused()):
            self._skipping = True   # 曲の終わり（after）で「飛ばされた」として記録する
            self.voice_client.stop()
        await self.notify_clients(self.guild_id)

    async def previous(self) -> bool:
        """前の曲に戻る"""
        if self.history:
            if self.voice_client and self.voice_client.is_playing():
                self.voice_client.stop()
            if self.current:
                self.queue.appendleft(self.current)
            prev_song = self.history.pop()
            self.current = prev_song
            if prev_song.source is None:
                prev_song = await self.bot.loop.run_in_executor(
                    self.executor, self.prepare_source, prev_song
                )
                self.current = prev_song
            if self.voice_client:
                # ファイルパスの絶対パス化
                source_path = prev_song.source
                if not source_path.startswith(('http://', 'https://')) and not os.path.isabs(source_path):
                    source_path = os.path.abspath(source_path)
                
                # ローカルファイルかどうかを判定
                is_local = not source_path.startswith(('http://', 'https://'))
                ffmpeg_opts = get_ffmpeg_options(is_local_file=is_local)
                audio_source = discord.FFmpegPCMAudio(
                    source_path,
                    before_options=ffmpeg_opts['before_options'],
                    options=ffmpeg_opts['options']
                )
                transformed_source = discord.PCMVolumeTransformer(audio_source, volume=self.volume)
                self.voice_client.play(
                    transformed_source,
                    after=lambda _: self.bot.loop.call_soon_threadsafe(self.next.set)
                )
            await self.notify_clients(self.guild_id)
            return True
        return False

    async def reorder_queue(self, start_index: int, end_index: int) -> None:
        """キューの順序を変更する"""
        if 0 <= start_index < len(self.queue) and 0 <= end_index < len(self.queue):
            queue_list = list(self.queue)
            item = queue_list.pop(start_index)
            queue_list.insert(end_index, item)
            self.queue = deque(queue_list)
            await asyncio.to_thread(self._save_state_sync)

    def is_playing(self) -> bool:
        """現在再生中かどうかを返す"""
        return bool(self.voice_client and self.voice_client.is_playing())

    async def _record_play_history(self, song: "Song") -> None:
        """再生開始を SQLite の play_history に記録する（失敗しても再生は止めない）"""
        added_by = song.added_by
        try:
            def _get(attr):
                if added_by is None:
                    return None
                if isinstance(added_by, dict):
                    return added_by.get(attr)
                return getattr(added_by, attr, None)
            self._history_id = await asyncio.to_thread(
                history_db.add_play_history,
                self.guild_id,
                url=song.url,
                title=song.title,
                artist=song.artist,
                thumbnail=song.thumbnail,
                added_by_id=_get("id"),
                added_by_name=_get("name"),
                added_by_image=_get("image"),
            )
        except Exception as e:
            self._history_id = None
            logger.warning(f"再生履歴の保存に失敗: {type(e).__name__}: {e}")

    def _finish_history(self) -> None:
        """曲が終わった（after コールバック）: 何秒聴いたか・飛ばされたかを再生履歴に（非イベントループ文脈から呼ばれる）"""
        hid = getattr(self, "_history_id", None)
        skipped = bool(getattr(self, "_skipping", False))
        self._history_id = None
        self._skipping = False
        if not hid:
            return
        listened = self.current_position()
        self.bot.loop.create_task(asyncio.to_thread(history_db.finish_play_history, hid, listened, skipped))

    # ------------------------------------------------------------------
    # 状態スナップショット（デプロイ跨ぎのレジューム。db.player_state に保存）
    # ------------------------------------------------------------------

    def current_position(self) -> float:
        """現在の曲の再生位置（秒）"""
        pos = self._elapsed_base
        if self._play_started_at is not None:
            pos += time.monotonic() - self._play_started_at
        return pos

    @staticmethod
    def _song_to_dict(song: "Song") -> dict:
        added_by = song.added_by
        if added_by is not None and not isinstance(added_by, dict):
            added_by = {
                'id': getattr(added_by, 'id', None),
                'name': getattr(added_by, 'name', None),
                'image': getattr(added_by, 'image', None),
            }
        return {'title': song.title, 'url': song.url, 'thumbnail': song.thumbnail,
                'artist': song.artist, 'video_id': song.video_id, 'added_by': added_by}

    def snapshot_state(self) -> dict:
        # このプレイヤーでは queue[0] が再生中の曲そのもの（play_next_song で pop される）なので、
        # current と重複しないよう queue 側からは current を除く
        rest = [s for s in self.queue if not s.pending and s is not self.current]
        return {
            'current': self._song_to_dict(self.current) if self.current else None,
            'position': round(self.current_position(), 1),
            'is_paused': bool(self.voice_client and self.voice_client.is_paused()),
            'queue': [self._song_to_dict(s) for s in rest],
        }

    def freeze_state(self) -> None:
        """以後の自動保存を止める（最終保存の直後に呼ぶ）"""
        self._state_frozen = True

    def _save_state_sync(self, force: bool = False) -> None:
        """状態を SQLite に保存（同期。async からは asyncio.to_thread で呼ぶ）"""
        if self._state_frozen and not force:
            return
        try:
            snap = self.snapshot_state()
            if snap['current'] is None and not snap['queue']:
                history_db.clear_player_state(self.guild_id)
            else:
                history_db.save_player_state(self.guild_id, snap)
        except Exception as e:
            logger.warning(f"プレイヤー状態の保存に失敗: {type(e).__name__}: {e}")

    async def _periodic_state_save(self) -> None:
        """再生中は30秒ごとに位置を保存（SIGKILL やクラッシュでも位置がほぼ残る）"""
        await self.bot.wait_until_ready()
        while not self.bot.is_closed() and not self.shutdown_flag:
            await asyncio.sleep(30)
            if self.current and self._play_started_at is not None:
                await asyncio.to_thread(self._save_state_sync)

    async def restore_saved_state(self, max_age_sec: int = 1800) -> bool:
        """保存済みの状態（キュー・再生中の曲・位置）を復元する。

        bot 再起動（デプロイ）や Discord 障害後の再参加時に呼ぶ。
        復元したら保存行は消す（後で古いキューが蘇らないように）。
        """
        try:
            state = await asyncio.to_thread(history_db.load_player_state, self.guild_id, max_age_sec)
        except Exception as e:
            logger.warning(f"プレイヤー状態の読込に失敗: {type(e).__name__}: {e}")
            return False
        if not state:
            return False
        if self.queue or self.current:
            # 既に曲が入っているプレイヤーには重ねない（二重復元の防止）。保存行だけ捨てる
            try:
                await asyncio.to_thread(history_db.clear_player_state, self.guild_id)
            except Exception:
                pass
            return False

        def _to_song(d: dict, offset: float = 0.0) -> Song:
            return Song(source=None, title=d.get('title') or 'Unknown', url=d.get('url') or '',
                        thumbnail=d.get('thumbnail') or '', artist=d.get('artist') or '',
                        added_by=d.get('added_by'), video_id=d.get('video_id'),
                        start_offset=offset, resumed=True)

        restored = 0
        cur = state.get('current')
        if cur and cur.get('url'):
            self.queue.append(_to_song(cur, float(state.get('position') or 0.0)))
            restored += 1
        for d in state.get('queue') or []:
            if d.get('url'):
                self.queue.append(_to_song(d))
                restored += 1
        try:
            await asyncio.to_thread(history_db.clear_player_state, self.guild_id)
        except Exception:
            pass
        if restored:
            pos = float(state.get('position') or 0.0)
            logger.info(f"保存済みキューを復元: {restored}曲 (先頭 {cur.get('title') if cur else '-'} を {pos:.0f}秒から)")
            self.next.set()
        return restored > 0

    def increment_version(self) -> int:
        """状態バージョンをインクリメントして返す"""
        self.state_version += 1
        return self.state_version

    def get_version(self) -> int:
        """現在の状態バージョンを返す"""
        return self.state_version

    async def shutdown(self):
        """プレイヤーを適切にシャットダウンする"""
        try:
            logger.info(f"音楽プレイヤーをシャットダウン中 (Guild: {self.guild_id})")
            self._emit_now_playing(None)

            # 再生停止
            if self.voice_client and self.voice_client.is_playing():
                self.voice_client.stop()
            
            # プレイヤーループを停止
            self.shutdown_flag = True
            self._state_frozen = True  # teardown 中の after コールバックで状態を書かない
            self.next.set()  # ループを終了させる
            
            # Executor をシャットダウン
            if self.executor:
                self.executor.shutdown(wait=False)
            
            # ボイスクライアントを切断
            if self.voice_client:
                await self.voice_client.disconnect()
            
            logger.info(f"音楽プレイヤーのシャットダウン完了 (Guild: {self.guild_id})")
            
        except Exception as e:
            logger.error(f"音楽プレイヤーのシャットダウン中にエラー (Guild: {self.guild_id}): {e}")

    def destroy(self):
        """プレイヤーを破棄し、ボイスクライアントを切断する"""
        if self.voice_client:
            return self.bot.loop.create_task(self.voice_client.disconnect())
