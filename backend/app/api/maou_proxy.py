"""ゲーム「魔王城から脱出」（別リポジトリ maou-castle、Pi の discord-maou.service）と
「WET PAINT」（別リポジトリ museum-eyes、Pi の wet-paint.service。ページは maou-castle が配り、通信だけ別）への中継。
「HOUSE STAFF」（別リポジトリ house-staff、Pi の house-staff.service）の声の登録も /maou/staff で渡す。
「MULTIBALL」（別リポジトリ multiball、Pi の multiball.service）はページも通信も /maou/ball で渡す。
「TEN SECOND CUT」（別リポジトリ ten-second-cut、Pi の ten-second-cut.service）は /maou/cut で渡す（撮った回は POST で届く）。

外からの入口が api.atoriba.jp → web プロセスの 1 本だけなので、/maou 以下をそのまま渡す。
誰を入れるかの判断はゲームのサーバーが行う（ここでは何も見ない）。
"""
import asyncio
import os

import aiohttp
from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import PlainTextResponse, StreamingResponse
from starlette.background import BackgroundTask

UPSTREAM = (os.getenv("MAOU_UPSTREAM") or "http://127.0.0.1:8090").rstrip("/")
UPSTREAM_WS = UPSTREAM.replace("http", "ws", 1)
NEXT_UPSTREAM_WS = (os.getenv("MAOU_NEXT_UPSTREAM") or "http://127.0.0.1:8091").rstrip("/").replace("http", "ws", 1)
STAFF_UPSTREAM = (os.getenv("MAOU_STAFF_UPSTREAM") or "http://127.0.0.1:8092").rstrip("/")
BALL_UPSTREAM = (os.getenv("MAOU_BALL_UPSTREAM") or "http://127.0.0.1:8094").rstrip("/")
CUT_UPSTREAM = (os.getenv("MAOU_CUT_UPSTREAM") or "http://127.0.0.1:8095").rstrip("/")
STAFF_MAX_BODY = 4_500_000  # 録音 2 つぶん
CUT_MAX_BODY = 48_000  # 10 秒ぶんの動き 1 本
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


def _target(base: str, scope_url) -> str:
    return f"{base}{scope_url.path}" + (f"?{scope_url.query}" if scope_url.query else "")


@router.api_route("/maou/staff", methods=["GET", "HEAD"])
@router.api_route("/maou/staff/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "DELETE"])
async def staff_http(request: Request):
    return await _forward_body(request, STAFF_UPSTREAM, STAFF_MAX_BODY, 90)


@router.api_route("/maou/cut", methods=["GET", "HEAD"])
@router.api_route("/maou/cut/{path:path}", methods=["GET", "HEAD", "POST"])
async def cut_http(request: Request):
    return await _forward_body(request, CUT_UPSTREAM, CUT_MAX_BODY, 20)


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


@router.websocket("/maou/ws")
async def maou_ws(ws: WebSocket):
    await _relay(ws, f"{UPSTREAM_WS}/maou/ws")


@router.websocket("/maou/next/ws")
async def maou_next_ws(ws: WebSocket):
    await _relay(ws, f"{NEXT_UPSTREAM_WS}/maou/next/ws")


@router.websocket("/maou/cut/ws")
async def maou_cut_ws(ws: WebSocket):
    await _relay(ws, f"{CUT_UPSTREAM.replace('http', 'ws', 1)}/maou/cut/ws")


@router.websocket("/maou/ball/ws")
async def maou_ball_ws(ws: WebSocket):
    # m=solo は 1 人用の結果を送るだけの短い接続
    await _relay(ws, f"{BALL_UPSTREAM.replace('http', 'ws', 1)}/maou/ball/ws" + ("?m=solo" if ws.query_params.get("m") == "solo" else ""))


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
