"""イリーナの「仕分け係」— 発言を Grok に渡す前に、安いモデルで「そのまま返せるか / 裏方の下調べが要るか / 大きな仕事か」を決める。

なぜ: Grok に delegate を任せると、自分で fetch_url を何十回も回して遅く高くなった（1 問 116 秒・$0.52、2026-11-13 の実測）。
「喋るか・どう答えるか」と「何を調べるか」を分け、調べ物は先に裏方（irina_workers の quick）に回して、
Grok は結果を手にした状態で 1 回で答える（調査 D・A: GroupGPT / OpenClaw / Decisions API の型）。

  - chat     … そのまま Grok が答える（雑談・煽り・音楽や VC の操作・1 回の検索で足りる質問）
  - research … 先に裏方が調べ、その結果を Grok に添える（値段・セール・比較・仕様・ニュース・正確さが要る事実）
  - deep     … 裏で大きな仕事を始め（irina_tasks）、Grok は一言だけ返す。終わったら元の発言への返信で伝える

モデル: `IRINA_ROUTER_MODEL`（既定 gpt-6-luna、思考なし・構造化出力。1 回 約 $0.0001・2 秒）。
失敗・時間切れ（`ROUTER_TIMEOUT_SEC`）・OpenAI が無いときは chat 扱い（何もしない）。`IRINA_ROUTER=0` で止める。
"""
import asyncio
import json
import os
import time
from typing import Any, Dict, Optional

from . import llm_budget

MODEL = os.getenv("IRINA_ROUTER_MODEL") or "gpt-6-luna"
ROUTER_TIMEOUT_SEC = 6
SHORT_CHARS = 8   # これより短い発言は仕分けしない（「ｗｗ」「rdy」など）

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["route", "brain", "task"],
    "properties": {
        "route": {"type": "string", "enum": ["chat", "research", "deep"]},
        "brain": {"type": "string", "enum": ["gpt", "claude", "both"]},
        "task": {"type": "string"},
    },
}

INSTRUCTIONS = """Discord の身内サーバー（ゲームと音楽）に住むキャラクター bot「イリーナ」への発言を仕分ける。最後の発言だけを仕分ける（直前の流れは参考）。

route:
- chat: 雑談・煽り・ノリ・感想・挨拶。イリーナへの操作の依頼（曲を流す・止める・VC に入る/出る・キュー・画像や動画を作る・覚えて/忘れて）。キャラ自身への質問。1 回の検索で答えられる簡単な質問。迷ったら chat
- research: 確かめた事実が要る質問。値段・セール・比較・仕様・発売日・パッチ・ニュース・ルール・おすすめを根拠つきで、など。複数の情報源やこのボットのデータ（再生履歴・ゲーム置き場）を見る必要があるもの
- deep: その場では終わらない大きな仕事。企画・計画・長い文章・コードを書く・詳しい調査レポート・作り込んだ比較表

brain:
- gpt: 速い Web 調べ・最新の事実（既定）
- claude: 考える・正確さ・文章・計画・コード
- both: 発言が「両方に聞いて」「比べて確かめて」と言っているとき、または意見が割れそうな判断

task: research / deep のとき、裏方への依頼文。口調やスラングを抜いて中立に、具体的に（誰が何を知りたいか・条件・欲しい形。「日本の値段」「4 人」など条件は残す）。chat なら空文字。"""

_client = None


def enabled() -> bool:
    return bool(os.getenv("OPENAI_API_KEY")) and os.getenv("IRINA_ROUTER", "1") != "0"


def _openai():
    global _client
    if _client is None:
        from openai import AsyncOpenAI
        _client = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY"), timeout=ROUTER_TIMEOUT_SEC, max_retries=0)
    return _client


async def route(text: str, recent: str = "", *, requester: str = "") -> Optional[Dict[str, Any]]:
    """{"route", "brain", "task", "seconds"} を返す。仕分けしない・できないときは None（＝chat）"""
    text = (text or "").strip()
    if not enabled() or len(text) < SHORT_CHARS or not llm_budget.agent_allowed("openai"):
        return None
    prompt = (f"（直前の流れ）\n{recent}\n\n" if recent else "") + f"（仕分ける発言）{requester}: {text}"
    started = time.monotonic()
    try:
        r = await asyncio.wait_for(_openai().responses.create(
            model=MODEL, instructions=INSTRUCTIONS, input=prompt, reasoning={"effort": "none"},
            text={"format": {"type": "json_schema", "name": "route", "schema": SCHEMA, "strict": True}},
        ), timeout=ROUTER_TIMEOUT_SEC)
        out = json.loads(r.output_text)
        llm_budget.log("openai", MODEL, "irina_router", llm_budget.openai_cost(MODEL, r.usage))
    except Exception as e:
        print(f"[router] 仕分けに失敗（chat 扱い）: {type(e).__name__}: {str(e)[:120]}")
        return None
    out["seconds"] = round(time.monotonic() - started, 1)
    if out.get("route") not in ("research", "deep") or not str(out.get("task") or "").strip():
        out["route"] = "chat"
    print(f"[router] {out['route']} {out.get('brain')} {out['seconds']}s | {text[:40]!r}" + (f" → {out['task'][:60]!r}" if out["route"] != "chat" else ""))
    return out
