"""イリーナの「裏でやっとく」— 時間のかかる仕事をバックグラウンドで回し、終わったら元の発言への返信で知らせる。

- Grok が `delegate(background=true)` / `generate_video` を呼ぶと、ここで仕事を登録して ⏳ を元の発言に付け、
  裏で裏方（irina_workers の deep。Claude Opus 5.5 / GPT-6.1 Sol）や動画生成を回す
- 終わったら irina_chat.deliver() が、同じチャンネルの会話の続きとして Grok に結果を渡し、
  イリーナの口調で元の発言に返信する（新しい投稿ではなく返信。メンション通知は飛ばさない）。⏳ は ✅ / ❌ に替える
- 長い結果は Markdown ファイルにして添付する（本文は要点）
- 再起動で止まった仕事は起動時に「中断」にして ⚠️ を付ける（やり直しはしない）
- 上限: 同時に走るのは 1 サーバー 2 件まで、1 日（5 時区切り）`IRINA_TASKS_DAILY`（既定 30）件まで
"""
import asyncio
import io
import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

import discord

from .. import db
from . import irina_workers

JST = timezone(timedelta(hours=9))
DAILY_LIMIT = int(os.getenv("IRINA_TASKS_DAILY") or "30")
CONCURRENT_PER_GUILD = 2
PENDING, DONE, FAILED, INTERRUPTED = "running", "done", "failed", "interrupted"

_running: Dict[int, asyncio.Task] = {}
_inited = False
_recovered = False


