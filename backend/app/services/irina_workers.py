"""イリーナの「中の人」— Grok（表の顔）から仕事を任される裏方（Claude / OpenAI）。

オーナー指定（2026-11-13）: 表で喋るのは Grok（アングラなノリ・入力もそのまま受ける）。
内部では Claude と OpenAI を月 $100 ずつ使ってよい。→ Grok が `delegate` ツールで依頼文を書いて渡し、
ここで Claude / GPT が調べ物・考え事をして「口調なしの中身」を返す。口調を付けて伝えるのは Grok。

頭脳（brain）:
  - claude … 深く考える・正確さが要る・長い文章・コード・設計（Claude Opus 5.5 / 急ぎは Sonnet 5.5）
  - gpt    … 速い調べ物・最新の事実の確認（GPT-6.1 Terra / 深くは GPT-6.1 Sol）
  - both   … 両方に同時に聞いて並べて返す（意見が割れそうなとき・確かめたいとき）
  - auto   … 急ぎ（quick）は gpt、じっくり（deep）は claude
深さ（depth）:
  - quick … その場で返す（1 分前後まで）
  - deep  … 裏で回す（数分。irina_tasks が走らせて、終わったら元の発言への返信で知らせる）

道具（どちらの頭脳も同じ）: Web 検索・Web 取得（サーバー側）、irina_api（このボットの API を GET で読む）、
discord_read（このサーバーの Discord を GET で読む。ほかのサーバーは読まない）、read_code（自分のソースコード）。
書き込み・投稿・再生は裏方にはさせない（操作は Grok がする）。

Claude が `refusal` で断ったときは refused=True を返し、Grok が自分で答える（アングラな話題は表の担当）。
費用は llm_budget に vendor ごとに記録し、月の上限を超えていたら呼ばない。
"""
import asyncio
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set

from . import irina_code, irina_tools, llm_budget

JST = timezone(timedelta(hours=9))

CLAUDE_DEEP_MODEL = os.getenv("IRINA_WORKER_CLAUDE_DEEP") or "claude-opus-5-5"
CLAUDE_QUICK_MODEL = os.getenv("IRINA_WORKER_CLAUDE_QUICK") or "claude-sonnet-5-5"
GPT_DEEP_MODEL = os.getenv("IRINA_WORKER_GPT_DEEP") or "gpt-6.1-sol"
GPT_QUICK_MODEL = os.getenv("IRINA_WORKER_GPT_QUICK") or "gpt-6.1-terra"
QUICK_TIMEOUT_SEC = 80
DEEP_TIMEOUT_SEC = 600
QUICK_ROUNDS = 6
DEEP_ROUNDS = 24
TOOL_RESULT_CHARS = 9000
LONG_ANSWER_CHARS = 1800   # これより長い結果は Markdown ファイルにして添付する（本文は Grok が要点を言う）
# 1 件あたりの費用の上限。超えたら道具を止めて、ここまでで結論を書かせる（Claude の枠は既存の自動処理と共用のため）
QUICK_MAX_USD = float(os.getenv("IRINA_WORKER_QUICK_MAX_USD") or "0.15")
DEEP_MAX_USD = float(os.getenv("IRINA_WORKER_DEEP_MAX_USD") or "1.0")
WRAP_UP = "（費用の上限に達したので、道具はここまで。ここまでで分かったことで結論を書いて）"

_anthropic = None
_openai = None


def claude_ok() -> bool:
    return bool(os.getenv("CLAUDE_API_KEY"))


def gpt_ok() -> bool:
    return bool(os.getenv("OPENAI_API_KEY"))


def _claude():
    global _anthropic
    if _anthropic is None:
        import anthropic
        _anthropic = anthropic.AsyncAnthropic(api_key=os.getenv("CLAUDE_API_KEY"), timeout=DEEP_TIMEOUT_SEC, max_retries=2)
    return _anthropic


def _gpt():
    global _openai
    if _openai is None:
        from openai import AsyncOpenAI
        _openai = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY"), timeout=DEEP_TIMEOUT_SEC, max_retries=2)
    return _openai


# ---------------------------------------------------------------------------
# 依頼の前提（どちらの頭脳にも同じものを渡す。口調は付けさせない）
# ---------------------------------------------------------------------------

