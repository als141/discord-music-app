"""ゲーム「魔王城から脱出」（別リポジトリ maou-castle、Pi の discord-maou.service）と
「WET PAINT」（別リポジトリ museum-eyes、Pi の wet-paint.service。ページは maou-castle が配り、通信だけ別）への中継。
「HOUSE STAFF」（別リポジトリ house-staff、Pi の house-staff.service）の声の登録も /maou/staff で渡す。
「MULTIBALL」（別リポジトリ multiball、Pi の multiball.service）はページも通信も /maou/ball で渡す。
「TEN SECOND CUT」（別リポジトリ ten-second-cut、Pi の ten-second-cut.service）は /maou/cut で渡す（撮った回は POST で届く）。
温泉のシミュレーター（別リポジトリ forty-two、Pi の forty-two.service）は /maou/onsen で渡す（続きの控えは POST で届く）。
「BIG HAUL」（別リポジトリ big-haul、Pi の big-haul.service）は /maou/haul、「BAD HAND」（別リポジトリ bad-hand、
Pi の bad-hand.service）は /maou/hand で渡す（遊ばれた記録は POST で届く）。
WEAK LINKS（鎖でつながったゴルフ。Pi の weak-links.service）は /maou/links で渡す。
FOLLOW THAT IDIOT（先頭の車の跡が道になるレース。Pi の follow-that-idiot.service）は /maou/idiot で渡す。
HOLD MY FRIEND（友だちをつかんで振り回して投げる対戦。Pi の hold-my-friend.service）は /maou/friend で渡す。
新しいゲームは下の GAMES に「入口の名: ポート」を 1 行足すだけでよい（ページ・記録・通信をまとめて渡す）。

外からの入口が api.atoriba.jp → web プロセスの 1 本だけなので、/maou 以下をそのまま渡す。
誰を入れるかの判断はゲームのサーバーが行う（ここでは何も見ない）。
"""
import asyncio
import os
import re
from urllib.parse import unquote

import aiohttp
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import PlainTextResponse, StreamingResponse
from starlette.background import BackgroundTask

