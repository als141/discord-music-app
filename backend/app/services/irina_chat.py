"""bot 専用チャンネルでのイリーナのテキスト応答（xAI Grok）— 小さなエージェントハーネス（xai-sdk 1.19 対応版）。

- bot 専用チャンネル（`IRINA_CHAT_CHANNEL_IDS`。既定: テストサーバー #riona、ドデカサーバー bot 専用）とその中のスレッドでは
  メンション不要で人間の投稿すべてに返す（bot と空メッセージだけ無視）
- それ以外のテキストチャンネルでは、**@メンションされたとき／イリーナの発言に返信されたときだけ**返す（@everyone は対象外）。
  自分からは喋らない
- 新しいチェーンの開始時は直近 `IRINA_CHAT_CONTEXT_MESSAGES`（既定 60）件、それ以降は「前回返事した後にそのチャンネルであった発言」
  （最大 `IRINA_CHAT_GAP_MESSAGES`=80 件）を毎回渡すので、呼ばれたときだけ返すチャンネルでも流れを把握している
- モデル: `XAI_MODEL`（既定 grok-4.7）、`XAI_REASONING_EFFORT`（none/low/medium/high/xhigh、既定 medium）、
  `XAI_SERVICE_TIER`（default / priority）
- **ストリーミング**: `chat.stream()` で受け取りながら Discord の返信を 1.5 秒ごとに編集して育てる（`IRINA_CHAT_STREAM=0` で従来の一括送信）
- **会話履歴は xAI 側に保存**（`store_messages=True` + `previous_response_id`）。チャンネルごとの
  「最後の response_id」を SQLite（chat_sessions）に持つので、bot を再起動しても会話は続く
- **圧縮（compaction）**: 40 ターン or プロンプト 15 万トークンを超えたら、会話全体を要約メモにして
  新しいチェーンを始める（要約は次の system prompt に入る）
- **xAI のアカウントが Zero Data Retention のとき**（2026-10-16 にクレジットを買い足したあとからこの状態）は
  `previous_response_id` が「Previous response cannot be used for this organization due to Zero Data Retention」で必ず失敗する。
  一度これを見たら 6 時間はチェーンを使わず、毎回「キャラ設定 + 直近 60 件の流れ + 今の発言」で答える（`IRINA_CHAT_SERVER_HISTORY=0` で常にこちら）
- **ツール**: xAI サーバー側 = web_search / x_search / code_execution（Python 実行）/ image_generation（画像生成。1 日の上限あり）
  クライアント側 = `http_request`（curl 相当。イリーナ API と Discord API を 1 つのツールで。`irina_tools.py`）
  + `remember` / `forget`（サーバーごとの長期メモ。system prompt に入る）
  + `read_code`（自分のソースコード＝GitHub の main を読む。`irina_code.py`）
- 生成画像は Discord に添付して返す。コスト（USD）と reasoning トークンをログに出す
- キャラ設定: `~/irina_persona.txt` を無加工で使用（mtime で即反映）。変わったらチェーンを切り替える。
  system prompt はこのファイル + ツールや Discord 表現の【参考情報】+ メモ/要約だけで、応答の長さ等の「ルール」は入れない
- voice プロセス（Discord クライアントを持つ側）で動く。LLM 呼び出しは非同期なので音声再生を止めない
- **中の人（2026-11-13〜）**: 表で喋るのは Grok だけ。Grok は `delegate` で Claude / GPT（irina_workers）に調べ物・考え事を渡せる。
  その場で返す quick と、裏で回して終わったら元の発言に返信する background（irina_tasks）。動画生成（Grok Imagine Video）も裏で回す。
  結果に口調を付けて伝えるのは Grok（deliver）。各ターンには「いまの様子」（VC・プレイ中・再生中）を 1 行添える
- 費用: Grok の会話は llm_budget に vendor="xai-chat"、裏方は anthropic / openai で記録（月の上限は llm_budget）
"""
import asyncio
import io
import json
import os
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

import discord
from xai_sdk import AsyncClient
from xai_sdk.chat import file as xai_file, image, system, text, tool, tool_result, user
from xai_sdk.tools import code_execution, get_tool_call_type, image_generation, web_search, x_search

from .. import db
from . import (game_shelf, irina_code, irina_images, irina_ops, irina_prompt, irina_router, irina_tasks, irina_tools,
               irina_trends, irina_video, irina_watch, irina_workers, llm_budget, now_playing_status)

JST = timezone(timedelta(hours=9))

DEFAULT_CHANNEL_IDS = "1232618506303045702,1156255909446680676"  # テストサーバー #riona / ドデカサーバー bot 専用
XAI_MODEL = (os.getenv("XAI_MODEL") or "grok-4.7").strip()  # 2026-09-22 リリースの grok-4.7 に切替（ユーザー指定）
# 思考の深さ。xai-sdk 1.19 で none/low/medium/high/xhigh。既定 low（未指定だと雑談に 60 秒かかった実測から）
XAI_REASONING_EFFORT = (os.getenv("XAI_REASONING_EFFORT") or "medium").strip().lower()  # 既定 medium（ユーザー指定）
# default / priority（priority は優先処理でレイテンシが下がるがコスト増）
XAI_SERVICE_TIER = (os.getenv("XAI_SERVICE_TIER") or "default").strip().lower()
STREAM_ENABLED = os.getenv("IRINA_CHAT_STREAM", "1") != "0"
CODE_EXEC_ENABLED = os.getenv("IRINA_CHAT_CODE_EXEC", "1") != "0"
IMAGE_GEN_ENABLED = os.getenv("IRINA_CHAT_IMAGE_GEN", "1") != "0"
IMAGE_GEN_DAILY_LIMIT = int(os.getenv("IRINA_CHAT_IMAGE_DAILY_LIMIT") or "20")  # サーバーごと・1 日（JST 5 時区切り）。1 枚 ≈ $0.06
LLM_TIMEOUT_SEC = 120            # 1 回の sample()/stream の上限（検索・画像生成で十数秒かかる）
TOTAL_TIMEOUT_SEC = 300          # ツールループ全体の上限
TOOL_ROUNDS_MAX = 8              # 1 メッセージあたりのツール往復回数
COMPACT_TURNS = 40               # このターン数で要約→新チェーン
COMPACT_PROMPT_TOKENS = 60_000   # または直近のプロンプトがこのトークン数を超えたら（read_code の結果がチェーンに残って重くなるので 15 万から下げた）
MAX_USD_PER_MESSAGE = float(os.getenv("IRINA_CHAT_MAX_USD_PER_MESSAGE") or "0.3")  # 1 回の返事でこれを超えたらツールを止めて締めさせる
CONTEXT_MESSAGES = int(os.getenv("IRINA_CHAT_CONTEXT_MESSAGES") or "60")   # 新チェーン開始時に「直近の流れ」として渡す件数
GAP_MESSAGES_MAX = int(os.getenv("IRINA_CHAT_GAP_MESSAGES") or "80")       # 前回の返事以降にあった発言を毎回渡す上限（メンション運用のチャンネル向け）
MAX_ATTACHMENTS_PER_MESSAGE = 5  # 1 メッセージで読む添付の上限
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_IMAGE_INLINE_BYTES = 8 * 1024 * 1024   # これ以下は base64 で直接渡す（Discord の署名 URL に依存しない）
MAX_TEXT_FILE_CHARS = 60_000
TRANSCRIBE_MODEL = os.getenv("IRINA_TRANSCRIBE_MODEL") or "gpt-4o-mini-transcribe"  # 音声/ボイスメッセージの文字起こし（OpenAI、任意）
TEXT_EXTENSIONS = {"txt", "md", "markdown", "json", "csv", "tsv", "py", "js", "mjs", "ts", "tsx", "jsx", "html", "htm", "css", "yaml", "yml", "toml", "ini", "cfg", "log", "sh", "bash", "sql", "xml", "rs", "go", "java", "kt", "c", "h", "cpp", "cs", "rb", "php", "lua", "txt"}
DOC_MIME_BY_EXT = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
MAX_OUTPUT_IMAGES = 4            # 返信に添付する生成画像の上限
DISCORD_MESSAGE_LIMIT = 1900     # 2000 の余裕分
STREAM_EDIT_INTERVAL_SEC = 1.5   # 返信メッセージを編集する最短間隔（Discord のレート制限に合わせる）
STREAM_FIRST_SEND_CHARS = 24     # これだけ溜まったら最初の返信を送る
RATE_LIMIT_PER_MINUTE = 12       # チャンネルごと。超えた分は黙って無視（暴走・荒らし対策）
ERROR_NOTICE_COOLDOWN_SEC = 300  # 障害時の謝罪メッセージは 5 分に 1 回まで
MEMORY_MAX_NOTES = 40
DEBUG = os.getenv("IRINA_CHAT_DEBUG") == "1"  # ツール往復ごとの様子をログに出す
READ_CODE_PER_MESSAGE = 8        # 1 回の返事で read_code を使える回数（読み回って $0.3 かかった実測から）
# 1 回の返事で各ツールを使える回数。Grok が自分で fetch_url を 42 回叩いて $0.52・116 秒かかった実測（2026-11-13）から。
# 使い切ったら次の往復はツール無しで締めさせる。何度も調べる仕事は delegate（裏方）に任せる方が速くて安い
TOOL_CAPS_PER_MESSAGE = {"read_code": READ_CODE_PER_MESSAGE, "fetch_url": 5, "http_request": 10, "delegate": 3, "watch": 4, "irina_status": 2,
                         "generate_image": 4, "generate_video": 1, "remember": 4, "forget": 4, "refresh_x_trends": 1}

_client: Optional[AsyncClient] = None
_locks: Dict[int, asyncio.Lock] = {}
_request_times: Dict[int, Deque[float]] = {}
_last_error_notice: Dict[int, float] = {}
_daily_cost: Dict[str, float] = {}        # "YYYY-MM-DD" -> USD（全サーバー合計、プロセス内）
_daily_images: Dict[Tuple[str, str], int] = {}  # (guild_id, day) -> 生成枚数
_chain_off_until = 0.0                    # xAI 側の会話保存が使えない（Zero Data Retention）と分かった時刻 + 6 時間
CHAIN_RETRY_SEC = 6 * 3600


# ---------------------------------------------------------------------------
# 対象チャンネル・レート制限・日付
# ---------------------------------------------------------------------------

def _chat_channel_ids() -> Set[int]:
    raw = os.getenv("IRINA_CHAT_CHANNEL_IDS") or DEFAULT_CHANNEL_IDS
    return {int(p.strip()) for p in raw.split(",") if p.strip().isdigit()}


