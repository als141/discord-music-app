"""イリーナのチャットから使う汎用 HTTP ツール（curl 相当）。

Grok に「用途別のツール」を並べるのではなく、1 つの `http_request` で
  - service="irina"   … このボットの API（web プロセス、既定 http://127.0.0.1:8080。検索/再生/キュー/棚/履歴…今後増える分も含めて全部）
  - service="discord" … Discord REST API v10（bot トークンで実行）
を叩けるようにする。

安全弁（2026-11-19 オーナー指定で Discord は全 API を使えるように。詳細は discord_denied）:
  - Discord: このサーバーの中（/guilds/{このサーバー}…・このサーバーのチャンネル /channels/{id}…・/users/{id}）だけ。
    書き込みで通すのは、チャンネルへの投稿・リアクション・自分の発言の編集・入力中表示・VC ステータスだけ
    （ロールの付与・チャンネルの変更・招待・DM・他人の発言の削除などは通さない）。`IRINA_TOOL_ALLOW_DANGEROUS=1` で解除
  - 外の文（Web ページ・添付・裏方の Web 調べ）を読んだターン（tainted）は、Discord への書き込みはリアクションだけ
    （返事そのものは元の発言への返信として自動で届く）。ページに仕込まれた指示でサーバーを触らないため
  - イリーナの API: 書き込みは音楽・VC の操作（add-url / skip / pause / resume / キュー / 音量 / VC の出入り）だけ
  - 書き込み系（GET 以外）はチャンネルごとではなく全体で 1 分 20 回まで
  - 結果本文は 6000 文字で切る（コンテキスト保護）
"""
import asyncio
import json
import os
import re
import time
from collections import deque
from typing import Any, Deque, Dict, Optional, Set
from urllib.parse import urlencode

import aiohttp

DISCORD_API_BASE = "https://discord.com/api/v10"
REQUEST_TIMEOUT_SEC = 30
MAX_BODY_CHARS = 6000
WRITES_PER_MINUTE = 20

# (method 正規表現, path 正規表現) — 既定で拒否する Discord 操作
_DANGEROUS_DISCORD = [
    (r"^DELETE$", r"^/guilds/\d+$"),
    (r"^PATCH$", r"^/guilds/\d+$"),
    (r"^DELETE$", r"^/channels/\d+$"),
    (r"^(PUT|DELETE)$", r"^/guilds/\d+/bans/"),
    (r"^DELETE$", r"^/guilds/\d+/members/\d+$"),
    (r"^PATCH$", r"^/guilds/\d+/members/"),          # ニックネーム・ミュート・移動の強制
    (r"^(POST|PATCH|PUT|DELETE)$", r"^/guilds/\d+/roles"),
    (r"^(PUT|DELETE)$", r"^/channels/\d+/permissions/"),
    (r"^(POST|PATCH|DELETE)$", r"^/channels/\d+/webhooks"),
    (r"^(GET|POST|PATCH|DELETE)$", r"^/webhooks"),
    (r"^POST$", r"^/guilds/\d+/prune"),
    (r"^POST$", r"^/channels/\d+/messages/bulk-delete"),
    (r"^(GET|POST|PATCH|PUT|DELETE)$", r"^/applications"),
    (r"^(GET|POST|PATCH|PUT|DELETE)$", r"^/oauth2"),
    (r"^PATCH$", r"^/users/@me$"),
    (r"^(POST|DELETE)$", r"^/guilds/\d+/channels$"),   # チャンネル作成/並び替え
    (r"^POST$", r"^/guilds$"),
    (r"^(PATCH|DELETE)$", r"^/guilds/\d+/(emojis|stickers|soundboard-sounds)"),
    (r"^(PUT|DELETE)$", r"^/guilds/\d+/members/\d+/roles/"),          # メンバーへのロールの付け外し
    (r"^PATCH$", r"^/channels/\d+$"),                                  # チャンネルの設定・名前・権限の変更
    (r"^DELETE$", r"^/channels/\d+/messages/\d+$"),                    # 発言の削除（他人のも消せてしまう）
    (r"^DELETE$", r"^/channels/\d+/messages/\d+/reactions(/[^/]+)?$"),  # 他人のリアクションの一括削除
    (r"^POST$", r"^/channels/\d+/invites"),                            # 招待リンクの作成
    (r"^(PUT|DELETE)$", r"^/guilds/\d+/members/\d+$"),                  # メンバーの追加・キック
]
_IRINA_DENY_PATHS = [r"^/upload-audio", r"^/uploaded-audio-(edit|delete)"]  # multipart / 破壊的

_write_times: Deque[float] = deque()
_session: Optional[aiohttp.ClientSession] = None


def _http() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SEC, sock_connect=5))
    return _session


def _irina_base() -> str:
    return (os.getenv("IRINA_API_BASE") or "http://127.0.0.1:8080").rstrip("/")


_IRINA_WRITE_OK = re.compile(r"^/(add-url|skip|pause|resume|play|remove-from-queue|reorder-queue|set-volume|"
                             r"join-voice-channel|disconnect-voice-channel)/")