UPSTREAM = (os.getenv("MAOU_UPSTREAM") or "http://127.0.0.1:8090").rstrip("/")
NEXT_UPSTREAM = (os.getenv("MAOU_NEXT_UPSTREAM") or "http://127.0.0.1:8091").rstrip("/")
STAFF_UPSTREAM = (os.getenv("MAOU_STAFF_UPSTREAM") or "http://127.0.0.1:8092").rstrip("/")
BALL_UPSTREAM = (os.getenv("MAOU_BALL_UPSTREAM") or "http://127.0.0.1:8094").rstrip("/")
CUT_UPSTREAM = (os.getenv("MAOU_CUT_UPSTREAM") or "http://127.0.0.1:8095").rstrip("/")
ONSEN_UPSTREAM = (os.getenv("MAOU_ONSEN_UPSTREAM") or "http://127.0.0.1:8097").rstrip("/")
HAUL_UPSTREAM = (os.getenv("MAOU_HAUL_UPSTREAM") or "http://127.0.0.1:8098").rstrip("/")
HAND_UPSTREAM = (os.getenv("MAOU_HAND_UPSTREAM") or "http://127.0.0.1:8099").rstrip("/")
LINKS_UPSTREAM = (os.getenv("MAOU_LINKS_UPSTREAM") or "http://127.0.0.1:8100").rstrip("/")
IDIOT_UPSTREAM = (os.getenv("MAOU_IDIOT_UPSTREAM") or "http://127.0.0.1:8101").rstrip("/")
FRIEND_UPSTREAM = (os.getenv("MAOU_FRIEND_UPSTREAM") or "http://127.0.0.1:8102").rstrip("/")
STAFF_MAX_BODY = 4_500_000  # 録音 2 つぶん
CUT_MAX_BODY = 48_000  # 10 秒ぶんの動き 1 本
ONSEN_MAX_BODY = 64_000  # 続きの控え 1 つ
LOG_MAX_BODY = 4_000  # 遊ばれた記録 1 件
GAMES = {  # 入口の名 → Pi のポート。どれも別リポジトリ・別サービス
    "witness": 8103,  # BAD WITNESS（似顔絵は線の点の列で届く）
    "light": 8104,  # PASS THE LIGHT
    "blast": 8105,  # ONE BAD BUILDING
    "crane": 8106,  # EASY DOES IT（続きの控えが届く）
    "fish": 8107,  # ONE BIG FISH
    "doors": 8108,  # MIND THE DOORS
    "half": 8109,  # I CUT YOU CHOOSE
    "lot": 8110,  # FULL LOT（操作の控えが届く）
    "habits": 8111,  # BAD HABITS（操作の控えが届く）
    "there": 8112,  # RIGHT THERE（操作の控えが届く）
    "body": 8113,  # OVER MY DEAD BODY（倒れた体の控えが届く）
    "pull": 8114,  # PULL IT OFF（引いた手の動きの控えが届く）
    "hang": 8115,  # HANG ON ME（操作の控えが届く）
    "around": 8116,  # WHAT GOES AROUND
    "after": 8117,  # AFTER YOU
    "trust": 8118,  # TRUST ME
    "trim": 8119,  # JUST A TRIM
    "notime": 8120,  # NO TIME
    "five": 8121,  # FIVE A DAY
    "horse": 8123,  # HALF A HORSE
    "fault": 8124,  # NOT MY FAULT
    "dig": 8125,  # CALL BEFORE YOU DIG
    "close": 8126,  # TOO CLOSE
    "tip": 8127,  # TIPPING POINT
    "sender": 8128,  # RETURN TO SENDER
    "firm": 8129,  # EXTRA FIRM
    "back": 8130,  # BACK IT UP
    "call": 8131,  # LAST CALL
    "skip": 8132,  # SKIP TOWN
    "blink": 8133,  # YOU BLINKED
    "seat": 8134,  # HOT SEAT
    "bucket": 8135,  # BUCKET LIST
}
GAME_MAX_BODY = 64_000
_PASS_REQUEST = ("cookie", "if-none-match", "origin")
_PASS_RESPONSE = (
    "content-type", "content-length", "cache-control", "etag", "location", "set-cookie", "referrer-policy",
    "x-content-type-options", "x-robots-tag", "content-security-policy",
)

router = APIRouter(include_in_schema=False)
_session: aiohttp.ClientSession | None = None


def _client() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        # Cookie は利用者ごとのもの。使い回すセッションには決してためない
        _session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=3, sock_read=60),
            cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False,
        )
    return _session


async def close() -> None:
    if _session is not None and not _session.closed:
        await _session.close()


def _no_dots(path: str) -> None:
    """`/maou/<ゲーム>/%2e%2e/health` のような形で、中だけの口(/health・/rank)へ抜けるのを断る。"""
    for _ in range(4):  # 二重・三重に符号化した %252e なども
        if any(part in (".", "..") for part in path.replace("\\", "/").split("/")):
            raise HTTPException(status_code=404)
        path, before = unquote(path), path
        if path == before:
            return
    raise HTTPException(status_code=404)


def _target(base: str, scope_url) -> str:
    _no_dots(scope_url.path)
    return f"{base}{scope_url.path}" + (f"?{scope_url.query}" if scope_url.query else "")