def _system(ctx: Dict[str, Any], depth: str) -> str:
    now = datetime.now(JST)
    lines = [
        "あなたは Discord サーバーに住むキャラクター「イリーナ」の裏方（調べ物・考え事の担当）です。",
        "あなたの結果は、イリーナ本人が自分の口調に直してサーバーのメンバーに伝えます。だから口調・キャラ付け・挨拶・前置きは要りません。中身だけを日本語で返してください。",
        "",
        f"- いま: {now:%Y-%m-%d (%a) %H:%M} JST",
        f"- 場所: Discord サーバー「{ctx.get('guild_name', '?')}」(guild_id={ctx.get('guild_id', '?')}) の #{ctx.get('channel_name', '?')} (channel_id={ctx.get('channel_id', '?')})",
        "- 仲間うちの身内サーバー（ゲームと音楽）。結果はチャットで読まれる",
        "- 使える道具:",
        "  - web_search / web_fetch: Web の検索と、URL の本文の取得",
        "  - irina_api: このボット自身の API を GET で読む。主なもの: /player-state/{guild_id}（再生中・キュー）、/history/{guild_id}、/history-stats/{guild_id}?days=30、"
        "/games/{guild_id}/board?players=N（#ゲーム置き場のゲーム・人数・価格・セール・いま VC にいる人・プレイ中・最近遊ばれたゲーム・N 人向けの候補）、"
        "/reco/{guild_id}/feed?limit=30（いまのおすすめ曲）、/shared-tracks/{guild_id}（曲置き場）、/scene/{guild_id}/songs（界隈の新曲）、"
        "/search?query=…&filter=songs（YouTube Music 検索）、/openapi.json（全エンドポイント）",
        "  - discord_read: このサーバーの Discord を GET で読む（/guilds/{guild_id}/channels、/channels/{channel_id}/messages?limit=50 など。ほかのサーバーは読めない）",
        "  - read_code: このボット自身のソースコード（GitHub als141/discord-music-app の main）を読む",
        "- あなたは読むだけ。投稿・再生・設定の変更などの操作はしない（必要ならイリーナがやる）。その操作が要るなら、何をすればよいかを書く",
        "- 返し方: 結論を先に。必要なら箇条書き。数字・日付・値段・固有名詞は確かめたものだけを書き、推測ならそう書く。分からないことは分からないと書く。"
        "Web で調べたら、最後に「出典:」として URL を 1〜5 個",
    ]
    if depth == "quick":
        lines.append("- 急ぎの依頼。調べるのは最小限にして、チャットで読める長さ（800 文字以内が目安）でまとめる")
    else:
        lines.append("- じっくりの依頼。必要なだけ調べてよい。長い成果物（比較表・計画・文章・コード）が求められていればそれを作る")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 道具（クライアント側）
# ---------------------------------------------------------------------------

_CH_RE = re.compile(r"^/channels/(\d+)(/|$|\?)")
_GUILD_RE = re.compile(r"^/guilds/(\d+)(/|$|\?)")


def _discord_path_ok(path: str, ctx: Dict[str, Any]) -> bool:
    gid = str(ctx.get("guild_id") or "")
    allowed_channels: Set[str] = set(ctx.get("channel_ids") or [])
    m = _GUILD_RE.match(path)
    if m:
        return m.group(1) == gid
    m = _CH_RE.match(path)
    if m:
        return m.group(1) in allowed_channels
    return path.startswith("/users/@me")