_DISCORD_GET_DENY = re.compile(r"^/guilds/\d+/(bans|audit-logs|integrations|webhooks|invites)")


def _is_dangerous_discord(method: str, path: str) -> bool:
    if os.getenv("IRINA_TOOL_ALLOW_DANGEROUS") == "1":
        return False
    return any(re.match(mp, method) and re.match(pp, path) for mp, pp in _DANGEROUS_DISCORD)


def discord_denied(method: str, path: str, guild_id: str, channel_ids: Optional[Set[str]], tainted: bool = False,
                   owner: bool = True) -> Optional[str]:
    """Discord への 1 回の操作を判定する。通さないときは理由を返す。
    オーナー指定（2026-11-19）「確実に Discord で全ての API を使えるように」:
      - オーナーの頼み: Discord REST API v10 を全部（イベント作成・スレッド・ピン・投票・チャンネルやロールの操作まで）。
        ただし外の文（Web・添付・裏方の結果）を読んだターンでは、壊しうる操作（削除・BAN/キック・ロール/権限・Webhook 等）だけ止める
        （ページに仕込まれた指示で管理者権限の bot がサーバーを壊さないため）
      - メンバーの頼み: このサーバーの中なら全部。壊しうる操作だけはオーナーの頼みのときだけ"""
    if os.getenv("IRINA_TOOL_ALLOW_DANGEROUS") == "1":
        return None
    dangerous = _is_dangerous_discord(method, path)
    if owner:
        if dangerous and tainted:
            return ("外のページ・添付・裏方の調べ物を読んだあとの返事では、壊しうる操作（削除・BAN・ロール・権限・Webhook など）はしない。"
                    "もう一度、外のものを読まずに頼んで")
        return None
    gm = re.match(r"^/guilds/(\d+)(/|$|\?)", path)
    cm = re.match(r"^/channels/(\d+)(/|$|\?)", path)
    in_scope = bool((gm and gm.group(1) == str(guild_id)) or (cm and cm.group(1) in (channel_ids or set()))
                    or re.match(r"^/users/(\d+|@me)$", path))
    if not in_scope:
        return "メンバーからの頼みでは、このサーバーの中（/guilds/{このサーバー}… か、このサーバーのチャンネル /channels/{id}…）だけ触れる"
    if dangerous:
        return f"{method} {path} はサーバーを壊しうる操作なので、オーナーからの頼みのときだけ実行する"
    return None


def _write_rate_limited() -> bool:
    now = time.monotonic()
    while _write_times and now - _write_times[0] > 60:
        _write_times.popleft()
    if len(_write_times) >= WRITES_PER_MINUTE:
        return True
    _write_times.append(now)
    return False


def _truncate(value: Any) -> Any:
    s = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    if len(s) <= MAX_BODY_CHARS:
        return value
    return s[:MAX_BODY_CHARS] + f"…（{len(s) - MAX_BODY_CHARS} 文字省略）"


async def http_request(service: str, method: str, path: str, query: Optional[Dict[str, Any]] = None,
                       body: Optional[Any] = None, actor: str = "", guild_id: str = "", actor_id: str = "",
                       channel_ids: Optional[Set[str]] = None, tainted: bool = False, owner: bool = True) -> Dict[str, Any]:
    """1 回の HTTP リクエスト。戻り値は {"status", "ok", "body"} か {"error"}"""
    service = (service or "").strip().lower()
    method = (method or "GET").strip().upper()
    path = (path or "").strip()
    if service not in ("irina", "discord"):
        return {"error": "service は 'irina' か 'discord'"}
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        return {"error": "method は GET/POST/PUT/PATCH/DELETE"}
    if not path.startswith("/") or "://" in path or ".." in path:
        return {"error": "path は '/' で始まる相対パス（例: /player-state/123）"}
    # 誤って /api/v10 を付けてきた場合は剥がす
    path = re.sub(r"^/api/v\d+", "", path)

    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if service == "discord":
        reason = discord_denied(method, path.split("?")[0], guild_id, channel_ids, tainted, owner)
        if reason:
            print(f"[tool] discord {method} {path} を通さなかった: {reason[:40]}" + (f" (by {actor})" if actor else ""))
            return {"error": reason}
        token = os.getenv("DISCORD_TOKEN")
        if not token:
            return {"error": "DISCORD_TOKEN が無い"}
        headers["Authorization"] = f"Bot {token}"
        headers["User-Agent"] = "DiscordBot (https://github.com/als141/discord-music-app, 1.0) IrinaChatTool"
        url = DISCORD_API_BASE + path
    else:
        if any(re.match(p, path) for p in _IRINA_DENY_PATHS):
            return {"error": f"{path} はこのツールからは使えない（ファイルアップロード/編集系）"}
        if method != "GET" and not _IRINA_WRITE_OK.match(path) and os.getenv("IRINA_TOOL_ALLOW_DANGEROUS") != "1":
            return {"error": f"{method} {path}: イリーナの API で書き込みに使えるのは音楽・VC の操作だけ"}
        url = _irina_base() + path
        # 内部専用のルート（ゲーム置き場の board など）用の合言葉。どのサーバーでの会話かも渡す
        from .app_auth import internal_token
        if internal_token():
            headers["X-Irina-Internal"] = internal_token()
            headers["X-Irina-Guild"] = guild_id or ""
            headers["X-Irina-Actor"] = actor_id or ""   # 話しかけた人

    if method != "GET" and _write_rate_limited():
        return {"error": "書き込み系リクエストが多すぎる（1 分 20 回まで）。少し待ってから"}

    if query:
        try:
            url += ("&" if "?" in url else "?") + urlencode({k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v) for k, v in query.items()})
        except Exception as e:
            return {"error": f"query が不正: {e}"}

    data = None
    if body is not None and method != "GET":
        data = json.dumps(body, ensure_ascii=False) if not isinstance(body, str) else body

    for attempt in range(2):
        try:
            async with _http().request(method, url, data=data, headers=headers) as resp:
                raw = await resp.read()
                text = raw.decode("utf-8", errors="replace") if raw else ""
                parsed: Any
                try:
                    parsed = json.loads(text) if text else None
                except ValueError:
                    parsed = text
                if resp.status == 429 and attempt == 0:
                    retry_after = 1.0
                    if isinstance(parsed, dict) and isinstance(parsed.get("retry_after"), (int, float)):
                        retry_after = float(parsed["retry_after"])
                    if retry_after <= 5:
                        await asyncio.sleep(retry_after + 0.2)
                        continue
                print(f"[tool] {service} {method} {path} → {resp.status}" + (f" (by {actor})" if actor else ""))
                return {"status": resp.status, "ok": 200 <= resp.status < 300, "body": _truncate(parsed)}
        except asyncio.TimeoutError:
            return {"error": f"{service} {method} {path} がタイムアウト（{REQUEST_TIMEOUT_SEC}s）"}
        except aiohttp.ClientError as e:
            return {"error": f"{service} に接続できない: {type(e).__name__}: {e}"}
    return {"error": "レート制限で再試行しても失敗"}


