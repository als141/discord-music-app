"""LLM の月の上限と費用の記録。

オーナー指定（2026-10-11）: Claude は月 $100 まで。X の観測（Grok）は月 $20 を既定にする。
オーナー指定（2026-11-13）: イリーナの裏方（委任）にも Claude と OpenAI を月 $100 ずつ使ってよい。
  Claude は既存の自動処理と同じ枠（合計 $100）、OpenAI は別枠 $100。
超えたら、その月はその vendor の自動処理・委任を止め、1 日 1 回だけログに出す。
IRINA_CLAUDE_MONTHLY_USD / IRINA_GROK_MONTHLY_USD / IRINA_OPENAI_MONTHLY_USD で変えられる。費用は scene_llm_cost に 1 回ずつ残る。
イリーナの会話（Grok）の費用は vendor="xai-chat" で記録だけする（上限は掛けない。X 観測の $20 枠と混ぜない）。
"""
import os
from datetime import datetime, timedelta, timezone
from typing import Dict

from .. import db

JST = timezone(timedelta(hours=9))
_warned: Dict[str, str] = {}

# $/100 万トークン（入力, 出力）。2026-10-11 時点の公式の値。web 検索は 1 回 $0.01
PRICES: Dict[str, tuple] = {
    "claude-fable-5-2": (8.0, 40.0),
    "claude-fable-5-1": (10.0, 50.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),   # 入力 10 万トークン以下のとき（超えると $0.50/$2.50）
}
SEARCH_USD = 0.01
# キャッシュの読み出しは入力の何倍か（書き込みは 5 分の TTL で 1.25 倍）
CACHE_READ = {"claude-fable-5-2": 0.025, "claude-fable-5-1": 0.025, "claude-opus-5-5": 0.05}

# OpenAI: $/100 万トークン（入力, キャッシュ済み入力, 出力）。2026-11 の pricing ページ。web_search は 1 回 $0.01
OPENAI_PRICES: Dict[str, tuple] = {
    "gpt-6-astra": (10.0, 1.0, 50.0),
    "gpt-6.1-sol": (2.0, 0.10, 10.0),
    "gpt-6-sol": (2.0, 0.20, 10.0),
    "gpt-6.1-terra": (1.0, 0.05, 5.0),
    "gpt-6-luna": (0.10, 0.01, 0.50),
}
OPENAI_SEARCH_USD = 0.01


def openai_cost(model: str, usage, searches: int = 0) -> float:
    """OpenAI Responses API の usage から費用"""
    pin, pcached, pout = OPENAI_PRICES.get(model, (2.0, 0.2, 10.0))
    inp = getattr(usage, "input_tokens", 0) or 0
    cached = getattr(getattr(usage, "input_tokens_details", None), "cached_tokens", 0) or 0
    out = getattr(usage, "output_tokens", 0) or 0
    return (inp - cached) / 1e6 * pin + cached / 1e6 * pcached + out / 1e6 * pout + searches * OPENAI_SEARCH_USD


def cost(model: str, usage) -> float:
    """Anthropic の usage から費用（キャッシュの書き込み/読み出しと web 検索の回数も足す）"""
    pin, pout = PRICES.get(model, (4.0, 20.0))
    if model == "claude-haiku-5-5" and (getattr(usage, "input_tokens", 0) or 0) > 100_000:
        pin, pout = 0.50, 2.50
    stu = getattr(usage, "server_tool_use", None)
    searches = (getattr(stu, "web_search_requests", 0) or 0) if stu else 0
    cw = getattr(usage, "cache_creation_input_tokens", 0) or 0
    cr = getattr(usage, "cache_read_input_tokens", 0) or 0
    return ((getattr(usage, "input_tokens", 0) or 0) / 1e6 * pin + (getattr(usage, "output_tokens", 0) or 0) / 1e6 * pout
            + cw / 1e6 * pin * 1.25 + cr / 1e6 * pin * CACHE_READ.get(model, 0.1) + searches * SEARCH_USD)


def _cap(vendor: str) -> float:
    if vendor == "anthropic":
        return float(os.getenv("IRINA_CLAUDE_MONTHLY_USD") or 100)
    if vendor == "xai":
        return float(os.getenv("IRINA_GROK_MONTHLY_USD") or 20)
    if vendor == "openai":
        return float(os.getenv("IRINA_OPENAI_MONTHLY_USD") or 100)
    return float("inf")


def _month_start() -> str:
    now = datetime.now(JST)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()


def log(vendor: str, model: str, purpose: str, usd: float) -> None:
    try:
        with db._connect() as c:
            c.execute("INSERT INTO scene_llm_cost (at, vendor, model, purpose, usd) VALUES (?, ?, ?, ?, ?)",
                      (datetime.now(timezone.utc).isoformat(), vendor, model, purpose, float(usd or 0)))
    except Exception as e:
        print(f"[llm-budget] log failed: {type(e).__name__}: {e}")


def month_to_date(vendor: str) -> float:
    with db._connect() as c:
        r = c.execute("SELECT COALESCE(SUM(usd), 0) FROM scene_llm_cost WHERE vendor = ? AND at >= ?", (vendor, _month_start())).fetchone()
    return float(r[0] or 0)


def agent_month_to_date(vendor: str) -> float:
    """イリーナの裏方（purpose が irina_ で始まるもの）だけの今月の費用"""
    with db._connect() as c:
        r = c.execute("SELECT COALESCE(SUM(usd), 0) FROM scene_llm_cost WHERE vendor = ? AND at >= ? AND purpose LIKE 'irina_%'",
                      (vendor, _month_start())).fetchone()
    return float(r[0] or 0)


def agent_allowed(vendor: str) -> bool:
    """裏方（仕分け・下調べ・裏仕事）が使ってよいか。vendor 全体の上限に加えて、裏方だけの月の上限
    （Claude は既存の選曲・界隈・ゲームと $100 を共用なので、裏方は既定 $50 まで。`IRINA_AGENT_CLAUDE_MONTHLY_USD`）"""
    if not allowed(vendor):
        return False
    cap = {"anthropic": float(os.getenv("IRINA_AGENT_CLAUDE_MONTHLY_USD") or 50),
           "openai": float(os.getenv("IRINA_AGENT_OPENAI_MONTHLY_USD") or 100)}.get(vendor)
    if cap is None:
        return True
    try:
        spent = agent_month_to_date(vendor)
    except Exception:
        return True
    if spent < cap:
        return True
    today = datetime.now(JST).strftime("%Y-%m-%d")
    if _warned.get("agent:" + vendor) != today:
        _warned["agent:" + vendor] = today
        print(f"[llm-budget] イリーナの裏方の {vendor} が今月 ${spent:.2f} で上限 ${cap:.0f} に達したので止めています")
    return False


def allowed(vendor: str) -> bool:
    try:
        spent = month_to_date(vendor)
    except Exception:
        return True
    cap = _cap(vendor)
    if spent < cap:
        return True
    today = datetime.now(JST).strftime("%Y-%m-%d")
    if _warned.get(vendor) != today:
        _warned[vendor] = today
        print(f"[llm-budget] {vendor} は今月 ${spent:.2f} で上限 ${cap:.0f} に達したので、自動処理を止めています")
    return False
