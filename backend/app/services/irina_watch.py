"""イリーナの「見張っとく」— 頼まれた条件がそろったら、頼んだ本人にだけメンションで知らせる。

「揃ったら教えて」に応える。本人が条件を決めた通知は「頼まれていない手助け」にならない（少人数グループの AI の調査から）。

種類（会話の `watch` ツールから登録。1 回知らせたら終わり）:
  - gather … 同じ VC（いちばん人が多い VC / 指定の VC）に人間が N 人以上、`CONFIRM_SEC`（既定 150 秒）そろったままなら
             （人数が境目を行き来しても何度も鳴らない）。頼んだ本人がもうその VC にいれば知らせずに終える
  - time   … 指定の時刻になったら（リマインド。本文つき）
  - 特定の人の出入りを見張る join は v1 では受け付けない（相手の同意が無い。2026-11-13 の審査）
既定の期限は次の朝 5 時（このサーバーの「1 日」の区切り）。最長 7 日。

届け方: 頼んだ発言への返信として、イリーナ（Grok）が知らせる。メンションは頼んだ本人だけ。
Grok が答えられない（xAI のクレジット切れなど）ときは定型文で送る。届いてから FIRED にする（届かずに消えない）。
オーナーの許可が要る（notify_gate の `discord_watch`、既定オフ）。オフのあいだは登録もしない（できない約束をしない）。
判定は決定的（VC の入退室イベントと 20 秒ごとの時刻チェック）。LLM で見回らない。
"""
import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

import discord

from .. import db
from . import notify_gate

JST = timezone(timedelta(hours=9))
GATE_KIND = "discord_watch"
MAX_ACTIVE_PER_USER = 5
MAX_ACTIVE_PER_GUILD = 20
MAX_DAYS = 7
CHECK_INTERVAL_SEC = 20
CONFIRM_SEC = float(os.getenv("IRINA_WATCH_CONFIRM_SEC") or "150")
ACTIVE, FIRING, FIRED, CANCELLED, EXPIRED, SKIPPED = "active", "firing", "fired", "cancelled", "expired", "skipped"

_inited = False
_loop_task: Optional[asyncio.Task] = None
_client: Optional[discord.Client] = None
Notify = Callable[[discord.Message, str, int], Awaitable[bool]]   # (元の発言, Grok に渡す説明, メンションする user_id) → 届いたか
_notify: Optional[Notify] = None
_confirming: Dict[int, asyncio.Task] = {}   # 人数がそろってから CONFIRM_SEC 待っている見張り