_PRIVATE_HOST_RE = re.compile(r"^(localhost|127\.|10\.|192\.168\.|169\.254\.|0\.0\.0\.0|\[?::1\]?|172\.(1[6-9]|2\d|3[01])\.)")
_TAG_RE = re.compile(r"<(script|style|noscript)[^>]*>.*?</\1>", re.S | re.I)
_HTML_RE = re.compile(r"<[^>]+>")
FETCH_MAX_BYTES = 2_000_000
FETCH_MAX_CHARS = 8000


async def read_capped(resp: aiohttp.ClientResponse, limit: int) -> bytes:
    """本文を limit バイトまで読む。resp.content.read(n) は「いま届いている分」しか返さず途中で切れるので、塊ごとに読み足す
    （2026-11-13: 動画が 21KB で切れて壊れていた・fetch_url のページも切れていた）"""
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(64 * 1024):
        buf.extend(chunk)
        if len(buf) >= limit:
            break
    return bytes(buf[:limit])


async def fetch_url(url: str) -> Dict[str, Any]:
    """任意の公開 URL を GET して本文テキスト（HTML はタグを落として）を返す。内部ネットワークは拒否"""
    url = (url or "").strip()
    if not re.match(r"^https?://", url):
        return {"error": "http(s) の URL だけ"}
    host = re.sub(r"^https?://", "", url).split("/")[0].split("@")[-1]
    if _PRIVATE_HOST_RE.match(host):
        return {"error": "内部アドレスは取得しない"}
    headers = {"User-Agent": "Mozilla/5.0 (compatible; IrinaBot/1.0; +https://discord-music-app.vercel.app)", "Accept": "text/html,application/json,text/plain,*/*"}
    try:
        async with _http().get(url, headers=headers, allow_redirects=True) as resp:
            raw = await read_capped(resp, FETCH_MAX_BYTES)
            ctype = resp.headers.get("Content-Type", "")
            body = raw.decode(resp.charset or "utf-8", errors="replace")
            if "html" in ctype or body.lstrip()[:15].lower().startswith(("<!doctype html", "<html")):
                title = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
                body = _TAG_RE.sub(" ", body)
                body = _HTML_RE.sub(" ", body)
                body = re.sub(r"[ \t\r\f\v]+", " ", body)
                body = re.sub(r"\n\s*\n+", "\n", body).strip()
                if title:
                    body = f"タイトル: {title.group(1).strip()}\n" + body
            truncated = len(body) > FETCH_MAX_CHARS
            print(f"[tool] fetch_url {url[:80]} → {resp.status} ({len(raw)} bytes)")
            return {"status": resp.status, "ok": 200 <= resp.status < 300, "content_type": ctype, "text": body[:FETCH_MAX_CHARS] + ("…（省略）" if truncated else "")}
    except asyncio.TimeoutError:
        return {"error": "タイムアウト"}
    except aiohttp.ClientError as e:
        return {"error": f"取得失敗: {type(e).__name__}: {e}"}


async def close() -> None:
    if _session is not None and not _session.closed:
        try:
            await _session.close()
        except Exception:
            pass