async def _run_client_tool(name: str, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    actor = f"worker for {ctx.get('requester_name', '?')}({ctx.get('requester_id', '?')})"
    try:
        if name == "irina_api":
            return await irina_tools.http_request("irina", "GET", str(args.get("path", "")), args.get("query"), None,
                                                  actor=actor, guild_id=str(ctx.get("guild_id") or ""),
                                                  actor_id=str(ctx.get("requester_id") or ""))
        if name == "discord_read":
            path = re.sub(r"^/api/v\d+", "", str(args.get("path", "")).strip())
            if not _discord_path_ok(path, ctx):
                return {"error": "このサーバーの中（/guilds/{このサーバー}… か、このサーバーのチャンネル /channels/{id}…）だけ読める"}
            return await irina_tools.http_request("discord", "GET", path, args.get("query"), None, actor=actor)
        if name == "read_code":
            return await irina_code.run(
                str(args.get("action", "")), path=args.get("path"), pattern=args.get("pattern"),
                start_line=args.get("start_line"), end_line=args.get("end_line"), sha=args.get("sha"),
                limit=args.get("limit"), ignore_case=bool(args.get("ignore_case")),
            )
        return {"error": f"unknown tool {name}"}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def _dump(result: Dict[str, Any]) -> str:
    s = json.dumps(result, ensure_ascii=False)
    return s if len(s) <= TOOL_RESULT_CHARS else s[:TOOL_RESULT_CHARS] + f"…（{len(s) - TOOL_RESULT_CHARS} 文字省略）"


_PATH_PARAMS = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "先頭 / のパス"},
        "query": {"type": "object", "description": "クエリパラメータ（任意）", "additionalProperties": True},
    },
    "required": ["path"],
}
_READ_CODE_PARAMS = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["tree", "read", "grep", "log", "show"]},
        "path": {"type": "string"},
        "pattern": {"type": "string"},
        "start_line": {"type": "integer"},
        "end_line": {"type": "integer"},
        "sha": {"type": "string"},
        "limit": {"type": "integer"},
        "ignore_case": {"type": "boolean"},
    },
    "required": ["action"],
}
_TOOL_DOCS = {
    "irina_api": "このボット自身の API を GET で読む（再生状況・履歴・ゲーム置き場・おすすめ・曲置き場・検索など。一覧は /openapi.json）",
    "discord_read": "このサーバーの Discord REST API v10 を GET で読む（例: /guilds/{guild_id}/channels、/channels/{channel_id}/messages?limit=50）",
    "read_code": "このボット自身のソースコードを読む（tree / read / grep / log / show）",
}


