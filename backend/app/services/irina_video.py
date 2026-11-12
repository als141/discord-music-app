"""イリーナの動画生成（Grok Imagine Video）。会話から `generate_video` で呼ばれ、裏で作って元の発言への返信で添付する。

- モデル: `IRINA_VIDEO_MODEL`（既定 grok-imagine-video-1.5。音付き・リップシンク）。1 秒 約 $0.08（2026-11 の価格）
- 既定 8 秒・720p・16:9。quality=high で 1080p。添付画像を最初のコマにできる（image-to-video）
- 1 日（5 時区切り）サーバーごと `IRINA_VIDEO_DAILY`（既定 3）本まで
- `IRINA_CHAT_VIDEO`: owner（既定。オーナーだけ）/ 1（全員）/ 0（無効）。メンバー向けに出すかはオーナーが決める
  （新奇性だけの機能は続かなかった、という審査の判定と、xAI のクレジット切れで会話ごと止まった前例から）
- 返ってくる URL は 24 時間で消えるので、すぐダウンロードして Discord に添付する（上限 `MAX_VIDEO_BYTES`）
"""
import datetime as dt
import io
import os
from typing import Any, Dict, List, Optional

import aiohttp
import discord

from . import irina_tasks, irina_tools, llm_budget

MODEL = os.getenv("IRINA_VIDEO_MODEL") or "grok-imagine-video-1.5"
DAILY_LIMIT = int(os.getenv("IRINA_VIDEO_DAILY") or "3")
MAX_VIDEO_BYTES = 24 * 1024 * 1024
GEN_TIMEOUT = dt.timedelta(minutes=8)

_client_factory = None   # irina_chat が xAI の AsyncClient を返す関数を渡す


def configure(client_factory) -> None:
    global _client_factory
    _client_factory = client_factory


def _mode() -> str:
    return (os.getenv("IRINA_CHAT_VIDEO") or "owner").strip().lower()


def enabled() -> bool:
    return bool(os.getenv("XAI_API_KEY")) and _mode() != "0"


def _used_today(guild_id: str) -> int:
    irina_tasks._init()
    from .. import db
    with db._connect() as c:
        r = c.execute("SELECT COUNT(*) FROM agent_tasks WHERE guild_id = ? AND kind = 'video' AND created_at >= ?",
                      (guild_id, irina_tasks._day_start_utc())).fetchone()
    return int(r[0] or 0)


async def _download(url: str) -> bytes:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as s:
        async with s.get(url) as resp:
            resp.raise_for_status()
            data = await irina_tools.read_capped(resp, MAX_VIDEO_BYTES + 1)
    if len(data) > MAX_VIDEO_BYTES:
        raise ValueError(f"動画が大きすぎる（{len(data) // (1024 * 1024)}MB 超）")
    return data


def start(message: discord.Message, args: Dict[str, Any], image_data_urls: Optional[List[str]] = None) -> Dict[str, Any]:
    if not enabled() or _client_factory is None:
        return {"error": "動画生成は使えない設定"}
    if _mode() == "owner":
        from .app_auth import admin_ids
        if str(message.author.id) not in admin_ids():
            return {"error": "動画はいまオーナーだけが頼める設定"}
    guild_id = str(message.guild.id)
    used = _used_today(guild_id)
    if used >= DAILY_LIMIT:
        return {"error": f"今日の動画の上限（{DAILY_LIMIT} 本）に達した"}
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        return {"error": "prompt が空"}
    duration = max(1, min(15, int(args.get("duration") or 8)))
    resolution = "1080p" if args.get("quality") == "high" else "720p"
    aspect = args.get("aspect_ratio") if args.get("aspect_ratio") in ("16:9", "9:16", "1:1") else "16:9"
    audio = args.get("audio") is not False
    first_frame = (image_data_urls or [None])[0] if args.get("use_attached_image") else None

    async def job() -> Dict[str, Any]:
        client = _client_factory()
        kwargs: Dict[str, Any] = {"duration": duration, "resolution": resolution, "aspect_ratio": aspect,
                                  "generate_audio": audio, "timeout": GEN_TIMEOUT}
        if first_frame:
            kwargs["image_url"] = first_frame
        res = await client.video.generate(prompt, MODEL, **kwargs)
        cost = float(res.cost_usd or 0.0) if res.cost_usd is not None else duration * 0.08
        llm_budget.log("xai-chat", MODEL, "irina_video", cost)
        if not res.respect_moderation:
            return {"ok": False, "cost_usd": cost, "report": "動画は作られたが xAI のモデレーションで止められた（内容のせい）。中身は渡せない"}
        data = await _download(res.url)
        f = discord.File(io.BytesIO(data), filename="irina.mp4")
        return {"ok": True, "cost_usd": cost, "files": [f],
                "report": f"動画ができた（{res.duration} 秒・{resolution}・{'音あり' if audio else '無音'}・{len(data) // 1024}KB）。返信に添付される。内容の指示: {prompt}"}

    out = irina_tasks.start(message, "video", prompt, job, brain=MODEL)
    if out.get("ok"):
        out["note"] = f"動画を裏で作り始めた（{duration} 秒、1〜3 分くらい）。できたらこの発言への返信で添付される。今日あと {DAILY_LIMIT - used - 1} 本。いまは一言だけ返せばいい"
    return out
