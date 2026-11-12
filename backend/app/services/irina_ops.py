"""イリーナの運用の記録と、オーナー用の集計（/admin の「イリーナの中身」）。

- `irina_turns`: 会話 1 回ごとの台帳（voice プロセスが書く）。本文は残さない。残すのは種類・仕分け・使った道具の回数・
  かかった秒数・費用・成否・頼んだ人の ID（オーナーかどうか）。頼んだ人の ID は「何人が呼んだか」を数えるためだけに使い、
  画面には人数しか出さない（人ごとの一覧は作らない。2026-11-13 の審査）
- `summary()`: 直近 N 日の集計（web プロセスの /admin/irina-ops から）。費用は scene_llm_cost、裏仕事は agent_tasks、
  見張りは irina_watches から
- 保持: 90 日（古い行は書くたびにときどき消す）
"""
import json
import random
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from .. import db
from . import llm_budget

JST = timezone(timedelta(hours=9))
KEEP_DAYS = 90
_inited = False


def _init() -> None:
    global _inited
    if _inited:
        return
    with db._connect() as c:
        c.execute("""
        CREATE TABLE IF NOT EXISTS irina_turns (
            id          INTEGER PRIMARY KEY,
            at          TEXT NOT NULL,
            guild_id    TEXT,
            channel_id  TEXT,
            kind        TEXT NOT NULL,
            route       TEXT,
            requester_id TEXT,
            is_owner    INTEGER NOT NULL DEFAULT 0,
            seconds     REAL,
            cost_usd    REAL NOT NULL DEFAULT 0,
            tools_json  TEXT,
            ok          INTEGER NOT NULL DEFAULT 1,
            error_kind  TEXT
        )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_irina_turns_at ON irina_turns(guild_id, at)")
    _inited = True


def log_turn(*, guild_id: str, channel_id: str, kind: str, route: Optional[str], requester_id: str, is_owner: bool,
             seconds: float, cost_usd: float, tools: Optional[Dict[str, int]], ok: bool, error_kind: Optional[str] = None) -> None:
    """失敗しても会話は止めない"""
    try:
        _init()
        now = datetime.now(timezone.utc)
        with db._connect() as c:
            c.execute(
                "INSERT INTO irina_turns (at, guild_id, channel_id, kind, route, requester_id, is_owner, seconds, cost_usd, tools_json, ok, error_kind)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (now.isoformat(), guild_id, channel_id, kind, route, requester_id, int(bool(is_owner)), round(float(seconds), 2),
                 float(cost_usd or 0), json.dumps(tools or {}, ensure_ascii=False), int(bool(ok)), error_kind))
            if random.random() < 0.02:
                c.execute("DELETE FROM irina_turns WHERE at < ?", ((now - timedelta(days=KEEP_DAYS)).isoformat(),))
    except Exception as e:
        print(f"[irina-ops] log failed: {type(e).__name__}: {e}")


def _pct(values: List[float], q: float) -> Optional[float]:
    if not values:
        return None
    if len(values) == 1:
        return round(values[0], 1)
    qs = statistics.quantiles(sorted(values), n=100, method="inclusive")
    return round(qs[min(98, max(0, int(q) - 1))], 1)


def _day(iso: str) -> str:
    """このサーバーの 1 日（午前 5 時区切り）"""
    return (datetime.fromisoformat(iso).astimezone(JST) - timedelta(hours=5)).strftime("%m/%d")


def summary(guild_id: str, days: int = 14) -> Dict[str, Any]:
    _init()
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with db._connect() as c:
        turns = c.execute("SELECT at, kind, route, requester_id, is_owner, seconds, cost_usd, tools_json, ok, error_kind"
                          " FROM irina_turns WHERE guild_id = ? AND at >= ? ORDER BY at", (guild_id, since)).fetchall()
        costs = c.execute("SELECT at, vendor, purpose, usd FROM scene_llm_cost WHERE at >= ?", (since,)).fetchall()
        try:
            tasks = c.execute("SELECT created_at, kind, status, cost_usd FROM agent_tasks WHERE guild_id = ? AND created_at >= ?",
                              (guild_id, since)).fetchall()
        except Exception:
            tasks = []
        try:
            watches = c.execute("SELECT created_at, kind, status, requester_id FROM irina_watches WHERE guild_id = ? AND created_at >= ?",
                                (guild_id, since)).fetchall()
        except Exception:
            watches = []

    by_day: Dict[str, Dict[str, Any]] = {}
    routes: Dict[str, int] = {}
    tools: Dict[str, int] = {}
    secs: List[float] = []
    callers = set()
    callers_nights: Dict[str, set] = {}
    errors: List[Dict[str, str]] = []
    for at, kind, route, rid, is_owner, seconds, cost, tools_json, ok, err in turns:
        d = by_day.setdefault(_day(at), {"turns": 0, "member_turns": 0, "members": set(), "errors": 0, "usd": 0.0})
        d["turns"] += 1
        if kind == "chat":
            routes[route or "chat"] = routes.get(route or "chat", 0) + 1
            if seconds:
                secs.append(float(seconds))
            if not is_owner:
                d["member_turns"] += 1
                d["members"].add(rid)
                callers.add(rid)
                callers_nights.setdefault(rid, set()).add(_day(at))
        for k, v in json.loads(tools_json or "{}").items():
            tools[k] = tools.get(k, 0) + int(v)
        if not ok:
            d["errors"] += 1
            errors.append({"at": datetime.fromisoformat(at).astimezone(JST).strftime("%m/%d %H:%M"), "kind": err or "?"})
    for at, vendor, purpose, usd in costs:
        if vendor in ("xai-chat", "openai") or (purpose or "").startswith("irina_"):
            d = by_day.setdefault(_day(at), {"turns": 0, "member_turns": 0, "members": set(), "errors": 0, "usd": 0.0})
            d["usd"] += float(usd or 0)
    daily = [{"day": k, "turns": v["turns"], "member_turns": v["member_turns"], "members": len(v["members"]),
              "errors": v["errors"], "usd": round(v["usd"], 3)} for k, v in sorted(by_day.items())]

    task_counts: Dict[str, int] = {}
    task_usd = 0.0
    for _, kind, status, cost in tasks:
        key = f"{kind}:{status}"
        task_counts[key] = task_counts.get(key, 0) + 1
        task_usd += float(cost or 0)
    from .app_auth import admin_ids
    owners = admin_ids()
    watch_counts: Dict[str, int] = {}
    watch_requesters = set()
    for _, kind, status, rid in watches:
        watch_counts[status] = watch_counts.get(status, 0) + 1
        if rid not in owners:
            watch_requesters.add(rid)

    month = {}
    for v in ("xai-chat", "anthropic", "openai"):
        try:
            month[v] = {"usd": round(llm_budget.month_to_date(v), 2),
                        "cap": None if llm_budget._cap(v) == float("inf") else llm_budget._cap(v)}
        except Exception:
            pass

    # 異常（オーナーが先に気づくための一覧。新しい順に最大 12 件）
    alerts: List[str] = []
    for e in errors[-8:][::-1]:
        alerts.append(f"{e['at']} 会話の失敗: {e['kind']}")
    failed = task_counts.get("delegate:failed", 0) + task_counts.get("video:failed", 0)
    if failed:
        alerts.append(f"裏仕事の失敗 {failed} 件（直近 {days} 日）")
    if task_counts.get("delegate:interrupted", 0) + task_counts.get("video:interrupted", 0):
        alerts.append("再起動で止まった裏仕事あり")
    if watch_counts.get("skipped"):
        alerts.append(f"知らせずに終えた見張り {watch_counts['skipped']} 件（本人が既にいた・元の発言が消えた等）")
    for v, m in month.items():
        if m.get("cap") and m["usd"] >= 0.8 * m["cap"]:
            alerts.append(f"{v} の今月の費用 ${m['usd']} が上限 ${m['cap']:.0f} の 8 割を超えた")

    return {
        "days": days,
        "daily": daily,
        "routes": routes,
        "tools": dict(sorted(tools.items(), key=lambda x: -x[1])),
        "latency": {"p50": _pct(secs, 50), "p95": _pct(secs, 95), "n": len(secs)},
        "member_callers": len(callers),                                     # 人数だけ
        "member_callers_2plus_nights": sum(1 for s in callers_nights.values() if len(s) >= 2),
        "tasks": task_counts, "tasks_usd": round(task_usd, 3),
        "watches": watch_counts, "member_watch_requesters": len(watch_requesters),
        "month": month,
        "alerts": alerts[:12],
    }