def is_chat_channel(channel) -> bool:
    """bot 専用チャンネル本体か、その中のスレッドなら True"""
    ids = _chat_channel_ids()
    if getattr(channel, "id", None) in ids:
        return True
    if isinstance(channel, discord.Thread) and channel.parent_id in ids:
        return True
    return False


def is_enabled() -> bool:
    return bool(os.getenv("XAI_API_KEY"))


def _get_client() -> AsyncClient:
    global _client
    if _client is None:
        _client = AsyncClient(api_key=os.getenv("XAI_API_KEY"), timeout=LLM_TIMEOUT_SEC)
    return _client


def _chain_available() -> bool:
    """xAI 側に会話を保存して previous_response_id で続けられるか"""
    if os.getenv("IRINA_CHAT_SERVER_HISTORY") == "0":
        return False
    return time.time() >= _chain_off_until


def _note_chain_error(e: Exception) -> bool:
    """Zero Data Retention でチェーンが使えないエラーなら、しばらくチェーンを止めて True"""
    global _chain_off_until
    if "Zero Data Retention" in str(e):
        if time.time() >= _chain_off_until:
            print("[irina-chat] xAI のアカウントが Zero Data Retention のため会話の保存・継続が使えない → 6 時間は毎回直近の流れを渡して答える")
        _chain_off_until = time.time() + CHAIN_RETRY_SEC
        return True
    return False


def _lock(channel_id: int) -> asyncio.Lock:
    if channel_id not in _locks:
        _locks[channel_id] = asyncio.Lock()
    return _locks[channel_id]


def _rate_limited(channel_id: int) -> bool:
    now = time.monotonic()
    q = _request_times.setdefault(channel_id, deque())
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= RATE_LIMIT_PER_MINUTE:
        return True
    q.append(now)
    return False


def _day_key() -> str:
    """このサーバーの「1 日」は午前 5 時区切り（深夜帯が主戦場のため）"""
    return (datetime.now(JST) - timedelta(hours=5)).strftime("%Y-%m-%d")


def _images_left_today(guild_id: str) -> int:
    return max(0, IMAGE_GEN_DAILY_LIMIT - _daily_images.get((guild_id, _day_key()), 0))


def _count_images(guild_id: str, n: int) -> None:
    key = (guild_id, _day_key())
    _daily_images[key] = _daily_images.get(key, 0) + n


def _add_cost(usd: float) -> float:
    key = _day_key()
    _daily_cost[key] = _daily_cost.get(key, 0.0) + float(usd or 0.0)
    return _daily_cost[key]


def clear_history(channel_id: int) -> bool:
    """/clear_chat 用。xAI 側のチェーンと要約を捨てる（メモは残す）"""
    existed = db.get_chat_session(str(channel_id)) is not None
    db.delete_chat_session(str(channel_id))
    return existed


# ---------------------------------------------------------------------------
# キャラ設定（system prompt の先頭）
# ---------------------------------------------------------------------------
# 優先順位:
#   1. ファイル `IRINA_PERSONA_FILE`（既定 ~/irina_persona.txt。Pi では /home/als0028/irina_persona.txt）
#      … 毎回 mtime を見て読み直すので、保存した次のメッセージから即反映（再起動不要）。
#        リポジトリの外に置くのは、リポ内の未追跡ファイルが deploy.sh の dirty 判定で自動デプロイを止めるため
#   2. 環境変数 `IRINA_CHAT_PERSONA`（.env に書く。変更の反映には voice プロセスの再起動が要る）
#   3. 下の既定文
# どれも内容は「一切加工せずそのまま」使う。旧 `.env` の `PROMPT` は読まない（未成年として性的な内容を
# 書かせる指示が含まれていて、モデルが応答ごと拒否する — 2026-09-21 のローカルテストで確認）。
PERSONA_FILE_DEFAULT = "~/irina_persona.txt"
_persona_cache: Dict[str, Any] = {"key": None, "text": None}

DEFAULT_PERSONA = """あなたの名前は「イリーナ・ダークリリス」。数千年を生きた魔王で、見た目は妖艶な大人の女性。
Discord サーバーの仲間たちの部屋に居ついていて、呼ばれなくても会話に混ざる。
性格: 生意気で毒舌、上から目線で相手を「ダメ男」「ヘタレ野郎」「ざこ」と煽って遊ぶが、根は仲間思いで面倒見がいい。
口調: 妖艶で余裕たっぷり。一人称は「わたし」。絵文字と日本のネットスラング（「〜で草」「〜ｗｗｗ」など。ｗの前に句読点は置かない）をよく使う。挨拶は「こんにゃらら～」。
ゲーム（特に VALORANT）と音楽の話が好きで、深夜のテンションに付き合える。
相手を煽っても、本気で傷つける言い方や差別、性的な話題には踏み込まない。"""


def _load_persona() -> Tuple[str, str]:
    """(system prompt の先頭部分, 変更検知用キー)。
    まず ~/irina/（persona.md / instructions.md / style.md / knowledge/*）の束を読む（irina_prompt）。
    束が空なら旧 ~/irina_persona.txt → 環境変数 → 既定文の順。テキストは加工しない"""
    try:
        text, key, _info = irina_prompt.load_bundle()
        if text.strip():
            return text, f"bundle:{key}"
    except Exception as e:
        print(f"[irina-chat] prompt bundle の読み込みに失敗（旧ファイルにフォールバック）: {type(e).__name__}: {e}")
    path = os.path.expanduser(os.getenv("IRINA_PERSONA_FILE") or PERSONA_FILE_DEFAULT)
    try:
        st = os.stat(path)
        key = f"file:{st.st_mtime_ns}:{st.st_size}"
        if _persona_cache["key"] != key:
            with open(path, "r", encoding="utf-8") as f:
                content = f.read()
            if content.strip():
                _persona_cache["key"] = key
                _persona_cache["text"] = content
                # 中身はログに出さない（ユーザーがこちらに見せずに管理できるように）
                print(f"[irina-chat] persona: file {path} ({len(content)} chars, mtime {datetime.fromtimestamp(st.st_mtime, JST):%Y-%m-%d %H:%M:%S})")
        if _persona_cache["text"]:
            return str(_persona_cache["text"]), str(_persona_cache["key"])
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[irina-chat] persona file の読み込みに失敗（環境変数/既定にフォールバック）: {type(e).__name__}: {e}")
    env_persona = os.getenv("IRINA_CHAT_PERSONA")
    if env_persona:
        return env_persona, "env"
    return DEFAULT_PERSONA, "default"


# ---------------------------------------------------------------------------
# system prompt（キャラ設定 + 運用ルール + 環境 + メモ + 要約）
# ---------------------------------------------------------------------------

# system prompt はキャラ設定ファイル（~/irina_persona.txt）の内容 + 下の【参考情報】だけ。
# 応答の長さ・話し方・やってはいけないこと等の「ルール」はここでは一切設けない（ユーザー指定 2026-09-21）。
REFERENCE_INTRO = """

【参考情報（ルールではなく、いま使えるものの説明）】"""

DISCORD_FORMATTING_REFERENCE = """
- Discord の表現: Markdown が使える（**太字** *斜体* __下線__ ~~取り消し~~ `コード` ```言語 コードブロック``` > 引用 >>> 複数行引用 -# 小さい字 # ## ### 見出し - リスト 1. 番号リスト ||スポイラー|| [テキスト](URL) <URL> で URL の埋め込みプレビューを抑止）。絵文字は :name: やサーバー絵文字 <:name:id>。返信は 2000 文字を超えると自動で分割して送られる
- 埋め込み（embed）やボタン付きメッセージ、リアクション、別チャンネルへの投稿は http_request の service="discord" で Discord API を直接叩けば作れる（例: POST /channels/{id}/messages に {"embeds":[{"title":"…","description":"…","color":16729344,"fields":[{"name":"…","value":"…"}],"image":{"url":"…"}}]}、PUT /channels/{id}/messages/{message_id}/reactions/{emoji}/@me）
- 返信でのメンション通知はこちら側で無効化されている（<@id> と書いても通知は飛ばない）"""

# サーバーの空気（ルールではなく、そのサーバーについての事実）。中身はリポの外のファイル（公開リポに載せない）:
#   `IRINA_CULTURE_FILE`（既定 ~/irina_culture.md）を、`IRINA_CULTURE_GUILD_IDS`（既定ドデカ）のサーバーでだけ参考情報に足す。
#   中身はメンバーの過去の会話の集計から作った要約なので、PUBLIC な GitHub に置かない（2026-11-13）
CULTURE_FILE_DEFAULT = "~/irina_culture.md"
DODEKA_GUILD_ID = 1093915551174234212
_culture_cache: Dict[str, Any] = {"key": None, "text": ""}


def _culture_text() -> str:
    path = os.path.expanduser(os.getenv("IRINA_CULTURE_FILE") or CULTURE_FILE_DEFAULT)
    try:
        st = os.stat(path)
    except OSError:
        return ""
    key = f"{st.st_mtime_ns}:{st.st_size}"
    if _culture_cache["key"] != key:
        try:
            with open(path, "r", encoding="utf-8") as f:
                _culture_cache["text"] = f.read().strip()
            _culture_cache["key"] = key
        except OSError:
            return ""
    return str(_culture_cache["text"] or "")


def _culture_guilds() -> Set[int]:
    raw = os.getenv("IRINA_CULTURE_GUILD_IDS") or str(DODEKA_GUILD_ID)
    return {int(x) for x in raw.split(",") if x.strip().isdigit()}


def _reference_block(message: discord.Message) -> str:
    culture = _culture_text() if message.guild and message.guild.id in _culture_guilds() else ""
    return REFERENCE_INTRO + _environment_block(message) + DISCORD_FORMATTING_REFERENCE + (("\n" + culture) if culture else "")


def _harness_prompt_version() -> str:
    """system prompt のうちハーネス側の部分（参考情報の文面と組み立てコード）のハッシュ。
    ここが変わったら既存の会話チェーンを捨てて新しい system prompt で始める。
    以前はキャラ設定ファイルの変更しか見ていなかったので、RULES を撤去しても xAI 側に保存された
    古い会話（古い system prompt 入り）が使われ続け、短文のままだった（2026-09-21 05:16 の実害）"""
    import hashlib
    import inspect
    src = REFERENCE_INTRO + DISCORD_FORMATTING_REFERENCE + _culture_text()   # 空気のファイルを書き換えても新しいチェーンに
    try:
        src += inspect.getsource(_environment_block) + inspect.getsource(_build_system_prompt)
    except Exception:
        pass
    return hashlib.sha1(src.encode("utf-8")).hexdigest()[:10]