def _init() -> None:
    global _inited
    if _inited:
        return
    with db._connect() as c:
        c.execute("""
        CREATE TABLE IF NOT EXISTS agent_tasks (
            id             INTEGER PRIMARY KEY,
            guild_id       TEXT NOT NULL,
            channel_id     TEXT NOT NULL,
            message_id     TEXT NOT NULL,
            requester_id   TEXT,
            requester_name TEXT,
            kind           TEXT NOT NULL,
            brief          TEXT NOT NULL,
            brain          TEXT,
            status         TEXT NOT NULL,
            result_json    TEXT,
            cost_usd       REAL NOT NULL DEFAULT 0,
            created_at     TEXT NOT NULL,
            finished_at    TEXT
        )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_agent_tasks_guild ON agent_tasks(guild_id, created_at DESC)")
    _inited = True


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _day_start_utc() -> str:
    """このサーバーの 1 日は午前 5 時区切り"""
    now = datetime.now(JST)
    start = (now - timedelta(hours=5)).replace(hour=5, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).isoformat()


def _counts(guild_id: str) -> Dict[str, int]:
    with db._connect() as c:
        running = c.execute("SELECT COUNT(*) FROM agent_tasks WHERE guild_id = ? AND status = ?", (guild_id, PENDING)).fetchone()[0]
        today = c.execute("SELECT COUNT(*) FROM agent_tasks WHERE guild_id = ? AND created_at >= ?", (guild_id, _day_start_utc())).fetchone()[0]
    return {"running": int(running), "today": int(today)}


def _insert(message: discord.Message, kind: str, brief: str, brain: Optional[str]) -> int:
    with db._connect() as c:
        cur = c.execute(
            "INSERT INTO agent_tasks (guild_id, channel_id, message_id, requester_id, requester_name, kind, brief, brain, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (str(message.guild.id), str(message.channel.id), str(message.id), str(message.author.id),
             getattr(message.author, "display_name", message.author.name), kind, brief[:4000], brain, PENDING, _now()))
        return int(cur.lastrowid)


def _finish(task_id: int, status: str, result: Dict[str, Any], cost: float) -> None:
    with db._connect() as c:
        c.execute("UPDATE agent_tasks SET status = ?, result_json = ?, cost_usd = ?, finished_at = ? WHERE id = ?",
                  (status, json.dumps(result, ensure_ascii=False)[:60000], float(cost or 0), _now(), task_id))


def recent(guild_id: str, limit: int = 10) -> List[Dict[str, Any]]:
    _init()
    with db._connect() as c:
        rows = c.execute("SELECT id, requester_name, kind, brief, brain, status, cost_usd, created_at, finished_at FROM agent_tasks"
                         " WHERE guild_id = ? ORDER BY id DESC LIMIT ?", (guild_id, limit)).fetchall()
    keys = ["id", "requester_name", "kind", "brief", "brain", "status", "cost_usd", "created_at", "finished_at"]
    return [dict(zip(keys, r)) for r in rows]


async def _react(message: discord.Message, add: Optional[str] = None, remove: Optional[str] = None) -> None:
    try:
        if remove:
            await message.remove_reaction(remove, message.guild.me)
        if add:
            await message.add_reaction(add)
    except Exception:
        pass


# 結果を Grok に渡して返信させる関数（irina_chat が登録する。循環 import を避けるため）
Deliver = Callable[[discord.Message, str, List[discord.File]], Awaitable[None]]
_deliver: Optional[Deliver] = None


def register_deliver(fn: Deliver) -> None:
    global _deliver
    _deliver = fn


def worker_ctx(message: discord.Message) -> Dict[str, Any]:
    guild = message.guild
    channel_ids = [str(ch.id) for ch in guild.channels] + [str(t.id) for t in guild.threads]
    return {
        "guild_id": str(guild.id), "guild_name": guild.name, "channel_id": str(message.channel.id),
        "channel_name": getattr(message.channel, "name", "?"), "channel_ids": channel_ids,
        "requester_id": str(message.author.id), "requester_name": getattr(message.author, "display_name", message.author.name),
    }


def can_start(guild_id: str) -> Optional[str]:
    """始められないときは理由を返す"""
    _init()
    n = _counts(guild_id)
    if n["running"] >= CONCURRENT_PER_GUILD:
        return f"いま裏で {n['running']} 件動いている（同時に {CONCURRENT_PER_GUILD} 件まで）。終わってから"
    if n["today"] >= DAILY_LIMIT:
        return f"今日の裏仕事の上限（{DAILY_LIMIT} 件）に達した"
    return None


def start(message: discord.Message, kind: str, brief: str, job: Callable[[], Awaitable[Dict[str, Any]]],
          *, brain: Optional[str] = None) -> Dict[str, Any]:
    """仕事を登録して裏で走らせる。job() は {"report": Grok に渡す結果の説明, "files": [discord.File], "cost_usd", "ok"} を返す"""
    reason = can_start(str(message.guild.id))
    if reason:
        return {"ok": False, "error": reason}
    task_id = _insert(message, kind, brief, brain)

    async def runner() -> None:
        started = time.monotonic()
        await _react(message, add="⏳")
        status, result, cost = FAILED, {"ok": False}, 0.0
        try:
            result = await job()
            cost = float(result.get("cost_usd") or 0)
            status = DONE if result.get("ok") else FAILED
        except Exception as e:
            result = {"ok": False, "report": f"裏の仕事が失敗した: {type(e).__name__}: {str(e)[:300]}"}
            print(f"[tasks] #{task_id} {kind} failed: {type(e).__name__}: {e}")
        files = result.pop("files", None) or []
        await asyncio.to_thread(_finish, task_id, status, {k: v for k, v in result.items() if k != "files"}, cost)
        print(f"[tasks] #{task_id} {kind} {status} in {time.monotonic() - started:.0f}s ${cost:.4f}")
        if _deliver is not None:
            note = (f"（裏で頼まれていた仕事 #{task_id} が{'終わった' if status == DONE else '失敗した'}。"
                    f"依頼者: {getattr(message.author, 'display_name', message.author.name)}。依頼: {brief}\n\n"
                    f"{result.get('report') or ''}\n\n"
                    "これを依頼者への返事として、この発言に返信する形で伝えて。"
                    + ("全文はファイルで添付されるので、本文は要点だけでいい。" if files else "")
                    + "）")
            try:
                await _deliver(message, note, files)
            except Exception as e:
                print(f"[tasks] #{task_id} deliver failed: {type(e).__name__}: {e}")
        await _react(message, add="✅" if status == DONE else "❌", remove="⏳")
        _running.pop(task_id, None)

    _running[task_id] = asyncio.create_task(runner())
    return {"ok": True, "task_id": task_id,
            "note": "裏で動き始めた。終わったらこの発言への返信で結果が届く（数分かかる）。いまは一言だけ返せばいい"}


def _report_from_worker(res: Dict[str, Any]) -> Dict[str, Any]:
    """irina_workers.run の結果を Grok に渡す説明文と添付ファイルにする"""
    parts: List[str] = []
    files: List[discord.File] = []
    for r in res.get("results") or []:
        head = f"【{r.get('brain')} / {r.get('model', '')} / {r.get('seconds', '?')} 秒】"
        if r.get("ok"):
            answer = str(r.get("answer") or "")
            srcs = r.get("sources") or []
            if len(answer) > irina_workers.LONG_ANSWER_CHARS:
                body = answer + ("\n\n出典:\n" + "\n".join(f"- {u}" for u in srcs) if srcs else "")
                files.append(discord.File(io.BytesIO(body.encode("utf-8")), filename=f"irina-{r.get('brain')}-result.md"))
                parts.append(head + "（長いので全文はファイルで添付）\n" + answer[:3500] + "…")
            else:
                parts.append(head + "\n" + answer + ("\n出典: " + " ".join(srcs[:5]) if srcs and "出典" not in answer else ""))
        elif r.get("refused"):
            parts.append(head + " 断られた（内容のせい）。必要ならイリーナ自身の知識で答える")
        else:
            parts.append(head + " 失敗: " + str(r.get("error")))
    return {"ok": bool(res.get("ok")), "report": "\n\n".join(parts), "files": files, "cost_usd": res.get("cost_usd", 0.0)}


def start_delegate(message: discord.Message, brief: str, brain: str) -> Dict[str, Any]:
    ctx = worker_ctx(message)
    picked = irina_workers.pick_brain(brain, "deep")

    async def job() -> Dict[str, Any]:
        res = await irina_workers.run(brief, ctx, brain=picked, depth="deep")
        return _report_from_worker(res)

    return start(message, "delegate", brief, job, brain=picked)


async def recover(client: discord.Client) -> None:
    """起動時: 前のプロセスで走っていた仕事を「中断」にして、元の発言の ⏳ を ⚠️ に替える。
    on_ready は再接続のたびに呼ばれるので、プロセスで 1 回だけ（このプロセスで走っている仕事を中断にしない）"""
    global _recovered
    if _recovered:
        return
    _recovered = True
    try:
        _init()
        with db._connect() as c:
            rows = c.execute("SELECT id, channel_id, message_id FROM agent_tasks WHERE status = ?", (PENDING,)).fetchall()
            c.execute("UPDATE agent_tasks SET status = ?, finished_at = ? WHERE status = ?", (INTERRUPTED, _now(), PENDING))
        for task_id, channel_id, message_id in rows:
            try:
                ch = client.get_channel(int(channel_id)) or await client.fetch_channel(int(channel_id))
                msg = await ch.fetch_message(int(message_id))
                await _react(msg, add="⚠️", remove="⏳")
            except Exception:
                pass
        if rows:
            print(f"[tasks] 再起動で止まった裏仕事 {len(rows)} 件を中断にした")
    except Exception as e:
        print(f"[tasks] recover failed: {type(e).__name__}: {e}")