def _init() -> None:
    global _inited
    if _inited:
        return
    with db._connect() as c:
        c.execute("""
        CREATE TABLE IF NOT EXISTS irina_watches (
            id           INTEGER PRIMARY KEY,
            guild_id     TEXT NOT NULL,
            channel_id   TEXT NOT NULL,
            message_id   TEXT NOT NULL,
            requester_id TEXT NOT NULL,
            requester_name TEXT,
            kind         TEXT NOT NULL,
            params_json  TEXT NOT NULL,
            note         TEXT,
            status       TEXT NOT NULL,
            created_at   TEXT NOT NULL,
            expires_at   TEXT NOT NULL,
            fired_at     TEXT
        )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_irina_watches_active ON irina_watches(guild_id, status)")
    _inited = True


def register_notify(fn: Notify) -> None:
    global _notify
    _notify = fn


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _next_5am() -> datetime:
    now = datetime.now(JST)
    t = now.replace(hour=5, minute=0, second=0, microsecond=0)
    if now >= t:
        t += timedelta(days=1)
    return t.astimezone(timezone.utc)


def _parse_time(value: str) -> Optional[datetime]:
    """「HH:MM」（JST。過ぎていれば翌日。0〜4 時は深夜＝次の夜明け前）か ISO 形式"""
    value = (value or "").strip()
    if not value:
        return None
    try:
        if len(value) <= 5 and ":" in value:
            h, m = [int(x) for x in value.split(":")]
            now = datetime.now(JST)
            t = now.replace(hour=h % 24, minute=m, second=0, microsecond=0)
            if t <= now:
                t += timedelta(days=1)
            return t.astimezone(timezone.utc)
        t = datetime.fromisoformat(value)
        if t.tzinfo is None:
            t = t.replace(tzinfo=JST)
        return t.astimezone(timezone.utc)
    except ValueError:
        return None


def _rows(where: str, args: tuple) -> List[Dict[str, Any]]:
    _init()
    with db._connect() as c:
        cur = c.execute(f"SELECT * FROM irina_watches WHERE {where}", args)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def _set_status(watch_id: int, status: str) -> None:
    with db._connect() as c:
        c.execute("UPDATE irina_watches SET status = ?, fired_at = ? WHERE id = ?", (status, _now().isoformat(), watch_id))


def _busiest_vc(guild: discord.Guild, channel_id: Optional[str] = None):
    """(VC, その VC の人間のリスト)。channel_id が無ければいちばん人が多い VC（「そろった」は同じ VC に集まること）"""
    afk = getattr(guild, "afk_channel", None)
    best, best_humans = None, []
    for ch in list(guild.voice_channels) + list(guild.stage_channels):
        if afk is not None and ch.id == afk.id:
            continue
        if channel_id and str(ch.id) != str(channel_id):
            continue
        humans = [m for m in ch.members if not m.bot]
        if len(humans) > len(best_humans) or best is None:
            best, best_humans = ch, humans
    return best, best_humans


def describe(w: Dict[str, Any]) -> str:
    p = json.loads(w.get("params_json") or "{}")
    exp = datetime.fromisoformat(w["expires_at"]).astimezone(JST)
    if w["kind"] == "gather":
        where = f"VC『{p.get('channel_name')}』" if p.get("channel_id") else "どこかの VC"
        what = f"{where}に {p.get('min_people')} 人以上そろったら"
    elif w["kind"] == "join":
        what = f"{p.get('user_name') or p.get('user_id')} が VC に入ったら"
    else:
        at = datetime.fromisoformat(p["at"]).astimezone(JST)
        what = f"{at:%m/%d %H:%M} になったら"
    return f"#{w['id']} {what}（{w['requester_name']} 宛て・{exp:%m/%d %H:%M} まで）" + (f" メモ: {w['note']}" if w.get("note") else "")


def set_watch(message: discord.Message, kind: str, *, min_people: Optional[int] = None, channel_id: Optional[str] = None,
              user_id: Optional[str] = None, at: Optional[str] = None, note: Optional[str] = None,
              hours: Optional[float] = None, in_minutes: Optional[float] = None) -> Dict[str, Any]:
    _init()
    if not notify_gate.allowed(GATE_KIND):
        return {"error": "見張って知らせる機能は、オーナーがまだ許可していない（管理画面の『自動で送る通知』で許可されると使える）。いまは約束しないで"}
    guild = message.guild
    gid, uid = str(guild.id), str(message.author.id)
    active = _rows("guild_id = ? AND status = ?", (gid, ACTIVE))
    if sum(1 for w in active if w["requester_id"] == uid) >= MAX_ACTIVE_PER_USER:
        return {"error": f"この人の見張りはもう {MAX_ACTIVE_PER_USER} 件ある。どれか消してから"}
    if len(active) >= MAX_ACTIVE_PER_GUILD:
        return {"error": "見張りが多すぎる"}
    params: Dict[str, Any] = {}
    expires = max(_next_5am(), _now() + timedelta(hours=3))   # 朝 5 時直前に頼まれてもすぐ切れないように
    if hours:
        expires = _now() + timedelta(hours=max(0.1, min(float(hours), MAX_DAYS * 24)))
    if kind == "gather":
        n = int(min_people or 0)
        if not 2 <= n <= 16:
            return {"error": "min_people は 2〜16"}
        params["min_people"] = n
        if channel_id:
            ch = guild.get_channel(int(channel_id)) if str(channel_id).isdigit() else None
            if not isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
                return {"error": "channel_id が VC ではない"}
            params.update(channel_id=str(ch.id), channel_name=ch.name)
        ch_now, humans_now = _busiest_vc(guild, params.get("channel_id"))
        if len(humans_now) >= n:
            return {"error": f"もう VC『{ch_now.name}』に {len(humans_now)} 人いる。見張るまでもない"}
    elif kind == "join":
        return {"error": "特定の人の出入りは見張らない（相手の同意が無いので）。「N 人そろったら」ならできる"}
    elif kind == "time":
        t = _now() + timedelta(minutes=float(in_minutes)) if in_minutes else _parse_time(at or "")
        if t is None or t <= _now():
            return {"error": "at は HH:MM（日本時間）か ISO 形式の未来の時刻"}
        if t > _now() + timedelta(days=MAX_DAYS):
            return {"error": f"{MAX_DAYS} 日より先は無理"}
        params["at"] = t.isoformat()
        expires = t + timedelta(minutes=10)
    else:
        return {"error": "kind は gather / time"}
    with db._connect() as c:
        cur = c.execute(
            "INSERT INTO irina_watches (guild_id, channel_id, message_id, requester_id, requester_name, kind, params_json, note, status, created_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (gid, str(message.channel.id), str(message.id), uid, getattr(message.author, "display_name", message.author.name),
             kind, json.dumps(params, ensure_ascii=False), (note or "")[:300], ACTIVE, _now().isoformat(), expires.isoformat()))
        wid = int(cur.lastrowid)
    w = _rows("id = ?", (wid,))[0]
    print(f"[watch] set {describe(w)}")
    return {"ok": True, "watch": describe(w), "note": "条件がそろったら、この発言への返信で本人にメンションして知らせる"}


def list_watches(guild_id: str, requester_id: Optional[str] = None) -> List[str]:
    rows = _rows("guild_id = ? AND status = ?", (guild_id, ACTIVE))
    return [describe(w) for w in rows if requester_id is None or w["requester_id"] == requester_id]


def cancel(guild_id: str, watch_id: int, requester_id: str, is_admin: bool = False) -> Dict[str, Any]:
    rows = _rows("guild_id = ? AND id = ? AND status = ?", (guild_id, int(watch_id), ACTIVE))
    if not rows:
        return {"error": "その見張りは無い（もう終わったか、番号が違う）"}
    if rows[0]["requester_id"] != requester_id and not is_admin:
        return {"error": "頼んだ本人しか消せない"}
    _set_status(int(watch_id), CANCELLED)
    return {"ok": True}


def _claim(watch_id: int) -> bool:
    """ACTIVE → FIRING に 1 回だけ変える（同時に来たイベントで 2 回知らせない）"""
    with db._connect() as c:
        cur = c.execute("UPDATE irina_watches SET status = ? WHERE id = ? AND status = ?", (FIRING, watch_id, ACTIVE))
        return cur.rowcount == 1


async def _fire(w: Dict[str, Any], detail: str) -> None:
    wid = int(w["id"])
    if not _claim(wid):
        return
    print(f"[watch] fire #{wid} {detail}")
    if not notify_gate.allowed(GATE_KIND) or _client is None:
        _set_status(wid, SKIPPED)
        return
    try:
        ch = _client.get_channel(int(w["channel_id"])) or await _client.fetch_channel(int(w["channel_id"]))
        msg = await ch.fetch_message(int(w["message_id"]))
    except Exception as e:
        print(f"[watch] 元の発言が見つからない #{wid}: {type(e).__name__}")
        _set_status(wid, SKIPPED)
        return
    note = (f"（{w['requester_name']} に頼まれていた見張り #{wid} の条件がそろった: {detail}。"
            + (f"頼まれたときのメモ: {w['note']}。" if w.get("note") else "")
            + "本人に知らせる返信を。メンションはこちらで付ける）")
    delivered = False
    if _notify is not None:
        try:
            delivered = bool(await _notify(msg, note, int(w["requester_id"])))
        except Exception as e:
            print(f"[watch] Grok で知らせるのに失敗 #{wid}: {type(e).__name__}: {e}")
    if not delivered:
        # Grok が答えられないとき（xAI のクレジット切れなど）も、約束した知らせは定型文で届ける
        uid = int(w["requester_id"])
        text = f"<@{uid}> 見張り #{wid}: {detail}" + (f"（メモ: {w['note']}）" if w.get("note") else "")
        try:
            await msg.reply(text, mention_author=False,
                            allowed_mentions=discord.AllowedMentions(users=[discord.Object(id=uid)], everyone=False, roles=False))
            delivered = True
            print(f"[watch] #{wid} は定型文で知らせた")
        except Exception as e:
            print(f"[watch] 定型文でも送れなかった #{wid}: {type(e).__name__}: {e}")
    _set_status(wid, FIRED if delivered else ACTIVE)   # 届かなければ次のチェックでもう一度


def _gather_state(guild: discord.Guild, w: Dict[str, Any]):
    p = json.loads(w["params_json"])
    ch, humans = _busiest_vc(guild, p.get("channel_id"))
    ok = ch is not None and len(humans) >= int(p["min_people"])
    return ok, ch, humans


async def _confirm_gather(guild: discord.Guild, w: Dict[str, Any]) -> None:
    """そろってから CONFIRM_SEC 待ち、まだそろっていれば知らせる。本人がもうその VC にいれば知らせずに終える"""
    wid = int(w["id"])
    try:
        await asyncio.sleep(CONFIRM_SEC)
        fresh = _rows("id = ? AND status = ?", (wid, ACTIVE))
        if not fresh:
            return
        ok, ch, humans = _gather_state(guild, fresh[0])
        if not ok:
            print(f"[watch] #{wid} はそろったが {CONFIRM_SEC:.0f} 秒もたなかった（見張りは続ける）")
            return
        if any(str(m.id) == fresh[0]["requester_id"] for m in humans):
            _set_status(wid, SKIPPED)
            print(f"[watch] #{wid} は本人がもう VC『{ch.name}』にいるので知らせずに終えた")
            return
        names = "・".join(m.display_name for m in humans[:8])
        await _fire(fresh[0], f"VC『{ch.name}』に {len(humans)} 人（{names}）")
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print(f"[watch] confirm failed #{wid}: {type(e).__name__}: {e}")
    finally:
        _confirming.pop(wid, None)


async def on_voice_change(guild: discord.Guild) -> None:
    """VC の入退室のたびに呼ぶ（bot.on_voice_state_update）"""
    try:
        for w in _rows("guild_id = ? AND status = ? AND kind = 'gather'", (str(guild.id), ACTIVE)):
            wid = int(w["id"])
            ok, _, _ = _gather_state(guild, w)
            if ok and wid not in _confirming:
                _confirming[wid] = asyncio.create_task(_confirm_gather(guild, w))
    except Exception as e:
        print(f"[watch] voice change failed: {type(e).__name__}: {e}")


async def _tick() -> None:
    now = _now()
    for w in _rows("status = ?", (ACTIVE,)):
        if w["kind"] == "time":
            at = datetime.fromisoformat(json.loads(w["params_json"])["at"])
            if at <= now:
                await _fire(w, f"{at.astimezone(JST):%H:%M} になった")
                continue
        if datetime.fromisoformat(w["expires_at"]) <= now:
            _set_status(int(w["id"]), EXPIRED)
            print(f"[watch] expired #{w['id']}")


async def _loop() -> None:
    while True:
        try:
            await _tick()
        except Exception as e:
            print(f"[watch] tick failed: {type(e).__name__}: {e}")
        await asyncio.sleep(CHECK_INTERVAL_SEC)


def start(client: discord.Client) -> None:
    """on_ready から。プロセスで 1 回だけ"""
    global _loop_task, _client
    _client = client
    _init()
    with db._connect() as c:   # 知らせる途中で落ちた見張りは、もう一度知らせる対象に戻す
        c.execute("UPDATE irina_watches SET status = ? WHERE status = ?", (ACTIVE, FIRING))
    if _loop_task is None or _loop_task.done():
        _loop_task = asyncio.create_task(_loop())
