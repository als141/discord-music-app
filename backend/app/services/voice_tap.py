"""通話の声を、話す人ごとに分けて別のプログラムへ渡す（HOUSE STAFF の声づくり。同意した人だけ残すのは受け手の仕事）。

discord.py は声を受け取らないので、すでにある通話の接続に耳だけ足す。音楽の送信には触らない。
有効にするには IRINA_TAP=127.0.0.1:8093 と IRINA_TAP_GUILDS（カンマ区切り）。無ければ何もしない。
渡す形（UDP、1 個 = 声 20ms）: b"HS1" + 話した人の ID(8) + VC の ID(8) + Opus
"""

import logging
import os
import socket
import struct

import discord
import nacl.secret

try:
    import davey
except ImportError:  # 無い環境では暗号化つきの通話を受け取れないだけ
    davey = None

logger = logging.getLogger(__name__)
_SILENCE = b"\xf8\xff\xfe"
MARK = "録音中"
stats = {"in": 0, "out": 0, "unknown": 0, "bad": 0}


class Tap:
    def __init__(self, vc, state, send):
        self.vc, self.state, self.send, self.who, self.warned = vc, state, send, {}, 0
        self.key, self.box = None, None
        state.hook = self.on_ws
        state.add_socket_listener(self.on_packet)

    async def on_ws(self, _ws, msg):
        """だれがどの番号（SSRC）で話すか。5 = 話し始め、13 = 退出"""
        data = msg.get("d") or {}
        if msg.get("op") == 5 and data.get("user_id"):
            self.who[int(data["ssrc"])] = int(data["user_id"])
        elif msg.get("op") == 13 and data.get("user_id"):
            self.who = {k: v for k, v in self.who.items() if v != int(data["user_id"])}

    def on_packet(self, data: bytes):
        """受信のスレッドで呼ばれる。ここで何が起きても通話と音楽は止めない"""
        try:
            self._packet(data)
        except Exception as e:  # noqa: BLE001
            stats["bad"] += 1
            self.warned += 1
            if self.warned in (1, 50, 1000):
                logger.warning("[tap] 受け取れない %s 回目: %s: %s", self.warned, type(e).__name__, str(e)[:120])

    def _packet(self, data: bytes):
        if len(data) < 32 or data[0] >> 6 != 2 or data[1] & 0x7F != 120:  # RTP の声だけ
            return
        stats["in"] += 1
        user = self.who.get(struct.unpack_from(">I", data, 8)[0])
        if user is None:
            stats["unknown"] += 1
            return
        head = 12 + (data[0] & 15) * 4
        ext = struct.unpack_from(">H", data, head + 2)[0] * 4 if data[0] & 16 else 0
        if data[0] & 16:
            head += 4
        key = bytes(self.state.secret_key)
        if key != self.key:
            self.key, self.box = key, nacl.secret.Aead(key)
        opus = self.box.decrypt(data[head:-4], data[:head], data[-4:] + b"\0" * 20)
        if data[0] & 32:
            opus = opus[: -opus[-1]]
        opus = opus[ext:]
        if opus == _SILENCE or not opus:
            return
        if self.state.dave_protocol_version and self.state.dave_session is not None:
            opus = self.state.dave_session.decrypt(user, davey.MediaType.audio, opus)
        if opus and opus != _SILENCE:
            stats["out"] += 1
            self.send(b"HS1" + struct.pack(">QQ", user, getattr(self.vc.channel, "id", 0)) + bytes(opus))


def guilds():
    """声を渡すサーバー（設定が無ければ空）"""
    if not os.getenv("IRINA_TAP"):
        return set()
    return {int(g) for g in os.getenv("IRINA_TAP_GUILDS", "").split(",") if g.strip().isdigit()}


def install():
    """これ以後の通話の接続すべてに耳を足す（設定が無ければ何もしない）"""
    target = os.getenv("IRINA_TAP", "")
    targets = guilds()
    if not target or not targets or getattr(discord.VoiceClient, "_irina_tap", False):
        return
    host, port = target.rsplit(":", 1)
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    out.setblocking(False)
    addr = (host, int(port))

    def send(packet: bytes):
        try:
            out.sendto(packet, addr)
        except OSError:
            pass  # 受け手が居ない・混んでいるときは捨てる

    original = discord.VoiceClient.create_connection_state

    def create(self):
        state = original(self)
        try:
            if self.guild.id in targets:
                self._tap = Tap(self, state, send)
                logger.info("[tap] 声の受け取りを始める guild=%s", self.guild.id)
        except Exception as e:  # noqa: BLE001
            logger.warning("[tap] 始められない: %s", e)
        return state

    discord.VoiceClient.create_connection_state = create
    discord.VoiceClient._irina_tap = True


def mark(guild, channel=None):
    """VC の表示に足す「録音中」。声を渡している VC に人がいるときだけ"""
    vc = getattr(guild, "voice_client", None)
    ch = getattr(vc, "channel", None)
    if getattr(vc, "_tap", None) is None or ch is None or (channel is not None and channel.id != ch.id):
        return None
    return MARK if any(not m.bot for m in getattr(ch, "members", [])) else None
