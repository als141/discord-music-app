"""「遊ぶ」タブの API（web プロセスだけで動く。ここを変えても音楽は止まらない）。

棚の中身は games.json。ゲームのサーバーに「いま何人いるか」と「きょうの1位」を聞いて足して返す。
"""
import asyncio
import json
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp
from fastapi import APIRouter, Depends, HTTPException, Request

from ..api.app_routes import _check_game_guild, _require_member
from ..services.app_auth import AppUser, current_user, user_or_internal

router = APIRouter()
_CACHE_SEC = 5
_counts: Dict[str, Dict[str, Any]] = {}
_counted_at = 0.0
_lock = asyncio.Lock()


@lru_cache(maxsize=1)
def catalog() -> List[Dict[str, Any]]:
    return json.loads(Path(__file__).with_name("games.json").read_text(encoding="utf-8"))


def _top(t: Any) -> Optional[Dict[str, Any]]:
    """きょうの1位。ゲーム側の形は {n: 名前, v: 結果の言葉（「8部屋」など）, m: きょう記録を残した人数（無くてもよい）}"""
    if not isinstance(t, dict) or not isinstance(t.get("n"), str) or not isinstance(t.get("v"), str) or not t["n"]:
        return None
    m = t.get("m")
    return {"name": t["n"][:24], "result": t["v"][:24], "people": m if isinstance(m, int) and m > 0 else None}


async def _status(session: aiohttp.ClientSession, url: str) -> Dict[str, Any]:
    try:
        async with session.get(url) as r:
            j = await r.json(content_type=None) if r.status == 200 else {}
            n = j.get("players")
            return {"playing": n if isinstance(n, int) else None, "top": _top(j.get("top"))}
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, AttributeError):
        return {"playing": None, "top": None}  # 止まっているゲーム。出さないだけにする


async def _statuses() -> Dict[str, Dict[str, Any]]:
    global _counts, _counted_at
    async with _lock:
        if not _counted_at or time.monotonic() - _counted_at > _CACHE_SEC:
            games = [g for g in catalog() if g.get("health")]
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1.5)) as s:
                got = await asyncio.gather(*(_status(s, g["health"]) for g in games))
            _counts, _counted_at = {g["id"]: n for g, n in zip(games, got)}, time.monotonic()
        return _counts


@router.get("/play/{guild_id}/games")
async def play_games(guild_id: str, request: Request, user: Optional[AppUser] = Depends(user_or_internal)):
    """自分たちで作ったゲームの一覧（メンバーだけ）。playing はいま遊んでいる人数、top はきょうの1位。聞けないときは null"""
    _check_game_guild(guild_id)
    if user is not None:
        await _require_member(guild_id, user)
    elif (request.headers.get("x-irina-guild") or "") != guild_id:
        raise HTTPException(status_code=403, detail="このサーバーでの会話からだけ見られます")
    got = await _statuses()
    none = {"playing": None, "top": None}
    return {"games": [{**{k: v for k, v in g.items() if k != "health"}, **got.get(g["id"], none)} for g in catalog()]}


@router.get("/play/{guild_id}/me")
async def play_me(guild_id: str, user: AppUser = Depends(current_user)):
    """ゲームの入口（frontend の /api/maou/login）が、入場券を出す前にメンバーかを確かめる"""
    _check_game_guild(guild_id)
    await _require_member(guild_id, user)
    return {"member": True}