@router.api_route("/maou/staff", methods=["GET", "HEAD"])
@router.api_route("/maou/staff/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "DELETE"])
async def staff_http(request: Request):
    return await _forward_body(request, STAFF_UPSTREAM, STAFF_MAX_BODY, 90)


@router.api_route("/maou/cut", methods=["GET", "HEAD"])
@router.api_route("/maou/cut/{path:path}", methods=["GET", "HEAD", "POST"])
async def cut_http(request: Request):
    return await _forward_body(request, CUT_UPSTREAM, CUT_MAX_BODY, 20)


@router.api_route("/maou/onsen", methods=["GET", "HEAD"])
@router.api_route("/maou/onsen/{path:path}", methods=["GET", "HEAD", "POST"])
async def onsen_http(request: Request):
    return await _forward_body(request, ONSEN_UPSTREAM, ONSEN_MAX_BODY, 20)


@router.api_route("/maou/haul", methods=["GET", "HEAD"])
@router.api_route("/maou/haul/{path:path}", methods=["GET", "HEAD", "POST"])
async def haul_http(request: Request):
    return await _forward_body(request, HAUL_UPSTREAM, LOG_MAX_BODY, 20)


@router.api_route("/maou/hand", methods=["GET", "HEAD"])
@router.api_route("/maou/hand/{path:path}", methods=["GET", "HEAD", "POST"])
async def hand_http(request: Request):
    return await _forward_body(request, HAND_UPSTREAM, LOG_MAX_BODY, 20)


@router.api_route("/maou/links", methods=["GET", "HEAD"])
@router.api_route("/maou/links/{path:path}", methods=["GET", "HEAD", "POST"])
async def links_http(request: Request):
    return await _forward_body(request, LINKS_UPSTREAM, LOG_MAX_BODY, 20)


@router.api_route("/maou/idiot", methods=["GET", "HEAD"])
@router.api_route("/maou/idiot/{path:path}", methods=["GET", "HEAD", "POST"])
async def idiot_http(request: Request):
    return await _forward_body(request, IDIOT_UPSTREAM, LOG_MAX_BODY, 20)


@router.api_route("/maou/friend", methods=["GET", "HEAD"])
@router.api_route("/maou/friend/{path:path}", methods=["GET", "HEAD", "POST"])
async def friend_http(request: Request):
    return await _forward_body(request, FRIEND_UPSTREAM, LOG_MAX_BODY, 20)


def _add_game(name: str, port: int) -> None:
    base = f"http://127.0.0.1:{port}"

    async def http(request: Request):
        return await _forward_body(request, base, GAME_MAX_BODY, 20)

    async def ws(ws: WebSocket):
        await _relay(ws, _ws_target(ws, base))

    router.add_api_route(f"/maou/{name}", http, methods=["GET", "HEAD"], name=f"{name}_http")
    router.add_api_route(f"/maou/{name}/{{path:path}}", http, methods=["GET", "HEAD", "POST"], name=f"{name}_http_path")
    router.add_api_websocket_route(f"/maou/{name}/ws", ws, name=f"{name}_ws")


for _name, _port in GAMES.items():
    _add_game(_name, _port)


async def _forward_body(request: Request, base: str, limit: int, read: int):
    headers = {k: request.headers[k] for k in (*_PASS_REQUEST, "content-type") if k in request.headers}
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return PlainTextResponse("送る内容が大きすぎます", status_code=413)
    return await _forward(request, base, headers, bytes(body) or None, read)


@router.api_route("/maou/ball", methods=["GET", "HEAD"])
@router.api_route("/maou/ball/{path:path}", methods=["GET", "HEAD"])
async def ball_http(request: Request):
    return await _forward(request, BALL_UPSTREAM, {k: request.headers[k] for k in _PASS_REQUEST if k in request.headers})


@router.api_route("/maou", methods=["GET", "HEAD"])
@router.api_route("/maou/{path:path}", methods=["GET", "HEAD"])
async def maou_http(request: Request):
    headers = {k: request.headers[k] for k in _PASS_REQUEST if k in request.headers}
    return await _forward(request, UPSTREAM, headers)


async def _forward(request: Request, base: str, headers: dict, body: bytes | None = None, read: int = 60):
    try:
        up = await _client().request(
            request.method, _target(base, request.url), headers=headers, data=body, allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=3, sock_read=read),
        )
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        return PlainTextResponse("ゲームのサーバーを準備しています。少し待ってから開き直してください。", status_code=503)
    out = {k: up.headers[k] for k in _PASS_RESPONSE if k in up.headers}
    return StreamingResponse(up.content.iter_chunked(65536), status_code=up.status, headers=out, background=BackgroundTask(up.release))