def _claude_tools(depth: str) -> List[Dict[str, Any]]:
    n = 4 if depth == "quick" else 12
    return [
        {"type": "web_search_20260209", "name": "web_search", "max_uses": n,
         "user_location": {"type": "approximate", "country": "JP", "timezone": "Asia/Tokyo"}},
        {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": n},
        {"name": "irina_api", "description": _TOOL_DOCS["irina_api"], "input_schema": _PATH_PARAMS},
        {"name": "discord_read", "description": _TOOL_DOCS["discord_read"], "input_schema": _PATH_PARAMS},
        {"name": "read_code", "description": _TOOL_DOCS["read_code"], "input_schema": _READ_CODE_PARAMS},
    ]


def _gpt_tools() -> List[Dict[str, Any]]:
    tools: List[Dict[str, Any]] = [{"type": "web_search", "user_location": {"type": "approximate", "country": "JP", "timezone": "Asia/Tokyo"}}]
    for name, params in (("irina_api", _PATH_PARAMS), ("discord_read", _PATH_PARAMS), ("read_code", _READ_CODE_PARAMS)):
        tools.append({"type": "function", "name": name, "description": _TOOL_DOCS[name], "parameters": params, "strict": False})
    return tools


# ---------------------------------------------------------------------------
# Claude
# ---------------------------------------------------------------------------

_TOOLISH = {"server_tool_use", "web_search_tool_result", "web_fetch_tool_result", "code_execution_tool_result",
            "bash_code_execution_tool_result", "tool_use"}


def _pending_server_call(content) -> bool:
    """Web 検索の動的フィルタのコード実行が、途中で自前の道具を呼んで止まっているか（programmatic tool calling）。
    このときの返事は tool_result だけにする決まりで、文を足したり tool_choice を変えたりすると 400 になる（2026-11-13 に踏んだ）"""
    blocks = list(content or [])
    used = {getattr(b, "id", None) for b in blocks if getattr(b, "type", "") == "server_tool_use"}
    done = {getattr(b, "tool_use_id", None) for b in blocks if getattr(b, "type", "").endswith("_tool_result")}
    return bool(used - done)


def _claude_answer(content) -> str:
    """最後のツール系ブロックより後の text だけ（動的フィルタの途中の独り言を本文に混ぜない。2026-10-11 の教訓）"""
    blocks = list(content or [])
    last_tool = max((i for i, b in enumerate(blocks) if getattr(b, "type", "") in _TOOLISH), default=-1)
    texts = [b.text for b in blocks[last_tool + 1:] if getattr(b, "type", "") == "text"]
    if not texts:
        texts = [b.text for b in blocks if getattr(b, "type", "") == "text"]
    return "".join(texts).strip()


def _claude_sources(content) -> List[str]:
    urls: List[str] = []
    for b in content or []:
        for c in getattr(b, "citations", None) or []:
            u = getattr(c, "url", None)
            if u and u not in urls:
                urls.append(u)
    return urls[:8]


async def _run_claude(task: str, ctx: Dict[str, Any], depth: str) -> Dict[str, Any]:
    model = CLAUDE_QUICK_MODEL if depth == "quick" else CLAUDE_DEEP_MODEL
    effort = "medium" if depth == "quick" else "high"
    if not claude_ok():
        return {"ok": False, "brain": "claude", "error": "CLAUDE_API_KEY が無い"}
    if not llm_budget.agent_allowed("anthropic"):
        return {"ok": False, "brain": "claude", "error": "今月の Claude（裏方）の上限に達している"}
    client = _claude()
    messages: List[Dict[str, Any]] = [{"role": "user", "content": task}]
    system = _system(ctx, depth)
    tools = _claude_tools(depth)
    total = 0.0
    rounds = QUICK_ROUNDS if depth == "quick" else DEEP_ROUNDS
    max_usd = QUICK_MAX_USD if depth == "quick" else DEEP_MAX_USD
    response = None
    wrap_up = False
    for i in range(rounds + 1):
        last = wrap_up or i == rounds
        response = await client.beta.messages.create(
            model=model, max_tokens=16000, system=system, messages=messages, tools=tools,
            output_config={"effort": effort}, cache_control={"type": "ephemeral"},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            **({"tool_choice": {"type": "none"}} if last else {}),
        )
        total += llm_budget.cost(model, response.usage)
        if last:
            break
        if response.stop_reason == "refusal":
            llm_budget.log("anthropic", model, "irina_delegate", total)
            return {"ok": False, "brain": "claude", "model": model, "refused": True, "cost_usd": round(total, 4),
                    "error": "Claude がこの依頼を断った（内容のせい）。イリーナ自身で答えるか、言い方を変えて"}
        if response.stop_reason == "pause_turn":
            messages.append({"role": "assistant", "content": response.content})
            continue
        calls = [b for b in response.content if getattr(b, "type", "") == "tool_use"]
        if response.stop_reason != "tool_use" or not calls:
            break
        messages.append({"role": "assistant", "content": response.content})
        results = await asyncio.gather(*[_run_client_tool(b.name, dict(b.input or {}), ctx) for b in calls])
        # コード実行が途中なら、締めは次の往復に回す（結果だけ返して、サーバー側のコードを最後まで走らせる）
        wrap_up = total >= max_usd and not _pending_server_call(response.content)
        messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": b.id, "content": _dump(r), **({"is_error": True} if "error" in r else {})}
            for b, r in zip(calls, results)
        ] + ([{"type": "text", "text": WRAP_UP}] if wrap_up else [])})
        if wrap_up:
            print(f"[worker] claude {depth} が ${total:.3f} に達したので締めさせる")
    llm_budget.log("anthropic", model, "irina_delegate", total)
    answer = _claude_answer(response.content if response else [])
    return {"ok": bool(answer), "brain": "claude", "model": getattr(response, "model", model), "answer": answer,
            "sources": _claude_sources(response.content if response else []), "cost_usd": round(total, 4),
            **({} if answer else {"error": "結果が空だった"})}


# ---------------------------------------------------------------------------
# OpenAI（Responses API）
# ---------------------------------------------------------------------------

def _gpt_sources(response) -> List[str]:
    urls: List[str] = []
    for item in getattr(response, "output", None) or []:
        for part in getattr(item, "content", None) or []:
            for a in getattr(part, "annotations", None) or []:
                u = getattr(a, "url", None)
                if u and u not in urls:
                    urls.append(re.sub(r"[?&]utm_source=openai$", "", u))
    return urls[:8]


