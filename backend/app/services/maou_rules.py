"""「魔王の宝物庫」のルール（Discord に依存しない）。

- 6 回。毎回 3〜5 枚の扉に宝が置かれ、全員が同時に扉を 1 つ選ぶ。同じ扉の人とは山分け
- 魔王はどれか 1 枚に来る（宝が多い扉ほど来やすい）。そこにいた人は宝を取れず、袋の中身を落とす（LOSS の割合）
- 落とした宝は、次の回のどこかの扉に足される
- 「隠す」を選ぶと何も取らないかわりに、袋の中身を金庫へ。金庫の宝は落とさない
- 各自に「この扉は安全」という手紙が本人にだけ届く。ただし毎回 1〜2 通は偽物で、魔王のいる扉が書いてある。
  偽物の数は全員が知っているが、自分の手紙が偽物かは分からない（見せ合うと分かることがある。嘘もつける）
- 最後の回は宝が 2 倍。袋 + 金庫が多い人の勝ち
"""
import math
import random
from dataclasses import dataclass, field
from typing import Dict, List, Optional

ROUNDS = 6
STASH = -1
MAX_PLAYERS = 8
MIN_PLAYERS = 3
LOSS = 1.0
_BASE = {3: [10, 18, 30], 4: [8, 14, 22, 36], 5: [8, 13, 19, 27, 42]}


@dataclass
class Player:
    id: str
    name: str
    cpu: bool = False
    bag: int = 0
    safe: int = 0
    hint: int = 0
    choice: Optional[int] = None

    @property
    def total(self) -> int:
        return self.bag + self.safe


@dataclass
class Outcome:
    demon: int
    delta: Dict[str, int] = field(default_factory=dict)     # 取った宝（捕まったらマイナス）
    stashed: Dict[str, int] = field(default_factory=dict)
    caught: List[str] = field(default_factory=list)
    choices: Dict[str, Optional[int]] = field(default_factory=dict)


class Game:
    def __init__(self, players: List[Player], rng: Optional[random.Random] = None):
        self.players = players
        self.rng = rng or random.Random()
        self.doors = 3 if len(players) <= 3 else 4 if len(players) <= 6 else 5
        self.fakes = 1 if len(players) <= 5 else 2
        self.round = 0
        self.values: List[int] = []
        self.demon = 0
        self.dropped = 0        # 前の回に落ちた宝（この回の扉に足す）
        self.bonus_door: Optional[int] = None

    @property
    def last(self) -> bool:
        return self.round >= ROUNDS

    def deal(self) -> None:
        """次の回を配る"""
        self.round += 1
        r = self.rng
        grow = (1 + 0.2 * (self.round - 1)) * (2 if self.last else 1)
        self.values = [max(3, round(v * grow * r.uniform(0.85, 1.15))) for v in _BASE[self.doors]]
        r.shuffle(self.values)
        self.bonus_door = None
        if self.dropped:
            self.bonus_door = r.randrange(self.doors)
            self.values[self.bonus_door] += self.dropped
            self.dropped = 0
        self.demon = r.choices(range(self.doors), weights=self.values)[0]
        safe = [d for d in range(self.doors) if d != self.demon]
        # 手紙は 1 通ずつ独立に引く。同じ扉が偽物の数より多く挙がれば、そこは必ず安全
        fake = set(r.sample(range(len(self.players)), self.fakes))
        for i, p in enumerate(self.players):
            p.hint, p.choice = (self.demon if i in fake else r.choice(safe)), None

    def cpu_choose(self) -> None:
        for p in self.players:
            if p.cpu and p.choice is None:
                p.choice = cpu_pick(self, p)

    def resolve(self) -> Outcome:
        out = Outcome(demon=self.demon, choices={p.id: p.choice for p in self.players})
        for d in range(self.doors):
            here = [p for p in self.players if p.choice == d]
            if not here:
                continue
            if d == self.demon:
                for p in here:
                    lost = math.ceil(p.bag * LOSS)
                    p.bag -= lost
                    self.dropped += lost
                    out.delta[p.id] = -lost
                    out.caught.append(p.id)
            else:
                for p in here:
                    got = self.values[d] // len(here)
                    p.bag += got
                    out.delta[p.id] = got
        for p in self.players:
            if p.choice == STASH:
                out.stashed[p.id] = p.bag
                p.safe += p.bag
                p.bag = 0
        return out

    def ranking(self) -> List[Player]:
        return sorted(self.players, key=lambda p: -p.total)


def demon_odds(g: Game, letters: List[int]) -> List[float]:
    """見えている手紙から、魔王が各扉にいる確率（宝の多さ × 手紙の並びの起こりやすさ）"""
    n, k, m, doors = len(g.players), g.fakes, len(letters), g.doors
    w = []
    for d, v in enumerate(g.values):
        x = letters.count(d)            # d が魔王なら、d と書いた手紙は全部偽物
        if x > k or m - x > n - k:
            w.append(0.0)
            continue
        ways = math.comb(n - m, k - x) / math.comb(n, k) if k - x <= n - m else 0
        w.append(v * ways * (1 / (doors - 1)) ** (m - x))
    t = sum(w) or 1
    return [x / t for x in w]


def cpu_pick(g: Game, p: Player, heat: float = 0.3, letters: Optional[List[int]] = None) -> int:
    """自分の手紙だけで選ぶ。宝・山分け・捕まる確率を見て、少し気まぐれ"""
    odds = demon_odds(g, letters or [p.hint])
    crowd = max(1.0, len(g.players) / g.doors)
    ev = [(1 - o) * v / crowd - o * p.bag * LOSS for o, v in zip(odds, g.values)]
    opts = list(range(g.doors))
    if p.bag > 0 and not g.last:
        left = ROUNDS - g.round         # 隠す = 今回は取らないかわりに、この先の捕まる心配を消す
        opts.append(STASH)
        ev.append(p.bag * LOSS * (1 - 0.8 ** left))
    top = max(max(ev), 1)
    return g.rng.choices(opts, weights=[math.exp(max(-3, e / top) / heat) for e in ev])[0]
