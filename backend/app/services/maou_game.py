"""「魔王の宝物庫」（/宝物庫）の Discord 側。ルールは maou_rules.py。

- 公開のメッセージ 1 通を編集して進める。手紙と扉のボタンは本人にだけ見えるパネル（ephemeral）に出し、
  次の回からは同じパネルを書き換える（パネルを押すたびに新しい interaction になるので 15 分の期限は切れない）
- 途中の状態はメモリだけ。再起動したらそのゲームは終わり
- コマンドを打たれたときだけ投稿する。出すサーバーは IRINA_MAOU_GUILD_IDS（既定はテストサーバーだけ）
"""
import asyncio
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Dict, Optional

import discord
from discord import app_commands

from .. import db
from . import maou_rules as rules

GUILDS = [int(x) for x in (os.getenv("IRINA_MAOU_GUILD_IDS") or "1080511818658762752").split(",") if x.strip()]
ROUND_SEC = 60
RESULT_SEC = 12
LOBBY_SEC = 600
FILL_TO = 4                 # 人が足りないぶんは CPU で埋める
NUM = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]
CPU_NAMES = ["スライム", "ゴブリン", "ミミック"]
ROSE, DARK, GOLD = 0xE0245E, 0x4C1D95, 0xD97706
NO_PING = discord.AllowedMentions.none()
_games: Dict[str, "Session"] = {}

HOWTO = (
    "扉を1つ選んで宝を取る。全6回で、いちばん多く持ち帰った人の勝ち\n"
    "・同じ扉を選んだ人とは**山分け**\n"
    "・**魔王**がいる扉を選ぶと、宝は取れず**袋の中身を全部落とす**（宝が多い扉ほど来やすい）\n"
    "・**隠す**を選ぶと、その回は取れないかわりに袋の中身が**金庫**へ。金庫は落とさない\n"
    "・毎回「この扉は安全」という手紙が自分にだけ届く。でも**偽物が混ざっていて**、偽物には魔王の扉が書いてある\n"
    "・手紙の中身は、話してもいいし、嘘をついてもいい"
)


def init() -> None:
    with db._connect() as c:
        c.execute("CREATE TABLE IF NOT EXISTS maou_games (id INTEGER PRIMARY KEY, guild_id TEXT, humans INTEGER, "
                  "finished INTEGER, played_at TEXT)")


def _record(guild_id: str, humans: int, finished: bool) -> None:
    with db._connect() as c:
        c.execute("INSERT INTO maou_games (guild_id, humans, finished, played_at) VALUES (?,?,?,?)",
                  (guild_id, humans, int(finished), datetime.now(timezone.utc).isoformat()))


class MaouButton(discord.ui.DynamicItem[discord.ui.Button],
                 template=r"maou:(?P<gid>[0-9a-f]{8}):(?P<act>join|start|letter|again|pick)(?::(?P<r>\d+):(?P<d>-?\d))?"):
    def __init__(self, gid: str, act: str, rnd: int = 0, door: int = 0, label: str = "…",
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary, emoji: Optional[str] = None):
        cid = f"maou:{gid}:{act}" + (f":{rnd}:{door}" if act == "pick" else "")
        super().__init__(discord.ui.Button(label=label[:80], style=style, custom_id=cid, emoji=emoji))
        self.gid, self.act, self.rnd, self.door = gid, act, rnd, door

    @classmethod
    async def from_custom_id(cls, interaction, item, match):  # type: ignore[override]
        return cls(match["gid"], match["act"], int(match["r"] or 0), int(match["d"] or 0), item.label or "…")

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        s = _games.get(self.gid)
        if not s:
            await interaction.response.send_message("このゲームはもう終わっています。`/宝物庫` で新しく始められます", ephemeral=True)
            return
        await s.press(interaction, self.act, self.rnd, self.door)