async def _run_gpt(task: str, ctx: Dict[str, Any], depth: str) -> Dict[str, Any]:
    model = GPT_QUICK_MODEL if depth == "quick" else GPT_DEEP_MODEL
    effort = "low" if depth == "quick" else "high"
    if not gpt_ok():
        return {"ok": False, "brain": "gpt", "error": "OPENAI_API_KEY が無い"}
    if not llm_budget.agent_allowed("openai"):
        return {"ok": False, "brain": "gpt", "error": "今月の OpenAI（裏方）の上限に達している"}
    client = _gpt()
    total = 0.0
    rounds = QUICK_ROUNDS if depth == "quick" else DEEP_ROUNDS
    max_usd = QUICK_MAX_USD if depth == "quick" else DEEP_MAX_USD
    response = None
    next_input: Any = task
    prev_id: Optional[str] = None
    wrap_up = False
    for i in range(rounds + 1):
        last = wrap_up or i == rounds
        response = await client.responses.create(
            model=model, instructions=_system(ctx, depth), input=next_input, previous_response_id=prev_id,
            tools=_gpt_tools(), reasoning={"effort": effort}, safety_identifier=f"discord:{ctx.get('requester_id', '')}",
            **({"tool_choice": "none"} if last else {}),
        )
        searches = sum(1 for o in response.output if getattr(o, "type", "") == "web_search_call")
        total += llm_budget.openai_cost(model, response.usage, searches)
        calls = [o for o in response.output if getattr(o, "type", "") == "function_call"]
        if last or not calls:
            break
        results = await asyncio.gather(*[_run_client_tool(c.name, json.loads(c.arguments or "{}"), ctx) for c in calls])
        prev_id = response.id
        wrap_up = total >= max_usd
        next_input = [{"type": "function_call_output", "call_id": c.call_id, "output": _dump(r)} for c, r in zip(calls, results)]
        if wrap_up:
            next_input.append({"role": "user", "content": WRAP_UP})
            print(f"[worker] gpt {depth} が ${total:.3f} に達したので締めさせる")
    llm_budget.log("openai", model, "irina_delegate", total)
    answer = (getattr(response, "output_text", "") or "").strip() if response else ""
    answer = re.sub(r"\?utm_source=openai\)", ")", answer)
    return {"ok": bool(answer), "brain": "gpt", "model": model, "answer": answer, "sources": _gpt_sources(response),
            "cost_usd": round(total, 4), **({} if answer else {"error": "結果が空だった"})}


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def pick_brain(brain: str, depth: str) -> str:
    brain = (brain or "auto").strip().lower()
    if brain not in ("claude", "gpt", "both"):
        brain = "gpt" if depth == "quick" else "claude"
    if brain == "gpt" and not gpt_ok():
        brain = "claude"
    if brain == "claude" and not claude_ok():
        brain = "gpt"
    return brain


async def _one(brain: str, task: str, ctx: Dict[str, Any], depth: str) -> Dict[str, Any]:
    started = time.monotonic()
    timeout = QUICK_TIMEOUT_SEC if depth == "quick" else DEEP_TIMEOUT_SEC
    try:
        runner = _run_claude if brain == "claude" else _run_gpt
        res = await asyncio.wait_for(runner(task, ctx, depth), timeout=timeout)
    except asyncio.TimeoutError:
        res = {"ok": False, "brain": brain, "error": f"{timeout} 秒で終わらなかった"}
    except Exception as e:
        res = {"ok": False, "brain": brain, "error": f"{type(e).__name__}: {str(e)[:300]}"}
    res["seconds"] = round(time.monotonic() - started, 1)
    return res


async def run(task: str, ctx: Dict[str, Any], *, brain: str = "auto", depth: str = "quick") -> Dict[str, Any]:
    """依頼を裏方に渡す。brain=both なら両方を並列に。戻り値は {"ok", "results": [...], "cost_usd"}"""
    depth = "deep" if depth == "deep" else "quick"
    brain = pick_brain(brain, depth)
    brains = ["claude", "gpt"] if brain == "both" else [brain]
    results = await asyncio.gather(*[_one(b, task, ctx, depth) for b in brains])
    cost = round(sum(float(r.get("cost_usd") or 0) for r in results), 4)
    for r in results:
        print(f"[worker] {r.get('brain')} {r.get('model', '')} {depth} {r.get('seconds')}s ${float(r.get('cost_usd') or 0):.4f}"
              f" {'ok' if r.get('ok') else ('refused' if r.get('refused') else 'error: ' + str(r.get('error'))[:80])}"
              f" (for {ctx.get('requester_name', '?')})")
    return {"ok": any(r.get("ok") for r in results), "depth": depth, "results": list(results), "cost_usd": cost}