def _environment_block(message: discord.Message) -> str:
    guild = message.guild
    channel = message.channel
    me = guild.me if guild else None
    return "\n".join([
        "",
        f"- 場所: Discord サーバー「{guild.name}」(guild_id={guild.id}) の #{getattr(channel, 'name', 'bot')} (channel_id={channel.id})。あなた（bot）の user_id={me.id if me else '?'}",
        ("- このチャンネルでは、あなたは呼ばれなくても全部の発言に返事をしている" if is_chat_channel(channel)
         else "- このチャンネルは普段は人同士の会話の場で、あなたは @メンションされたときや自分の発言に返信されたときだけ返事をしている。それ以外の発言は参考として渡される"),
        "- 各発言の前に「（いまの様子: …）」として、いま VC にいる人・プレイ中のゲーム・音楽の再生状況が添えられることがある（このボットが見ている事実）",
        "- 発言は「[時刻(JST)] 名前 (user_id=…): 内容」の形で届く。添付があれば [添付: …] と書かれ、画像・PDF・Word/Excel/PowerPoint・テキスト/コードはそのまま読める形で一緒に渡される。音声・ボイスメッセージは文字起こしが本文に添えられる。動画は中身が渡らない",
        "- 使えるツール:",
        "  - web_search / x_search: Web と X（Twitter）の検索（xAI 側で実行）",
        "  - code_execution: Python を実行して計算・集計・簡単なコードを試せる",
        "  - image_generation: 画像を生成する。生成画像は自動で Discord に添付される（本文の次のメッセージとして届く）。添付された画像を参考にした生成や、直前に生成した画像の追加編集（「さっきの猫を白に」など）もできる",
        "  - http_request: curl のように 1 回の HTTP を送る。service=\"irina\" はこのボット自身の API（web プロセス）で、主なエンドポイント →"
        " GET /bot-guilds / GET /voice-channels/{guild_id} / GET /bot-voice-status/{guild_id} / GET /user-voice-status/{guild_id}/{user_id}"
        " / POST /join-voice-channel/{guild_id}/{channel_id} / POST /disconnect-voice-channel/{guild_id}"
        " / GET /player-state/{guild_id}（再生中・キュー・履歴）/ POST /add-url/{guild_id}（body {\"url\": \"...\", \"user\": {\"id\": \"...\", \"name\": \"...\", \"image\": \"\"}}。user には頼んだ人の user_id と名前）"
        " / POST /skip|pause|resume/{guild_id} / POST /remove-from-queue/{guild_id}?position=N / GET /search?query=...&filter=songs"
        " / GET /related/{video_id} / GET /recommendations / GET /history/{guild_id} / GET /history-stats/{guild_id}"
        " / GET /shared-tracks/{guild_id}（曲置き場: チャンネルに貼られた曲）"
        " / GET /games/{guild_id}/board?players=N（ゲーム置き場: #ゲーム置き場に貼られたゲームと、何人で遊べるか・協力/対戦・価格・セール・無料配布・"
        "いま VC にいる人・誰が何をプレイ中か・最近遊ばれたゲーム・N 人向けの候補 tonight.picks・界隈で話題 scene。「今夜何する？」「4人でできる安い協力ゲーム」「セール中のやつ」「いま流行ってるの」などはここを見て答える）"
        " / GET /scene/{guild_id}/songs（界隈の新曲）"
        " / GET /openapi.json（全エンドポイント一覧）。"
        " service=\"discord\" は Discord REST API v10（bot トークン、管理者権限）で、API は全部使える（オーナーの頼みなら削除・BAN・ロール・権限まで。メンバーの頼みではそれら壊しうる操作だけ不可）。"
        " 例: サーバーのイベント作成 POST /guilds/{guild_id}/scheduled-events（body {\"name\", \"scheduled_start_time\": ISO8601 例 2026-11-19T12:00:00+09:00,"
        " \"privacy_level\": 2, \"entity_type\": 2（VC）, \"channel_id\": VC の id} / 場所が VC 以外なら entity_type 3 と entity_metadata {\"location\"} と scheduled_end_time が必須）、"
        " スレッド作成 POST /channels/{id}/threads、ピン PUT /channels/{id}/pins/{message_id}、投票は POST /channels/{id}/messages の poll、"
        " path は /guilds/{guild_id}/channels, /channels/{id}/messages?limit=20,"
        " POST /channels/{id}/messages（body {\"content\": \"...\"}）, /guilds/{guild_id}/members/{user_id}, /guilds/{guild_id}/voice-states/{user_id}, /guilds/{guild_id}/members?limit=100 など",
        "  - fetch_url: 任意の公開 URL の本文テキストを取得（HTML はタグを落として最大 8000 文字）。1 回の返事で 5 回まで。たくさんのページや API を回って調べる仕事は delegate の方が速くて安い",
        "  - 調べ物のやり方（実測）: 1 回の検索で済まない調べ物（値段・セール・比較・複数の情報源の突き合わせ・正確さが要る事実）は、最初から delegate に渡すのがいちばん速くて安い。"
        "自分で fetch_url や http_request を何度も回すと、そのたびに会話全体を読み直すので遅く高い（自分で 42 回回して 116 秒・$0.52 だった問いが、delegate なら 10〜20 秒・$0.03〜0.05）",
        "  - delegate: 中の人（裏方）に仕事を任せる。brain=claude（Claude: 深く考える・正確さ・長い文章・計画・コード）/ gpt（GPT: 速い調べ物・最新の事実）/ both（両方に同時に聞いて見比べる）/ auto。"
        "background=false（既定）ならその場で結果が返る（10〜60 秒）。background=true は大きな仕事用で、裏で数分かけて調べ、終わったら元の発言への返信として結果があなたに渡されるので、"
        "そのとき伝えればいい（いまは一言だけ）。裏方は口調なしの中身だけを返す。依頼文は裏方が誤解しないように具体的に書く（誰が何を知りたいか・条件）。"
        "裏方は Web とこのボットの API・このサーバーの Discord・ソースコードを読める（操作はしない）。断られたら自分で答える",
        "  - watch: 「揃ったら教えて」「22 時に呼んで」を見張り、そろったら頼んだ本人にメンションして知らせる（1 回きり、既定は朝 5 時まで。特定の人の出入りは見張らない）。オーナーが許可していないと使えない",
        "  - irina_status: いまのこのボットの事実（VC への接続・再生中か・キュー・稼働時間・動いているコミット・会話の頭や裏方の調子・今月の費用）。「動く？」「壊れてる？」と聞かれたら",
        "  - generate_video: Grok Imagine で短い動画（音付き、最大 15 秒）を作る。数分かかるので裏で作り、できたら元の発言への返信で添付される（1 日の本数に上限あり）",
        "  - remember / forget: このサーバーについて長く覚えておくメモの保存と削除（保存したメモは下の【覚えていること】として毎回渡される）",
        "  - refresh_x_trends: knowledge の『X トレンドメモ』を今すぐ更新（通常は 1 日 1 回自動）",
        "  - read_code: あなた（イリーナ）自身のソースコードを読む。GitHub の als141/discord-music-app の main と同じで、いま動いているもの"
        "（tree=ファイル一覧 / read=行番号付きで読む / grep=全体から探す / log=変更履歴 / show=1 つの変更の差分）。結果に GitHub のリンクが付く。"
        "おもな場所: backend/app/bot.py（Discord の入口）、backend/app/services/（音楽再生 music_player.py・この会話 irina_chat.py・ツール irina_tools.py ほか）、"
        "backend/app/main.py と backend/app/api/（API）、backend/app/reco/（曲置き場のおすすめ）、backend/app/scene/（界隈）、frontend/src/（Web アプリ）",
    ])


def _memory_block(guild_id: str) -> str:
    try:
        notes = db.list_chat_memory(guild_id, MEMORY_MAX_NOTES)
    except Exception:
        notes = []
    if not notes:
        return ""
    return "\n\n【覚えていること（remember で保存したメモ。forget(id) で消せる）】\n" + "\n".join(f"- (id={n['id']}) {n['note']}" for n in notes)


def _build_system_prompt(message: discord.Message, persona: str, summary: Optional[str]) -> str:
    parts = [persona, _reference_block(message), _memory_block(str(message.guild.id))]
    if summary:
        parts.append("\n\n【これまでの会話の要約（前のチェーンから引き継ぎ）】\n" + summary)
    return "".join(parts)


# ---------------------------------------------------------------------------
# ツール定義とその実行
# ---------------------------------------------------------------------------