class Session:
    def __init__(self, guild_id: str, channel_id: int):
        self.id = uuid.uuid4().hex[:8]
        self.guild_id, self.channel_id = guild_id, channel_id
        self.humans: Dict[str, str] = {}
        self.phase = "lobby"            # lobby / pick / result / over
        self.msg: Optional[discord.Message] = None
        self.game: Optional[rules.Game] = None
        self.panels: Dict[str, discord.Interaction] = {}
        self.all_in = asyncio.Event()
        self.deadline = 0.0
        self.task: Optional[asyncio.Task] = None
        self._dirty: Optional[asyncio.Task] = None

    # ---- 見た目

    def _btn(self, *a, **k) -> MaouButton:
        return MaouButton(self.id, *a, **k)

    def _board(self) -> str:
        rows = []
        for i, p in enumerate(self.game.ranking(), 1):
            rows.append(f"{i}. {p.name}　**{p.total}**（袋 {p.bag} ・ 金庫 {p.safe}）")
        return "\n".join(rows)

    def lobby_view(self):
        e = discord.Embed(title="魔王の宝物庫", description=HOWTO, color=DARK)
        e.add_field(name=f"参加 {len(self.humans)}人", value="、".join(self.humans.values()) or "まだいません", inline=False)
        e.set_footer(text=f"1〜{rules.MAX_PLAYERS}人 ・ 約5分 ・ {FILL_TO}人に足りないぶんはCPUが入ります")
        v = discord.ui.View(timeout=None)
        v.add_item(self._btn("join", label="参加する", style=discord.ButtonStyle.primary))
        v.add_item(self._btn("start", label="はじめる", style=discord.ButtonStyle.success))
        return e, v

    def round_view(self):
        g = self.game
        title = f"{g.round} / {rules.ROUNDS} 回目" + ("　最後は宝が2倍" if g.last else "")
        doors = "\n".join(f"{NUM[d]}　**{v}**" + ("　← 落とした宝が入っている" if d == g.bonus_door else "")
                          for d, v in enumerate(g.values))
        e = discord.Embed(title=title, description=doors, color=DARK)
        chosen = sum(1 for p in g.players if not p.cpu and p.choice is not None)
        e.add_field(name=f"手紙 {len(g.players)}通のうち {g.fakes}通が偽物",
                    value=f"選んだ人 {chosen}/{len(self.humans)} ・ 締め切り <t:{int(self.deadline)}:R>", inline=False)
        e.add_field(name="いまの順位", value=self._board(), inline=False)
        v = discord.ui.View(timeout=None)
        v.add_item(self._btn("letter", label="手紙を見て選ぶ", style=discord.ButtonStyle.primary, emoji="✉️"))
        return e, v

    def result_view(self, out: rules.Outcome):
        g = self.game
        lines = []
        for d, v in enumerate(g.values):
            who = [p for p in g.players if out.choices[p.id] == d]
            if d == out.demon:
                txt = "、".join(f"{p.name}（{out.delta[p.id] or '±0'}）" for p in who) or "だれもいない"
                lines.append(f"{NUM[d]}　👿 **魔王**　{txt}")
            else:
                txt = "、".join(f"{p.name}（+{out.delta[p.id]}）" for p in who) or "だれも来なかった"
                lines.append(f"{NUM[d]}　{v}　{txt}")
        hid = [f"{p.name}（{out.stashed[p.id]}）" for p in g.players if p.id in out.stashed]
        if hid:
            lines.append("🔒　隠した　" + "、".join(hid))
        idle = [p.name for p in g.players if out.choices[p.id] is None]
        if idle:
            lines.append("💤　時間切れ　" + "、".join(idle))
        e = discord.Embed(title=f"{g.round} 回目の結果", description="\n".join(lines), color=ROSE if out.caught else GOLD)
        e.add_field(name="届いていた手紙", value="\n".join(
            f"{p.name}　{NUM[p.hint]}" + ("　**偽物**" if p.hint == g.demon else "") for p in g.players), inline=False)
        e.add_field(name="いまの順位", value=self._board(), inline=False)
        if g.dropped and not g.last:
            e.set_footer(text=f"落とした宝 {g.dropped} は、次の回のどこかの扉に入ります")
        return e, discord.ui.View(timeout=None)

    def final_view(self, last: discord.Embed):
        rank = self.game.ranking()
        win = [p.name for p in rank if p.total == rank[0].total]
        e = discord.Embed(title=f"🏆 {'、'.join(win)} の勝ち（{rank[0].total}）", description=self._board(), color=GOLD)
        e.add_field(name="最後の回", value=(last.description or "")[:1024], inline=False)
        v = discord.ui.View(timeout=None)
        v.add_item(self._btn("again", label="もう一回", style=discord.ButtonStyle.primary))
        return e, v

    def panel(self, p: rules.Player):
        g = self.game
        txt = f"**{g.round} 回目**　手紙「{NUM[p.hint]} は安全」\n袋 {p.bag} ・ 金庫 {p.safe}"
        if p.choice is not None:
            txt += f"\n→ **{'隠す' if p.choice == rules.STASH else NUM[p.choice]}** を選択中（締め切りまで変えられます）"
        v = discord.ui.View(timeout=None)
        for d, val in enumerate(g.values):
            on = p.choice == d
            v.add_item(self._btn("pick", g.round, d, label=str(val), emoji=NUM[d],
                                 style=discord.ButtonStyle.success if on else discord.ButtonStyle.secondary))
        v.add_item(self._btn("pick", g.round, rules.STASH, label=f"隠す（袋 {p.bag}）", emoji="🔒",
                             style=discord.ButtonStyle.success if p.choice == rules.STASH else discord.ButtonStyle.secondary))
        return txt, v

    # ---- 操作

    def _player(self, uid: str) -> Optional[rules.Player]:
        return next((p for p in self.game.players if p.id == uid), None) if self.game else None

    async def press(self, it: discord.Interaction, act: str, rnd: int, door: int) -> None:
        uid = str(it.user.id)

        async def tell(text: str) -> None:
            await it.response.send_message(text, ephemeral=True)

        if act == "join":
            if self.phase != "lobby":
                return await tell("もう始まっています")
            if uid not in self.humans and len(self.humans) >= rules.MAX_PLAYERS:
                return await tell("満員です")
            self.humans[uid] = discord.utils.escape_markdown(it.user.display_name)[:24]
            e, v = self.lobby_view()
            await it.response.edit_message(embed=e, view=v)
        elif act == "start":
            if self.phase != "lobby":
                return await tell("もう始まっています")
            if uid not in self.humans:
                return await tell("先に「参加する」を押してください")
            self.begin()
            await it.response.defer()
        elif act == "again":
            if self.phase != "over":
                return await tell("まだ途中です")
            if _active_in(self.channel_id):
                return await tell("このチャンネルではもう次のゲームが始まっています")
            _games.pop(self.id, None)
            await open_lobby(it)
        elif act == "letter":
            p = self._player(uid)
            if p is None:
                return await tell("このゲームには参加していません。次の回から遊べます")
            if self.phase != "pick":
                return await tell("次の回が始まるまで少し待ってください")
            txt, v = self.panel(p)
            await it.response.send_message(txt, view=v, ephemeral=True)
            self.panels[uid] = it
        elif act == "pick":
            p = self._player(uid)
            if p is None:
                return await tell("このゲームには参加していません")
            if self.phase != "pick" or rnd != self.game.round or not -1 <= door < self.game.doors:
                return await tell("この回はもう締め切りました")
            first = p.choice is None
            p.choice = door
            txt, v = self.panel(p)
            await it.response.edit_message(content=txt, view=v)
            self.panels[uid] = it
            # パネルの編集が済んでから締め切る（「締め切りました」と順番が逆にならないように）
            if self.phase != "pick" or rnd != self.game.round:
                return
            if all(q.choice is not None for q in self.game.players if not q.cpu):
                self.all_in.set()
            elif first:
                self._refresh()

    def begin(self) -> None:
        self.phase = "starting"
        ps = [rules.Player(u, n) for u, n in self.humans.items()]
        for name in CPU_NAMES[:max(0, FILL_TO - len(ps))]:
            ps.append(rules.Player(f"cpu:{name}", f"{name}(CPU)", cpu=True))
        self.game = rules.Game(ps)
        self.task = asyncio.create_task(self.run())

    def _refresh(self) -> None:
        """「選んだ人 n/m」の書き換えは 2 秒に 1 回まで"""
        if self._dirty and not self._dirty.done():
            return
        rnd = self.game.round

        async def later() -> None:
            await asyncio.sleep(2)
            if self.phase == "pick" and self.game.round == rnd and not self.all_in.is_set():
                await self._show(*self.round_view())

        self._dirty = asyncio.create_task(later())

    async def _show(self, embed: discord.Embed, view: discord.ui.View) -> None:
        try:
            await self.msg.edit(embed=embed, view=view, allowed_mentions=NO_PING)
        except discord.NotFound:
            raise
        except discord.HTTPException as e:
            print(f"[maou] edit failed: {e}")

    async def _update_panels(self, closed: bool) -> None:
        """本人にだけ見えるパネルを、次の回（または締め切り）の中身に書き換える"""
        async def one(uid: str, it: discord.Interaction) -> None:
            p = self._player(uid)
            try:
                if closed:
                    got = "選ばなかった" if p.choice is None else "隠す" if p.choice == rules.STASH else NUM[p.choice]
                    await it.edit_original_response(content=f"**{self.game.round} 回目**　{got}　締め切りました", view=None)
                else:
                    txt, v = self.panel(p)
                    await it.edit_original_response(content=txt, view=v)
            except discord.HTTPException:
                self.panels.pop(uid, None)      # 閉じられた・期限切れ。公開側のボタンから開き直せる

        await asyncio.gather(*(one(u, i) for u, i in list(self.panels.items())))

    async def run(self) -> None:
        g, finished, idle = self.game, False, 0
        try:
            while g.round < rules.ROUNDS:
                g.deal()
                self.all_in.clear()
                self.deadline = time.time() + ROUND_SEC
                self.phase = "pick"
                await self._show(*self.round_view())
                await self._update_panels(False)
                try:
                    await asyncio.wait_for(self.all_in.wait(), max(1, self.deadline - time.time()))
                except asyncio.TimeoutError:
                    pass
                self.phase = "result"           # ここから先の選択は受け付けない（resolve は 1 回だけ）
                idle = idle + 1 if all(p.choice is None for p in g.players if not p.cpu) else 0
                g.cpu_choose()
                out = g.resolve()
                e, v = self.result_view(out)
                await asyncio.gather(self._update_panels(True), self._show(e, v))
                if idle >= 2:
                    await self._show(discord.Embed(title="魔王の宝物庫", description="だれも選ばなかったので終わりました", color=DARK),
                                     discord.ui.View(timeout=None))
                    return
                await asyncio.sleep(RESULT_SEC)
            self.phase, finished = "over", True
            await self._show(*self.final_view(e))
        except discord.NotFound:
            print("[maou] message deleted; game ended")
        except Exception as ex:
            print(f"[maou] game failed: {type(ex).__name__}: {ex}")
            try:
                await self._show(discord.Embed(title="魔王の宝物庫", description="エラーで止まりました。`/宝物庫` でやり直せます", color=DARK),
                                 discord.ui.View(timeout=None))
            except discord.HTTPException:
                pass
        finally:
            await asyncio.to_thread(_record, self.guild_id, len(self.humans), finished)
            if not finished:
                self.phase = "over"
                _games.pop(self.id, None)

    async def expire_lobby(self) -> None:
        await asyncio.sleep(LOBBY_SEC)
        if self.phase == "lobby":
            self.phase = "over"
            _games.pop(self.id, None)
            try:
                await self._show(discord.Embed(title="魔王の宝物庫", description="始まらなかったので閉じました", color=DARK),
                                 discord.ui.View(timeout=None))
            except discord.HTTPException:
                pass