_WS_QUERY = ("v", "m")  # v = 画面の版（古い画面を読み直させる）、m = solo（1 人用の結果を送るだけの短い接続）


def _ws_target(ws: WebSocket, base: str) -> str:
    """通信の行き先。画面が付けた版などは、決めた名前と短い英数字だけ渡す"""
    q = [f"{k}={v}" for k in _WS_QUERY if (v := ws.query_params.get(k)) and re.fullmatch(r"[A-Za-z0-9_-]{1,16}", v)]
    return base.replace("http", "ws", 1) + ws.url.path + ("?" + "&".join(q) if q else "")


@router.websocket("/maou/ws")
async def maou_ws(ws: WebSocket):
    await _relay(ws, _ws_target(ws, UPSTREAM))


@router.websocket("/maou/next/ws")
async def maou_next_ws(ws: WebSocket):
    await _relay(ws, _ws_target(ws, NEXT_UPSTREAM))


@router.websocket("/maou/cut/ws")
async def maou_cut_ws(ws: WebSocket):
    await _relay(ws, _ws_target(ws, CUT_UPSTREAM))


@router.websocket("/maou/ball/ws")
async def maou_ball_ws(ws: WebSocket):
    await _relay(ws, _ws_target(ws, BALL_UPSTREAM))


@router.websocket("/maou/haul/ws")
async def maou_haul_ws(ws: WebSocket):
    await _relay(ws, _ws_target(ws, HAUL_UPSTREAM))


@router.websocket("/maou/hand/ws")
async def maou_hand_ws(ws: WebSocket):
    await _relay(ws, _ws_target(ws, HAND_UPSTREAM))


@router.websocket("/maou/links/ws")
async def maou_links_ws(ws: WebSocket):
    await _relay(ws, _ws_target(ws, LINKS_UPSTREAM))


@router.websocket("/maou/idiot/ws")
async def maou_idiot_ws(ws: WebSocket):
    await _relay(ws, _ws_target(ws, IDIOT_UPSTREAM))


@router.websocket("/maou/friend/ws")
async def maou_friend_ws(ws: WebSocket):
    await _relay(ws, _ws_target(ws, FRIEND_UPSTREAM))


async def _relay(ws: WebSocket, target: str) -> None:
    headers = {k: ws.headers[k] for k in _PASS_REQUEST if k in ws.headers}
    try:
        up = await _client().ws_connect(target, headers=headers, max_msg_size=65536, compress=0)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        await ws.close(code=1013)
        return
    await ws.accept()
    code = 1011

    async def down():
        nonlocal code
        async for m in up:
            if m.type == aiohttp.WSMsgType.TEXT:
                await ws.send_text(m.data)
            elif m.type == aiohttp.WSMsgType.BINARY:
                await ws.send_bytes(m.data)
        code = up.close_code if up.close_code and up.close_code >= 4000 else 1011

    async def upward():
        while True:
            m = await ws.receive()
            if m["type"] == "websocket.disconnect":
                return
            if m.get("text") is not None:
                await up.send_str(m["text"])
            elif m.get("bytes") is not None:
                await up.send_bytes(m["bytes"])

    tasks = [asyncio.create_task(down()), asyncio.create_task(upward())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, Exception) and not isinstance(r, (WebSocketDisconnect, RuntimeError, aiohttp.ClientError, OSError)):
                print(f"[maou] ws relay: {type(r).__name__}: {r}")
        await up.close()
        try:
            await ws.close(code=code)
        except (RuntimeError, WebSocketDisconnect):
            pass  # 相手が先に閉じている