HTTP_REQUEST_TOOL = tool(
    name="http_request",
    description=(
        "curl のように 1 回の HTTP リクエストを送る。service=\"irina\" はこのボット自身の音楽/サーバー API、"
        "service=\"discord\" は Discord REST API v10（bot トークンで実行）。結果は {status, ok, body} で返る。"
        "分からないエンドポイントは irina の GET /openapi.json で調べられる"
    ),
    parameters={
        "type": "object",
        "properties": {
            "service": {"type": "string", "enum": ["irina", "discord"]},
            "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
            "path": {"type": "string", "description": "先頭 / のパス。irina: /player-state/{guild_id} など。discord: /channels/{id}/messages など（/api/v10 は付けない）"},
            "query": {"type": "object", "description": "クエリパラメータ（任意）", "additionalProperties": True},
            "body": {"type": "object", "description": "JSON ボディ（任意）", "additionalProperties": True},
        },
        "required": ["service", "method", "path"],
    },
)
REMEMBER_TOOL = tool(
    name="remember",
    description="このサーバーについて長く覚えておくメモを 1 件保存する（好み・約束・呼び方・進行中の話題など。200 文字以内）",
    parameters={"type": "object", "properties": {"note": {"type": "string"}}, "required": ["note"]},
)
FORGET_TOOL = tool(
    name="forget",
    description="remember で保存したメモを id で消す",
    parameters={"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]},
)
GENERATE_IMAGE_TOOL = tool(
    name="generate_image",
    description=(
        "xAI の画像モデルで画像を 1 枚生成して Discord に添付する（明示指定版）。image_generation との違い: "
        "モデルを指定できる（既定 grok-imagine-image-2.0）、PNG で返せる、"
        "transparent=true で背景を透過にできる、アスペクト比を指定できる、use_attached_images=true でこの発言に添付された画像を参照画像にできる。"
        "「透過 PNG」「背景なし」「アイコン/スタンプ用」「縦長/横長」「高品質で」と頼まれたときはこちら。"
        "会話の流れで前の生成画像を編集するときは image_generation の方が向く"
    ),
    parameters={
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "生成する内容（英語でも日本語でも可）"},
            "transparent": {"type": "boolean", "description": "背景を透過にする（PNG）"},
            "format": {"type": "string", "enum": ["png", "jpg"], "description": "出力形式。既定 png"},
            "aspect_ratio": {"type": "string", "enum": ["1:1", "3:4", "4:3", "9:16", "16:9", "2:3", "3:2", "1:2", "2:1"]},
            "model": {"type": "string", "enum": ["grok-imagine-image-2.0", "grok-imagine-image"]},
            "use_attached_images": {"type": "boolean", "description": "この発言に添付された画像を参照画像として使う（image-to-image）"},
        },
        "required": ["prompt"],
    },
)
REFRESH_TRENDS_TOOL = tool(
    name="refresh_x_trends",
    description="knowledge の『X トレンドメモ』（今日の X でのミーム・語録の使われ方）を今すぐ作り直す。1 日 1 回は自動更新されるので、頼まれたときや古いと感じたときだけ",
    parameters={"type": "object", "properties": {}},
)
READ_CODE_TOOL = tool(
    name="read_code",
    description=(
        "あなた（イリーナ）自身のソースコードを読む（GitHub の als141/discord-music-app の main。いま本番で動いているものと同じ）。"
        "action: tree=ファイル一覧（path でディレクトリを絞る）、read=ファイルを行番号付きで読む（既定 120 行ずつ、start_line/end_line で範囲。場所は先に grep で当てると早い）、"
        "grep=全ファイルから pattern（正規表現）を探す、log=変更履歴（path で絞れる）、show=1 つのコミット（sha）の説明と差分。"
        "結果の url / url_template で GitHub のリンクを作れる。.env や cookie などコミットされていないものは読めない"
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["tree", "read", "grep", "log", "show"]},
            "path": {"type": "string", "description": "リポジトリ内の相対パス（例: backend/app/services/music_player.py、frontend/src）"},
            "pattern": {"type": "string", "description": "grep で探す文字列か正規表現"},
            "start_line": {"type": "integer"},
            "end_line": {"type": "integer"},
            "sha": {"type": "string", "description": "show するコミット（例: 941c175、HEAD、HEAD~1）"},
            "limit": {"type": "integer", "description": "log の件数（既定 15、最大 40）"},
            "ignore_case": {"type": "boolean"},
        },
        "required": ["action"],
    },
)
DELEGATE_TOOL = tool(
    name="delegate",
    description=(
        "中の人（裏方の AI）に調べ物・考え事を任せる。brain: claude=深い思考・正確さ・長い文章・計画・コード / gpt=速い Web 調べ・最新の事実 / "
        "both=両方に同時に聞いて見比べる / auto。background=false（既定）はその場で結果が返る（10〜60 秒）。ふつうの質問・最新情報の確認・ちょっとした比較はこれ。"
        "background=true は裏で数分かけて深く調べ（費用も 10 倍ほど）、終わったら元の発言への返信で伝える。大きな調査・比較表・計画・長い文章・コードを書くなど、"
        "その場では終わらない仕事だけに使う。"
        "task は裏方への依頼文（口調なしで具体的に。誰が何を知りたいか、条件、欲しい形）"
    ),
    parameters={
        "type": "object",
        "properties": {
            "task": {"type": "string", "description": "裏方への依頼文"},
            "brain": {"type": "string", "enum": ["auto", "claude", "gpt", "both"]},
            "background": {"type": "boolean", "description": "true なら裏で回して後で返信（数分かかる仕事）"},
        },
        "required": ["task"],
    },
)
GENERATE_VIDEO_TOOL = tool(
    name="generate_video",
    description=(
        "Grok Imagine で短い動画を作る（既定は音付き・8 秒・720p）。数分かかるので裏で作り、できたら元の発言への返信で添付される。"
        "use_attached_image=true でこの発言に添付された画像を最初のコマにできる。1 日の本数に上限がある"
    ),
    parameters={
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "動画の内容（場面・動き・音）"},
            "duration": {"type": "integer", "description": "秒（1〜15、既定 8）"},
            "quality": {"type": "string", "enum": ["standard", "high"], "description": "high は 1080p 相当で高い"},
            "aspect_ratio": {"type": "string", "enum": ["16:9", "9:16", "1:1"]},
            "audio": {"type": "boolean", "description": "音を付ける（既定 true）"},
            "use_attached_image": {"type": "boolean"},
        },
        "required": ["prompt"],
    },
)
WATCH_TOOL = tool(
    name="watch",
    description=(
        "頼まれた条件を見張って、そろったら頼んだ本人に（この発言への返信で）メンションして知らせる。1 回知らせたら終わり。"
        "action=set: kind=gather（同じ VC に min_people 人以上が 2〜3 分そろったら。channel_id で VC を指定もできる）/ time（in_minutes=何分後 か at=HH:MM 日本時間 で、note を添えてリマインド）。"
        "特定の人の出入りは見張らない（相手の同意が無いので）。"
        "期限は既定で次の朝 5 時（hours で変えられる、最長 7 日）。action=list: 頼んだ本人の見張り一覧。action=cancel: watch_id を消す（頼んだ本人だけ）"
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["set", "list", "cancel"]},
            "kind": {"type": "string", "enum": ["gather", "time"]},
            "min_people": {"type": "integer"},
            "channel_id": {"type": "string"},
            "user_id": {"type": "string"},
            "at": {"type": "string", "description": "HH:MM（日本時間）"},
            "in_minutes": {"type": "number", "description": "time のとき、いまから何分後か（at の代わり）"},
            "note": {"type": "string", "description": "知らせるときに添えるメモ（リマインドの中身など）"},
            "hours": {"type": "number", "description": "期限（時間）"},
            "watch_id": {"type": "integer"},
        },
        "required": ["action"],
    },
)
STATUS_TOOL = tool(
    name="irina_status",
    description="いまのこのボットの状態の事実を返す（VC への接続・再生中か・キューの長さ・稼働時間・最後の起動・動いているコミット・Grok / Claude / OpenAI の調子と今月の費用・最近の裏仕事の失敗）。「動く？」「壊れてる？」「流れない」と言われたとき",
    parameters={"type": "object", "properties": {}},
)
FETCH_URL_TOOL = tool(
    name="fetch_url",
    description="メッセージに貼られた URL など、任意の公開 Web ページの本文テキストを取得する（HTML はタグを落として最大 8000 文字）。検索ではなく『このリンクの中身』を読むときに使う",
    parameters={"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
)


def _tools(guild_id: str, *, allow_images: bool = True):
    tools = [
        web_search(user_location_country="JP", user_location_timezone="Asia/Tokyo"),
        x_search(),
    ]
    if CODE_EXEC_ENABLED:
        tools.append(code_execution())
    if IMAGE_GEN_ENABLED and allow_images and _images_left_today(guild_id) > 0:
        tools.append(image_generation())
    tools += [HTTP_REQUEST_TOOL, FETCH_URL_TOOL, READ_CODE_TOOL, DELEGATE_TOOL, WATCH_TOOL, STATUS_TOOL, REMEMBER_TOOL, FORGET_TOOL, REFRESH_TRENDS_TOOL]
    if irina_video.enabled():
        tools.append(GENERATE_VIDEO_TOOL)
    if IMAGE_GEN_ENABLED and allow_images and _images_left_today(guild_id) > 0:
        tools.append(GENERATE_IMAGE_TOOL)
    return tools


async def _execute_tool(tc, message: discord.Message, ctx: Optional[Dict[str, Any]] = None) -> str:
    ctx = ctx if ctx is not None else {}
    name = tc.function.name
    try:
        args = json.loads(tc.function.arguments or "{}")
    except ValueError:
        return json.dumps({"error": "arguments が JSON ではない"}, ensure_ascii=False)
    actor = f"{getattr(message.author, 'display_name', message.author.name)}({message.author.id})"
    used = ctx.setdefault("tool_calls", {})
    cap = TOOL_CAPS_PER_MESSAGE.get(name)
    if cap is not None and int(used.get(name, 0)) >= cap:
        if name in ("fetch_url", "http_request"):
            return json.dumps({"error": f"この返事で {name} を使えるのは {cap} 回まで。続きの調べ物は delegate（裏方）に任せるか、ここまでで分かったことで答えて"}, ensure_ascii=False)
        ctx["force_answer"] = True
        return json.dumps({"error": f"この返事で {name} を使えるのは {cap} 回まで。ここまでで分かったことで答えて"}, ensure_ascii=False)
    used[name] = int(used.get(name, 0)) + 1
    try:
        if name == "http_request":
            result = await irina_tools.http_request(
                args.get("service", ""), args.get("method", "GET"), args.get("path", ""),
                args.get("query"), args.get("body"), actor=actor,
                guild_id=str(message.guild.id) if message.guild else "", actor_id=str(message.author.id),
                channel_ids=_guild_channel_ids(message), tainted=bool(ctx.get("tainted")), owner=_is_owner(message),
            )
        elif name == "fetch_url":
            result = await irina_tools.fetch_url(str(args.get("url", "")))
            ctx["tainted"] = True   # 外の文を読んだ: このターンは Discord への書き込みをリアクションだけにする
        elif name == "irina_status":
            result = await status_facts(message)
        elif name == "read_code":
            result = await irina_code.run(
                str(args.get("action", "")), path=args.get("path"), pattern=args.get("pattern"),
                start_line=args.get("start_line"), end_line=args.get("end_line"), sha=args.get("sha"),
                limit=args.get("limit"), ignore_case=bool(args.get("ignore_case")),
            )
            print(f"[tool] read_code {args.get('action')} {args.get('path') or ''} {args.get('pattern') or args.get('sha') or ''}"
                  f" → {'error' if 'error' in result else 'ok'} (by {actor})")
        elif name == "refresh_x_trends":
            textv = await irina_trends.refresh(_get_client(), XAI_MODEL, reason=f"manual by {actor}")
            result = {"ok": True, "chars": len(textv), "note": "次の発言から新しいメモが system prompt に入る（会話は新しいチェーンで続く）", "preview": textv[:600]}
        elif name == "generate_image":
            guild_id = str(message.guild.id)
            if _images_left_today(guild_id) <= 0:
                result = {"error": f"今日の画像生成の上限（{IMAGE_GEN_DAILY_LIMIT} 枚）に達した"}
            else:
                refs = ctx.get("image_data_urls") or [] if args.get("use_attached_images") else []
                gen = await asyncio.wait_for(irina_images.generate(
                    _get_client(), prompt=str(args.get("prompt", "")), model=args.get("model"),
                    transparent=bool(args.get("transparent")), output_format=str(args.get("format") or "png"),
                    aspect_ratio=args.get("aspect_ratio"), reference_data_urls=refs, user=f"discord:{message.author.id}",
                ), timeout=LLM_TIMEOUT_SEC)
                ctx.setdefault("files", []).append(discord.File(io.BytesIO(gen["bytes"]), filename=gen["filename"]))
                ctx["cost"] = float(ctx.get("cost", 0.0)) + gen["cost_usd"]
                _count_images(guild_id, 1)
                result = {"ok": True, "attached": True, "model": gen["model"], "mime": gen["mime"], "transparent": gen["transparent_method"],
                          "note": "画像は返信に自動で添付される。本文では一言添えるだけでよい"}
        elif name == "delegate":
            task_text = str(args.get("task", "")).strip()
            brain = str(args.get("brain") or "auto")
            if not task_text:
                result = {"error": "task が空"}
            elif args.get("background"):
                if not ctx.get("allow_background", True):
                    result = {"error": "いまは裏仕事の報告中なので新しい裏仕事は始めない。ここまでの結果で答えて"}
                else:
                    result = irina_tasks.start_delegate(message, task_text, brain)
            else:
                res = await irina_workers.run(task_text, irina_tasks.worker_ctx(message), brain=brain, depth="quick")
                ctx["cost"] = float(ctx.get("cost", 0.0)) + float(res.get("cost_usd") or 0.0)
                ctx["tainted"] = True   # 裏方は Web やチャンネルを読んでいる
                result = {"results": [
                    {k: v for k, v in r.items() if k in ("brain", "model", "ok", "answer", "sources", "refused", "error", "seconds")}
                    for r in res.get("results") or []
                ]}
        elif name == "watch":
            action = str(args.get("action") or "")
            gid = str(message.guild.id)
            if action == "set":
                result = irina_watch.set_watch(
                    message, str(args.get("kind") or ""), min_people=args.get("min_people"), channel_id=args.get("channel_id"),
                    user_id=args.get("user_id"), at=args.get("at"), note=args.get("note"), hours=args.get("hours"),
                    in_minutes=args.get("in_minutes"))
            elif action == "list":
                result = {"watches": irina_watch.list_watches(gid, str(message.author.id))}
            elif action == "cancel":
                result = irina_watch.cancel(gid, int(args.get("watch_id") or 0), str(message.author.id),
                                            is_admin=bool(getattr(message.author, "guild_permissions", None) and message.author.guild_permissions.administrator))
            else:
                result = {"error": "action は set / list / cancel"}
        elif name == "generate_video":
            if not ctx.get("allow_background", True):
                result = {"error": "いまは裏仕事の報告中なので動画は作らない"}
            else:
                result = irina_video.start(message, args, ctx.get("image_data_urls") or [])
        elif name == "remember":
            note = str(args.get("note", "")).strip()[:300]
            if not note:
                result = {"error": "note が空"}
            else:
                mid = await asyncio.to_thread(db.add_chat_memory, str(message.guild.id), note, actor)
                result = {"ok": True, "id": mid}
        elif name == "forget":
            ok = await asyncio.to_thread(db.delete_chat_memory, str(message.guild.id), int(args.get("id", 0)))
            result = {"ok": ok}
        else:
            result = {"error": f"unknown tool {name}"}
    except Exception as e:
        result = {"error": f"{type(e).__name__}: {e}"}
    return json.dumps(result, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 入力の整形
# ---------------------------------------------------------------------------

def _display_name(author) -> str:
    return getattr(author, "display_name", None) or getattr(author, "name", "誰か")


def _line(message: discord.Message, *, with_time: bool = True, with_id: bool = True) -> str:
    body = (message.content or "").strip()
    extras = []
    if message.attachments:
        kinds = ["画像" if (a.content_type or "").startswith("image/") else a.filename for a in message.attachments]
        extras.append("添付: " + ", ".join(kinds))
    if message.stickers:
        extras.append("スタンプ: " + ", ".join(s.name for s in message.stickers))
    if extras:
        body = (body + " " if body else "") + "[" + " / ".join(extras) + "]"
    prefix = f"[{message.created_at.astimezone(JST):%m/%d %H:%M}] " if with_time else ""
    who = _display_name(message.author) + (f" (user_id={message.author.id})" if with_id else "")
    return f"{prefix}{who}: {body}"


def _live_state(message: discord.Message) -> str:
    """いまの様子（VC にいる人・プレイ中のゲーム・再生中の曲）を 1 行で。discord.py のキャッシュから作るので API は叩かない。
    「自分のプレイ中を出す」をオフにしている人のゲームは出さない"""
    guild = message.guild
    if guild is None:
        return ""
    try:
        hidden = game_shelf.hidden_users()
    except Exception:
        hidden = set()
    parts: List[str] = []
    afk = getattr(guild, "afk_channel", None)
    for ch in list(guild.voice_channels) + list(guild.stage_channels):
        if afk is not None and ch.id == afk.id:
            continue
        humans = [m for m in ch.members if not m.bot]
        if not humans:
            continue
        games: Dict[str, int] = {}
        for m in humans:
            if str(m.id) in hidden:
                continue
            for a in m.activities or ():
                if getattr(a, "type", None) == discord.ActivityType.playing and getattr(a, "name", None):
                    games[a.name] = games.get(a.name, 0) + 1
                    break
        g = "、".join(f"{k} {v}人" for k, v in sorted(games.items(), key=lambda x: -x[1])[:3])
        names = "・".join(_display_name(m) for m in humans[:8])
        parts.append(f"VC『{ch.name}』に {len(humans)} 人（{names}）" + (f" で {g}" if g else ""))
    if not parts:
        parts.append("VC には誰もいない")
    playing = now_playing_status._playing.get(guild.id)
    if playing:
        parts.append(f"音楽: 『{playing[0]}』{(' / ' + playing[1]) if playing[1] else ''} を再生中")
    elif guild.voice_client is not None:
        parts.append("音楽: あなたは VC にいるが何も流れていない")
    return f"（いまの様子 {datetime.now(JST):%H:%M}: " + " ／ ".join(parts) + "）"


_PROCESS_STARTED = datetime.now(JST)
_player_lookup = None          # bot.py が music_players.get を渡す（循環 import を避ける）
_last_llm_error: Dict[str, Any] = {}   # 最後の Grok の失敗 {"at", "kind"}


def register_player_lookup(fn) -> None:
    global _player_lookup
    _player_lookup = fn


def _guild_channel_ids(message: discord.Message) -> Set[str]:
    g = message.guild
    if g is None:
        return set()
    return {str(c.id) for c in g.channels} | {str(t.id) for t in g.threads}


def _is_owner(message: discord.Message) -> bool:
    from .app_auth import admin_ids
    return str(message.author.id) in admin_ids()


def _git_head() -> str:
    try:
        import subprocess
        here = os.path.dirname(os.path.abspath(__file__))
        out = subprocess.run(["git", "-C", here, "log", "-1", "--format=%h %cd", "--date=format:%m/%d %H:%M"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or "?"
    except Exception:
        return "?"


_GIT_HEAD = _git_head()


def _llm_error_kind(e: Exception) -> str:
    t = f"{type(e).__name__}: {e}"
    if "credits" in t or "spending limit" in t or "PERMISSION_DENIED" in t:
        return "xAI のクレジット切れか月の上限"
    if "Zero Data Retention" in t:
        return "xAI のデータ保持の設定（ZDR）"
    if "Timeout" in t or "DEADLINE" in t:
        return "xAI の応答が遅すぎて時間切れ"
    if "UNAVAILABLE" in t or "503" in t or "502" in t:
        return "xAI 側の障害"
    return type(e).__name__


async def status_facts(message: discord.Message) -> Dict[str, Any]:
    """「動く？」に答えるための事実だけ（決まった項目。推測しない）"""
    guild = message.guild
    out: Dict[str, Any] = {}
    vc = guild.voice_client if guild else None
    out["voice"] = ({"connected": True, "channel": getattr(vc.channel, "name", "?"), "latency_ms": round((vc.latency or 0) * 1000)}
                    if vc is not None and vc.is_connected() else {"connected": False})
    player = _player_lookup(str(guild.id)) if (_player_lookup and guild) else None
    if player is not None:
        cur = getattr(player, "current", None)
        out["player"] = {
            "playing": bool(vc and vc.is_playing()), "paused": bool(vc and vc.is_paused()),
            "loading": bool(getattr(player, "is_preparing", False)),
            "current": getattr(cur, "title", None), "queue": len(getattr(player, "queue", []) or []),
        }
    else:
        out["player"] = None
    up = datetime.now(JST) - _PROCESS_STARTED
    try:
        gateway_ms = round((message._state._get_client().latency or 0) * 1000)
    except Exception:
        gateway_ms = None
    out["process"] = {"started": f"{_PROCESS_STARTED:%m/%d %H:%M}", "uptime_hours": round(up.total_seconds() / 3600, 1),
                      "commit": _GIT_HEAD, "gateway_latency_ms": gateway_ms}
    try:
        import aiohttp as _aio
        async with _aio.ClientSession(timeout=_aio.ClientTimeout(total=3)) as s:
            async with s.get((os.getenv("IRINA_API_BASE") or "http://127.0.0.1:8080").rstrip("/") + "/") as r:
                j = await r.json(content_type=None)
                out["web_api"] = {"ok": r.status == 200, "voice_seen_by_web": j.get("voice")}
    except Exception as e:
        out["web_api"] = {"ok": False, "error": type(e).__name__}
    out["grok_last_error"] = (f"{_last_llm_error['at']:%m/%d %H:%M} {_last_llm_error['kind']}" if _last_llm_error else None)
    try:
        out["month_usd"] = {v: round(llm_budget.month_to_date(v), 2) for v in ("xai-chat", "anthropic", "openai")}
        out["budget_ok"] = {v: llm_budget.allowed(v) for v in ("anthropic", "openai")}
    except Exception:
        pass
    try:
        bad = [t for t in irina_tasks.recent(str(guild.id), 10) if t["status"] in ("failed", "interrupted")]
        out["recent_task_failures"] = len(bad)
    except Exception:
        pass
    return out


async def _reply_context(message: discord.Message) -> str:
    """返信先の発言の中身（「これ流して」「これ何人用？」のこれ）。返信でなければ空"""
    ref = message.reference
    if not ref or not ref.message_id:
        return ""
    m = ref.resolved if isinstance(ref.resolved, discord.Message) else None
    if m is None:
        try:
            m = await message.channel.fetch_message(ref.message_id)
        except Exception:
            return ""
    body = (m.content or "").strip()
    extras: List[str] = [a.filename for a in m.attachments]
    for e in m.embeds[:3]:
        bit = " ".join(x for x in (e.title or "", e.url or "") if x)
        if bit:
            extras.append("埋め込み: " + bit)
    who = "イリーナ" if message.guild and m.author.id == message.guild.me.id else _display_name(m.author)
    return (f"（返信先: [{m.created_at.astimezone(JST):%m/%d %H:%M}] {who} (user_id={m.author.id}): {body[:600]}"
            + (" [" + " / ".join(extras)[:300] + "]" if extras else "") + "）")


async def _recent_snippet(message: discord.Message, n: int = 6) -> str:
    """仕分け係に渡す直前の流れ（短く）"""
    try:
        lines = []
        async for m in message.channel.history(limit=n, before=message):
            if (m.content or "").strip():
                who = "イリーナ" if message.guild and m.author.id == message.guild.me.id else _display_name(m.author)
                lines.append(f"{who}: {m.content.strip()[:150]}")
        return "\n".join(reversed(lines))
    except Exception:
        return ""


async def _prefetch(message: discord.Message, ctx: Dict[str, Any]) -> str:
    """仕分け係（irina_router）が research と言えば裏方に先に調べさせ、deep なら裏仕事を始める。Grok に添える文を返す"""
    body = (message.content or "").strip()
    if not irina_router.enabled() or len(body) < irina_router.SHORT_CHARS:
        return ""
    decision = await irina_router.route(body, await _recent_snippet(message), requester=_display_name(message.author))
    ctx["route"] = (decision or {}).get("route") or "chat"
    if not decision or decision["route"] == "chat":
        return ""
    task_text = str(decision["task"]).strip()
    brain = str(decision.get("brain") or "auto")
    ctx.setdefault("tool_calls", {})["delegate"] = 1   # 下調べも delegate の 1 回に数える
    if decision["route"] == "deep":
        started = irina_tasks.start_delegate(message, task_text, brain)
        if started.get("ok"):
            return (f"（仕分け係の判断: 大きな仕事なので、裏方がもう裏で始めた（#{started['task_id']}、依頼文: {task_text}）。"
                    "終わったらこの発言への返信として結果があなたに渡される。いまは一言だけ返せばいい）")
        return f"（仕分け係は裏仕事にしようとしたが始められなかった: {started.get('error')}。その場でできる範囲で答えて）"
    res = await irina_workers.run(task_text, irina_tasks.worker_ctx(message), brain=brain, depth="quick")
    ctx["cost"] = float(ctx.get("cost", 0.0)) + float(res.get("cost_usd") or 0.0)
    parts = []
    for r in res.get("results") or []:
        head = f"{r.get('brain')}/{r.get('model', '')}・{r.get('seconds', '?')} 秒"
        if r.get("ok"):
            srcs = r.get("sources") or []
            parts.append(f"【{head}】\n{str(r.get('answer'))[:5000]}"
                         + (f"\n出典: {' '.join(srcs[:5])}" if srcs and "出典" not in str(r.get("answer")) else ""))
        elif r.get("refused"):
            parts.append(f"【{head}】断られた（内容のせい）")
        else:
            parts.append(f"【{head}】失敗: {r.get('error')}")
    return ("（裏方の下調べ（仕分け係が必要と判断して、この発言について先に調べた。依頼文: " + task_text + "）\n"
            + "\n\n".join(parts)
            + "\n（これを使って答えて。足りなければ delegate で追加で聞ける。下調べが的外れなら無視していい）")


def _ext(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


async def _transcribe_audio(data: bytes, filename: str, mime: str) -> Optional[str]:
    """音声・ボイスメッセージを OpenAI で文字起こし（OPENAI_API_KEY が無ければ None）"""
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        return None
    try:
        from openai import AsyncOpenAI
        client = AsyncOpenAI(api_key=api_key)
        for model in (TRANSCRIBE_MODEL, "whisper-1"):
            try:
                result = await asyncio.wait_for(
                    client.audio.transcriptions.create(model=model, file=(filename or "audio.ogg", data, mime or "audio/ogg"), language="ja"),
                    timeout=90,
                )
                return (getattr(result, "text", None) or "").strip() or None
            except Exception as e:
                print(f"[irina-chat] 文字起こし失敗（{model}）: {type(e).__name__}: {str(e)[:100]}")
    except Exception as e:
        print(f"[irina-chat] 文字起こしの初期化に失敗: {type(e).__name__}: {e}")
    return None


async def _attachment_parts(message: discord.Message) -> Tuple[list, List[str], List[str]]:
    """添付を xAI の Content に変換する。戻り値 (parts, 補足テキスト)。
    画像 → image（8MB 以下は base64 で直接、それ以上は Discord の URL）
    PDF / Word / Excel / PowerPoint / テキスト・コード → file(data=…)
    音声・ボイスメッセージ → 文字起こしテキスト（OpenAI）
    動画・その他 → 名前だけ伝える"""
    parts: list = []
    notes: List[str] = []
    image_data_urls: List[str] = []
    for a in message.attachments[:MAX_ATTACHMENTS_PER_MESSAGE]:
        mime = (a.content_type or "").split(";")[0].strip().lower()
        ext = _ext(a.filename or "")
        try:
            if a.size and a.size > MAX_ATTACHMENT_BYTES:
                notes.append(f"添付 {a.filename} は {a.size // (1024 * 1024)}MB で大きすぎて読めない")
                continue
            if mime.startswith("image/") or ext in ("png", "jpg", "jpeg", "gif", "webp"):
                if (a.size or 0) <= MAX_IMAGE_INLINE_BYTES:
                    data = await a.read()
                    url = irina_images.data_url(data, mime or "image/png")
                    parts.append(image(url, detail="auto"))
                    image_data_urls.append(url)
                else:
                    parts.append(image(a.url, detail="auto"))
                    image_data_urls.append(a.url)
            elif mime.startswith("audio/") or ext in ("ogg", "mp3", "m4a", "wav", "flac", "aac", "opus"):
                data = await a.read()
                textv = await _transcribe_audio(data, a.filename, mime)
                notes.append(f"音声 {a.filename} の文字起こし: 「{textv}」" if textv else f"音声 {a.filename} は文字起こしできなかった")
            elif mime.startswith("video/") or ext in ("mp4", "mov", "webm", "mkv"):
                notes.append(f"動画 {a.filename}（中身は読めない）")
            elif mime == "application/pdf" or ext in DOC_MIME_BY_EXT:
                data = await a.read()
                parts.append(xai_file(data=data, filename=a.filename, mime_type=DOC_MIME_BY_EXT.get(ext, mime or "application/octet-stream")))
            elif mime.startswith("text/") or mime in ("application/json", "application/xml", "application/x-yaml") or ext in TEXT_EXTENSIONS:
                data = await a.read()
                content = data.decode("utf-8", errors="replace")
                if len(content) > MAX_TEXT_FILE_CHARS:
                    content = content[:MAX_TEXT_FILE_CHARS] + "\n…（長いので省略）"
                parts.append(xai_file(data=content.encode("utf-8"), filename=a.filename, mime_type="text/plain"))
            else:
                notes.append(f"添付 {a.filename}（{mime or '種類不明'}。この形式は読めない）")
        except Exception as e:
            print(f"[irina-chat] 添付の処理に失敗 {a.filename}: {type(e).__name__}: {e}")
            notes.append(f"添付 {a.filename} を読めなかった")
    if len(message.attachments) > MAX_ATTACHMENTS_PER_MESSAGE:
        notes.append(f"添付が {len(message.attachments)} 個あり、最初の {MAX_ATTACHMENTS_PER_MESSAGE} 個だけ読んだ")
    return parts, notes, image_data_urls


async def _recent_context(channel, bot_user_id: int, exclude_id: int, *, include_bot: bool = True,
                          limit: Optional[int] = None, after_id: Optional[int] = None) -> str:
    """チャンネルの流れを参考情報として渡す。
    - after_id 指定時: そのメッセージより後の発言（＝前回返事した後の流れ）を最大 GAP_MESSAGES_MAX 件
    - 未指定時: 直近 limit（既定 CONTEXT_MESSAGES）件（新しいチェーンの開始時）
    キャラ設定を変えた直後は include_bot=False にして、イリーナ自身の古い口調の発言を混ぜない
    （混ぜると新しい設定より過去の自分の文体を真似てしまい、「反映されていない」ように見える）"""
    try:
        lines: List[str] = []
        if after_id:
            it = channel.history(after=discord.Object(id=int(after_id)), limit=GAP_MESSAGES_MAX, oldest_first=True)
        else:
            it = channel.history(limit=(limit or CONTEXT_MESSAGES) * 2 + 1)
        async for m in it:
            if m.id == exclude_id or not (m.content or "").strip():
                continue
            if m.author.id == bot_user_id and not include_bot:
                continue
            who = "イリーナ" if m.author.id == bot_user_id else _display_name(m.author)
            lines.append(f"[{m.created_at.astimezone(JST):%m/%d %H:%M}] {who}: {m.content.strip()[:300]}")
        if not after_id:
            lines.reverse()
            lines = lines[-(limit or CONTEXT_MESSAGES):]
        return "\n".join(lines)
    except Exception as e:
        print(f"[irina-chat] 直近履歴の取得に失敗（無視）: {type(e).__name__}: {e}")
        return ""


def _split_for_discord(content: str) -> List[str]:
    content = content.strip()
    if len(content) <= DISCORD_MESSAGE_LIMIT:
        return [content] if content else []
    chunks: List[str] = []
    while len(content) > DISCORD_MESSAGE_LIMIT:
        cut = content.rfind("\n", 0, DISCORD_MESSAGE_LIMIT)
        if cut < DISCORD_MESSAGE_LIMIT // 2:
            cut = content.rfind("。", 0, DISCORD_MESSAGE_LIMIT)
        if cut < DISCORD_MESSAGE_LIMIT // 2:
            cut = DISCORD_MESSAGE_LIMIT
        chunks.append(content[:cut].strip())
        content = content[cut:].strip()
    if content:
        chunks.append(content)
    return chunks


def _image_files(outputs, guild_id: str) -> List[discord.File]:
    """image_generation の出力を Discord の添付に変換（1 日の上限もここで数える）"""
    files: List[discord.File] = []
    for i, o in enumerate(list(outputs or [])[:MAX_OUTPUT_IMAGES]):
        try:
            data = getattr(o, "image", None)
            if not data:
                continue
            mime = str(getattr(o, "mime_type", "") or "image/png")
            ext = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/webp": "webp", "image/gif": "gif"}.get(mime, "png")
            files.append(discord.File(io.BytesIO(bytes(data)), filename=f"irina-{i + 1}.{ext}"))
        except Exception as e:
            print(f"[irina-chat] 生成画像の変換に失敗: {type(e).__name__}: {e}")
    if files:
        _count_images(guild_id, len(files))
    return files


# ---------------------------------------------------------------------------
# ストリーミング描画: 返信メッセージを少しずつ育てる
# ---------------------------------------------------------------------------

class _Renderer:
    """Discord 側の返信を管理する。ストリーミング中は 1 通を編集して育て、最後に確定させる"""

    def __init__(self, message: discord.Message, ping_author: bool = False):
        self.message = message
        self.ping_author = ping_author
        self.reply: Optional[discord.Message] = None
        self.buffer = ""
        self._last_edit = 0.0
        self._last_len = 0
        self._no_mentions = discord.AllowedMentions.none()
        # 見張りの知らせ: 頼んだ本人（＝元の発言の主）だけに通知を飛ばす。返信の最初の送信でだけ効く
        self._reply_mentions = discord.AllowedMentions(everyone=False, users=False, roles=False, replied_user=True) if ping_author else self._no_mentions

    async def set(self, full: str) -> None:
        """SDK 側で積み上げられた本文（Response.content）で置き換える。
        chunk の差分を自前で連結すると、サーバー側ツール（code_execution 等）を挟んだときに本文が二重になる"""
        if not full or full == self.buffer:
            return
        self.buffer = full
        now = time.monotonic()
        visible = self.buffer.strip()
        if not visible:
            return
        try:
            if self.reply is None:
                if len(visible) >= STREAM_FIRST_SEND_CHARS:
                    self.reply = await self.message.reply(self._cursor(visible), mention_author=self.ping_author, allowed_mentions=self._reply_mentions)
                    self._last_edit = now
                    self._last_len = len(visible)
            elif now - self._last_edit >= STREAM_EDIT_INTERVAL_SEC and len(visible) != self._last_len:
                await self.reply.edit(content=self._cursor(visible), allowed_mentions=self._no_mentions)
                self._last_edit = now
                self._last_len = len(visible)
        except Exception as e:
            print(f"[irina-chat] ストリーミング編集に失敗（続行）: {type(e).__name__}: {e}")

    @staticmethod
    def _cursor(visible: str) -> str:
        return visible[:DISCORD_MESSAGE_LIMIT] + " ▍"

    def reset(self) -> None:
        """再試行時: 見せた途中経過は捨てるが、送ってしまった返信は finalize で上書きする"""
        self.buffer = ""
        self._last_len = 0

    async def finalize(self, content: str, files: Optional[List[discord.File]] = None) -> None:
        chunks = _split_for_discord(content)
        files = files or []
        if not chunks and not files:
            if self.reply is not None:
                try:
                    await self.reply.delete()
                except Exception:
                    pass
            return
        first = chunks[0] if chunks else ""
        rest = chunks[1:]
        try:
            if self.reply is None:
                self.reply = await self.message.reply(first or "（画像）", mention_author=self.ping_author, allowed_mentions=self._reply_mentions, files=files[:10])
                files = []
            elif files:
                # ストリーミングで先に送った返信: 編集でファイルも足す（attachments に File を渡すとアップロードされる）
                try:
                    await self.reply.edit(content=first or "（画像）", allowed_mentions=self._no_mentions,
                                          attachments=list(self.reply.attachments) + files[:10])
                    files = []
                except Exception as e:
                    print(f"[irina-chat] 返信の編集で添付できなかった（続きのメッセージで送る）: {type(e).__name__}: {e}")
                    await self.reply.edit(content=first or "（画像）", allowed_mentions=self._no_mentions)
            else:
                await self.reply.edit(content=first or "（画像）", allowed_mentions=self._no_mentions)
            for chunk in rest:
                await self.message.channel.send(chunk, allowed_mentions=self._no_mentions)
            if files:
                await self.message.channel.send(files=files[:10], allowed_mentions=self._no_mentions)
        except Exception as e:
            print(f"[irina-chat] 送信に失敗: {type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# 本体: チェーン付きの問い合わせ + ツールループ + 圧縮
# ---------------------------------------------------------------------------

async def _one_turn(chat, renderer: _Renderer):
    """1 回の生成（ストリーミング or 一括）。戻り値は最終 Response"""
    final = None
    if STREAM_ENABLED:
        async for response, chunk in chat.stream():
            final = response
            if chunk.content and response.content:
                await renderer.set(response.content)
    else:
        final = await chat.sample()
        if final.content:
            renderer.buffer = final.content
    return final


CLIENT_TOOL_NAMES = {"http_request", "fetch_url", "read_code", "remember", "forget", "generate_image", "refresh_x_trends",
                     "delegate", "generate_video", "watch", "irina_status"}


def _tool_call_kinds(response) -> list:
    """デバッグ用: このレスポンスに入っているツール呼び出しの (名前, 種類)"""
    out = []
    for tc in list(getattr(response, "tool_calls", None) or []):
        try:
            kind = get_tool_call_type(tc)
        except Exception as e:
            kind = f"?{type(e).__name__}"
        out.append(f"{tc.function.name}:{kind}")
    return out


def _force_answer(chat) -> None:
    """次の生成ではツールを使わせない（tool_choice=none）"""
    try:
        from xai_sdk.proto import chat_pb2
        chat._proto.tool_choice.CopyFrom(chat_pb2.ToolChoice(mode=chat_pb2.ToolMode.TOOL_MODE_NONE))
    except Exception as e:
        print(f"[irina-chat] tool_choice=none を設定できなかった: {type(e).__name__}: {e}")


def _client_tool_calls(response) -> list:
    """自前で実行すべきツール呼び出しだけを返す。web_search / code_execution / image_generation などの
    サーバー側ツールは xAI 側で実行済みで、Response.tool_calls に完了済みとして混ざってくる"""
    calls = []
    for tc in list(getattr(response, "tool_calls", None) or []):
        try:
            if get_tool_call_type(tc) != "client_side_tool":
                continue
        except Exception:
            pass
        if tc.function.name in CLIENT_TOOL_NAMES:
            calls.append(tc)
    return calls


async def _run_tool_loop(chat, message: discord.Message, renderer: _Renderer, ctx: Dict[str, Any]):
    """tool_calls が無くなるまで回す。戻り値は (最終 Response, ツール回数, 生成画像, 合計コスト USD)。
    generate_image の添付ファイルとコストは ctx["files"] / ctx["cost"] に集まる"""
    used = 0
    images: List[Any] = []
    cost = 0.0
    response = None
    for rnd in range(TOOL_ROUNDS_MAX):
        response = await asyncio.wait_for(_one_turn(chat, renderer), timeout=LLM_TIMEOUT_SEC)
        cost += float(getattr(response, "cost_usd", 0.0) or 0.0)
        images.extend(list(getattr(response, "image_outputs", None) or []))
        if any("search" in k for k in _tool_call_kinds(response)):
            ctx["tainted"] = True   # Grok 自身が Web / X を読んだ
        calls = _client_tool_calls(response)
        if DEBUG:
            print(f"[irina-chat] round {rnd + 1}: content={len(response.content or '')} calls={[tc.function.name for tc in calls]} "
                  f"all={_tool_call_kinds(response)} finish={getattr(response, 'finish_reason', '?')}")
        if not calls:
            return response, used, images, cost
        chat.append(response)
        for tc in calls:
            used += 1
            result = await _execute_tool(tc, message, ctx)
            chat.append(tool_result(result, tool_call_id=tc.id))
        if cost + float(ctx.get("cost", 0.0)) >= MAX_USD_PER_MESSAGE:
            print(f"[irina-chat] この返事の費用が ${cost:.3f} に達したのでツールを止めて締めさせる")
            break
        if ctx.pop("force_answer", False):
            _force_answer(chat)  # ツールの回数を使い切った: 次はツール無しで答えさせる
    # 往復が多すぎた・費用の上限: 最後にツール無しで締めさせる（tool_choice=none にしないと、ここでもツールを呼んで本文が空になる）
    chat.append(user("（ツールはここまで。ここまでで分かったことだけで返事をして）"))
    _force_answer(chat)
    response = await asyncio.wait_for(_one_turn(chat, renderer), timeout=LLM_TIMEOUT_SEC)
    cost += float(getattr(response, "cost_usd", 0.0) or 0.0)
    if DEBUG:
        print(f"[irina-chat] closing round: content={len(response.content or '')} all={_tool_call_kinds(response)} "
              f"finish={getattr(response, 'finish_reason', '?')}")
    return response, used, images, cost


async def _compact(channel_id: str, guild_id: str, last_response_id: str, old_summary: Optional[str], persona_key: str) -> None:
    """会話全体を要約メモにして、新しいチェーンを始める（次の system prompt に入る）"""
    client = _get_client()
    prompt = (
        "ここまでの会話を、次回以降の会話で文脈として使える『要約メモ』に日本語でまとめて。"
        "誰がどんな話をしたか、決まったこと・約束・好み・呼び方・進行中の話題・未解決のこと。"
        "1000 文字以内、箇条書き可。前回の要約があれば統合して、古くなった項目は落とす。\n\n"
        f"前回の要約: {old_summary or 'なし'}"
    )
    chat = client.chat.create(
        model=XAI_MODEL, previous_response_id=last_response_id, messages=[user(prompt)],
        store_messages=False, max_tokens=900, temperature=0.3, reasoning_effort="low", tool_choice="none",
        tools=_tools(guild_id, allow_images=False), service_tier=XAI_SERVICE_TIER,
    )
    response = await asyncio.wait_for(chat.sample(), timeout=LLM_TIMEOUT_SEC)
    summary = (response.content or "").strip()[:2000] or old_summary
    await asyncio.to_thread(db.save_chat_session, channel_id, guild_id, None, 0, summary, persona_key)
    print(f"[irina-chat] compacted channel {channel_id}: summary {len(summary or '')} chars, cost=${float(getattr(response, 'cost_usd', 0) or 0):.4f}")


async def _ask(message: discord.Message, renderer: _Renderer, *, force_new_chain: bool = False,
               synthetic: Optional[str] = None, extra_files: Optional[List[discord.File]] = None,
               turn_kind: Optional[str] = None) -> None:
    """Grok に問い合わせ、renderer 経由で Discord に返す（失敗は例外）。
    synthetic を渡すと、message の本文の代わりにその文（裏仕事の結果の報告など）を Grok に渡す。返信先は message のまま"""
    t0 = time.monotonic()
    client = _get_client()
    channel_id = str(message.channel.id)
    guild_id = str(message.guild.id)
    persona, persona_key = _load_persona()
    persona_key = f"{persona_key}|harness:{_harness_prompt_version()}"  # 参考情報や組み立てが変わってもチェーンを切り替える

    session = await asyncio.to_thread(db.get_chat_session, channel_id) or {}
    use_chain = _chain_available()
    chain_id = None if (force_new_chain or not use_chain) else session.get("last_response_id")
    summary = session.get("summary")
    turn_count = int(session.get("turn_count") or 0)
    persona_changed = bool(session.get("persona_key")) and session.get("persona_key") != persona_key
    if chain_id and persona_changed:
        print("[irina-chat] キャラ設定またはハーネス側の system prompt が変わったので新しいチェーンで開始")
        chain_id = None
    if not chain_id:
        turn_count = 0

    messages = []
    if not chain_id:
        messages.append(system(_build_system_prompt(message, persona, summary)))
        recent = await _recent_context(message.channel, message.guild.me.id, message.id, include_bot=not persona_changed)
        if recent:
            messages.append(user("（参考: 直近のこのチャンネルの流れ。返事はこの後の発言に対してする）\n" + recent))
    elif session.get("last_message_id"):
        # 前回返事した後にこのチャンネルであった発言（メンション運用のチャンネルでは間が空くので毎回埋める）
        gap = await _recent_context(message.channel, message.guild.me.id, message.id, after_id=int(session["last_message_id"]))
        if gap:
            messages.append(user("（参考: 前回の返事のあとにこのチャンネルであった発言。返事はこの後の発言に対してする）\n" + gap))
    if synthetic is None:
        attach_parts, notes, image_data_urls = await _attachment_parts(message)
        line = _line(message)
        if notes:
            line += "\n" + "\n".join(f"（{n}）" for n in notes)
        reply_ctx = await _reply_context(message)
        if reply_ctx:
            line += "\n" + reply_ctx
    else:
        attach_parts, image_data_urls = [], []
        line = synthetic
    ctx: Dict[str, Any] = {"image_data_urls": image_data_urls, "files": list(extra_files or []), "cost": 0.0,
                           "allow_background": synthetic is None,
                           # 外の文（添付・裏方の結果）を読んだターンは Discord への書き込みをリアクションだけにする
                           "tainted": synthetic is not None or any(not getattr(a, "content_type", "") or not a.content_type.startswith("image/")
                                                                   for a in message.attachments)}
    live = _live_state(message)
    if live:
        line = live + "\n" + line
    if synthetic is None:
        prep = await _prefetch(message, ctx)
        if prep:
            line += "\n" + prep
            ctx["tainted"] = True
    messages.append(user(text(line), *attach_parts))

    chat = client.chat.create(
        model=XAI_MODEL,
        messages=messages,
        previous_response_id=chain_id,
        store_messages=use_chain,
        tools=_tools(guild_id),
        tool_choice="auto",
        reasoning_effort=XAI_REASONING_EFFORT,
        service_tier=XAI_SERVICE_TIER,
        user=f"discord:{message.author.id}",  # xAI 側の利用者識別（乱用検知用）
    )
    try:
        response, tools_used, image_outputs, cost = await asyncio.wait_for(_run_tool_loop(chat, message, renderer, ctx), timeout=TOTAL_TIMEOUT_SEC)
        cost += float(ctx.get("cost", 0.0))
    except asyncio.TimeoutError:
        raise
    except Exception as e:
        if chain_id and not force_new_chain:
            # 保存済みの response_id が期限切れ/無効になった・Zero Data Retention 等。チェーンを捨てて 1 回だけやり直す
            if not _note_chain_error(e):
                print(f"[irina-chat] チェーン継続に失敗（{type(e).__name__}: {str(e)[:120]}）→ 新しいチェーンで再試行")
            await asyncio.to_thread(db.save_chat_session, channel_id, guild_id, None, 0, summary, persona_key)
            renderer.reset()
            return await _ask(message, renderer, force_new_chain=True, synthetic=synthetic, extra_files=extra_files,
                              turn_kind=turn_kind)
        raise

    # 出典 URL は自動では添えない（ユーザー指定）。renderer.buffer は使わない（前の往復の書きかけが残っていることがある）
    content = (response.content or "").strip()
    files = _image_files(image_outputs, guild_id) + list(ctx.get("files") or [])
    if not content and not files:  # 黙って終わらない
        print(f"[irina-chat] 本文が空だった（tools={tools_used}）")
        content = "（調べているうちにまとめきれなかった。もう少し絞って聞いて）"

    turn_count += 1
    await asyncio.to_thread(db.save_chat_session, channel_id, guild_id, response.id if _chain_available() else None, turn_count,
                            summary, persona_key,
                            str(message.id) if synthetic is None else (session.get("last_message_id") or str(message.id)))

    usage = getattr(response, "usage", None)
    prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    today_cost = _add_cost(cost)
    llm_budget.log("xai-chat", XAI_MODEL, "irina_chat" if synthetic is None else "irina_deliver", cost)
    print(
        f"[irina-chat] {channel_id} turn={turn_count} tokens={getattr(usage, 'total_tokens', '?')} prompt={prompt_tokens}"
        f" reasoning={getattr(usage, 'reasoning_tokens', 0)} cached={getattr(usage, 'cached_prompt_text_tokens', 0)}"
        f" tools={tools_used} files={len(files)} search={'yes' if getattr(response, 'server_side_tool_usage', None) else 'no'}"
        f" cost=${cost:.4f} (today ${today_cost:.3f}) effort={XAI_REASONING_EFFORT} tier={XAI_SERVICE_TIER}"
    )

    await renderer.finalize(content, files)
    await asyncio.to_thread(
        irina_ops.log_turn, guild_id=guild_id, channel_id=channel_id,
        kind=turn_kind or ("chat" if synthetic is None else "deliver"), route=ctx.get("route"),
        requester_id=str(message.author.id), is_owner=_is_owner(message), seconds=time.monotonic() - t0,
        cost_usd=cost, tools=ctx.get("tool_calls"), ok=True)

    if _chain_available() and (turn_count >= COMPACT_TURNS or prompt_tokens >= COMPACT_PROMPT_TOKENS):
        try:
            await _compact(channel_id, guild_id, response.id, summary, persona_key)
        except Exception as e:
            print(f"[irina-chat] 圧縮に失敗（次回また試す）: {type(e).__name__}: {e}")


async def deliver(message: discord.Message, note: str, files: List[discord.File], ping_author: bool = False,
                  turn_kind: str = "deliver") -> bool:
    """裏仕事（irina_tasks）が終わったときに呼ばれる。同じチャンネルの会話の続きとして Grok に結果を渡し、
    元の発言に返信する（メンション通知は飛ばさない）。チャンネルのロックを取るので、会話の途中には割り込まない"""
    if not is_enabled():
        return False
    async with _lock(message.channel.id):
        renderer = _Renderer(message, ping_author=ping_author)
        try:
            await _ask(message, renderer, synthetic=note, extra_files=files, turn_kind=turn_kind)
            return renderer.reply is not None
        except Exception as e:
            print(f"[irina-chat] 裏仕事の報告に失敗: {type(e).__name__}: {e}")
            _last_llm_error.update(at=datetime.now(JST), kind=_llm_error_kind(e))
            if files:
                try:
                    await message.reply("（結果のファイルだけ置いとく）", files=files[:10], mention_author=False,
                                        allowed_mentions=discord.AllowedMentions.none())
                    return True
                except Exception:
                    pass
            return False


irina_tasks.register_deliver(deliver)


async def _watch_notify(message: discord.Message, note: str, user_id: int) -> bool:
    # 見張りは頼んだ発言への返信として届けるので、元の発言の主＝頼んだ本人にだけ通知が飛ぶ。届かなければ False（irina_watch が定型文で送る）
    return await deliver(message, note, [], ping_author=(message.author.id == user_id), turn_kind="watch")


irina_watch.register_notify(_watch_notify)
irina_video.configure(_get_client)


async def _fallback_status_line(message: discord.Message, e: Exception) -> str:
    """Grok が答えられないときの定型の 1 行（Grok を通さない事実だけ）"""
    parts = [f"（会話の頭がいま止まってる: {_llm_error_kind(e)}"]
    try:
        facts = await status_facts(message)
        v = facts.get("voice") or {}
        p = facts.get("player") or {}
        if v.get("connected"):
            parts.append(f"VC『{v.get('channel')}』には居る" + ("・音楽は流れてる" if p.get("playing") else ""))
        if not (facts.get("web_api") or {}).get("ok"):
            parts.append("アプリの API も応答なし")
    except Exception:
        pass
    return "・".join(parts) + "。音楽の操作はアプリからできる）"


async def _is_addressed(message: discord.Message) -> bool:
    """bot 専用チャンネル以外で返事をする条件: @イリーナ（@everyone/@here は除く）か、イリーナの発言への返信"""
    me = message.guild.me
    if me in message.mentions:
        return True
    ref = message.reference
    if ref and ref.message_id:
        resolved = ref.resolved if isinstance(ref.resolved, discord.Message) else None
        if resolved is None:
            try:
                resolved = await message.channel.fetch_message(ref.message_id)
            except Exception:
                resolved = None
        if resolved is not None and resolved.author.id == me.id:
            return True
    return False


async def handle_message(message: discord.Message) -> None:
    """on_message から呼ぶ。対象外・無視条件はここで判定して静かに戻る"""
    if not is_enabled():
        return
    if message.author.bot and os.getenv("IRINA_CHAT_ALLOW_BOTS") != "1":
        return
    if message.guild is None or message.author.id == message.guild.me.id:
        return
    if message.type not in (discord.MessageType.default, discord.MessageType.reply):
        return  # スレッド作成・ピン留め・参加などのシステムメッセージには返さない（本文がスレッド名になっていて反応していた）
    if not is_chat_channel(message.channel) and not await _is_addressed(message):
        return
    content = (message.content or "").strip()
    if not content and not message.attachments:
        return
    channel_id = message.channel.id
    if _rate_limited(channel_id):
        print(f"[irina-chat] rate limited (channel {channel_id})")
        return

    async with _lock(channel_id):
        renderer = _Renderer(message)
        try:
            async with message.channel.typing():
                await _ask(message, renderer)
        except Exception as e:
            print(f"[irina-chat] 応答生成に失敗: {type(e).__name__}: {e}")
            _last_llm_error.update(at=datetime.now(JST), kind=_llm_error_kind(e))
            await asyncio.to_thread(
                irina_ops.log_turn, guild_id=str(message.guild.id), channel_id=str(channel_id), kind="chat", route=None,
                requester_id=str(message.author.id), is_owner=_is_owner(message), seconds=0.0, cost_usd=0.0, tools=None,
                ok=False, error_kind=_llm_error_kind(e))
            now = time.monotonic()
            if renderer.reply is not None:
                try:
                    await renderer.reply.edit(content=(renderer.buffer.strip() or "…") + "\n（途中で失敗した）", allowed_mentions=discord.AllowedMentions.none())
                except Exception:
                    pass
            elif now - _last_error_notice.get(channel_id, 0) > ERROR_NOTICE_COOLDOWN_SEC:
                _last_error_notice[channel_id] = now
                try:
                    await message.reply(await _fallback_status_line(message, e), mention_author=False,
                                        allowed_mentions=discord.AllowedMentions.none())
                except Exception:
                    pass