def _active_in(channel_id: int) -> bool:
    return any(s.channel_id == channel_id and s.phase != "over" for s in _games.values())


async def open_lobby(it: discord.Interaction) -> None:
    if _active_in(it.channel_id):
        await it.response.send_message("このチャンネルではもう始まっています", ephemeral=True)
        return
    for k in [k for k, s in _games.items() if s.channel_id == it.channel_id]:
        _games.pop(k)
    s = Session(str(it.guild_id), it.channel_id)
    s.humans[str(it.user.id)] = discord.utils.escape_markdown(it.user.display_name)[:24]
    _games[s.id] = s
    e, v = s.lobby_view()
    try:
        await it.response.send_message(embed=e, view=v, allowed_mentions=NO_PING)
        om = await it.original_response()
        # interaction の応答は 15 分で編集できなくなるので、bot の権限で編集できる形にする
        s.msg = it.channel.get_partial_message(om.id)
    except Exception:
        _games.pop(s.id, None)
        raise
    s._expiry = asyncio.create_task(s.expire_lobby())


def register(tree: app_commands.CommandTree, client: discord.Client) -> None:
    client.add_dynamic_items(MaouButton)

    @tree.command(name="宝物庫", description="魔王の宝物庫: 手紙と嘘で宝を奪い合うゲーム（1〜8人・約5分）",
                  guilds=[discord.Object(id=g) for g in GUILDS])
    async def _maou(interaction: discord.Interaction):
        await open_lobby(interaction)
