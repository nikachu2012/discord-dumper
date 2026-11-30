"""Discord Gateway (WebSocket) の最小クライアント。標準ライブラリだけで動く。

接続の流れは discordx (src-tauri/src/gateway.rs) と同じ:
Hello → Identify / Resume → Heartbeat。Heartbeat ACK が返らないゾンビ接続を検出して Resume し、
Reconnect (op 7) / Invalid Session (op 9) / Close code に応じて再接続する。
送受信は 1 本のスレッドで行う (TLS ソケットを複数スレッドから触らない)。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import random
import socket
import ssl
import struct
import threading
import time
import zlib
from typing import Any, Callable
from urllib.parse import urlparse

DEFAULT_URL = "wss://gateway.discord.gg"
API_VERSION = 9
ZLIB_SUFFIX = b"\x00\x00\xff\xff"

OP_DISPATCH = 0
OP_HEARTBEAT = 1
OP_IDENTIFY = 2
OP_RESUME = 6
OP_RECONNECT = 7
OP_INVALID_SESSION = 9
OP_HELLO = 10
OP_HEARTBEAT_ACK = 11

# https://discord.com/developers/docs/events/gateway#gateway-intents
GUILDS = 1 << 0
GUILD_MESSAGES = 1 << 9
GUILD_MESSAGE_REACTIONS = 1 << 10
DIRECT_MESSAGES = 1 << 12
DIRECT_MESSAGE_REACTIONS = 1 << 13
MESSAGE_CONTENT = 1 << 15
INTENTS = (GUILDS | GUILD_MESSAGES | GUILD_MESSAGE_REACTIONS
           | DIRECT_MESSAGES | DIRECT_MESSAGE_REACTIONS | MESSAGE_CONTENT)

# 再接続しても直らない Close code
FATAL_CLOSE = {
    4004: "認証に失敗しました。トークンを確認してください",
    4010: "無効なシャード指定です",
    4011: "シャーディングが必要です",
    4012: "無効な API バージョンです",
    4013: "無効なインテントです",
    4014: "特権インテント (MESSAGE CONTENT) が許可されていません。Bot の設定で有効にしてください",
}


class GatewayError(Exception):
    """再接続しても直らないエラー (トークン不正・インテント未許可など)。"""


# ------------------------------------------------------------------ WebSocket

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WebSocketClosed(ConnectionError):
    def __init__(self, code: int, reason: str = ""):
        self.code = code
        self.reason = reason
        super().__init__(f"切断されました (close {code}{': ' + reason if reason else ''})")


def _xor(data: bytes, mask: bytes) -> bytes:
    n = len(data)
    if not n:
        return b""
    m = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "little") ^ int.from_bytes(m, "little")).to_bytes(n, "little")


class WebSocket:
    """RFC 6455 のクライアント側。送受信は同じスレッドから行う前提。"""

    def __init__(self, url: str, headers: dict[str, str] | None = None, timeout: float = 30):
        u = urlparse(url)
        if u.scheme not in ("ws", "wss"):
            raise ValueError(f"WebSocket の URL ではありません: {url}")
        host = u.hostname or ""
        port = u.port or (443 if u.scheme == "wss" else 80)
        sock: socket.socket = socket.create_connection((host, port), timeout=timeout)
        try:
            if u.scheme == "wss":
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
            key = base64.b64encode(os.urandom(16)).decode()
            path = (u.path or "/") + (f"?{u.query}" if u.query else "")
            lines = [
                f"GET {path} HTTP/1.1",
                f"Host: {host if u.port is None else f'{host}:{port}'}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {key}",
                "Sec-WebSocket-Version: 13",
                *(f"{k}: {v}" for k, v in (headers or {}).items()),
            ]
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("ハンドシェイク中に切断されました")
                buf += chunk
                if len(buf) > 65536:
                    raise ConnectionError("ハンドシェイクの応答が大きすぎます")
            end = buf.index(b"\r\n\r\n")
            head = bytes(buf[:end]).decode("latin-1").split("\r\n")
            status = head[0].split(" ", 2)
            if len(status) < 2 or status[1] != "101":
                raise ConnectionError(f"WebSocket に切り替えられませんでした: {head[0]}")
            hdrs = {}
            for line in head[1:]:
                k, _, v = line.partition(":")
                hdrs[k.strip().lower()] = v.strip()
            accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
            if hdrs.get("sec-websocket-accept") != accept:
                raise ConnectionError("Sec-WebSocket-Accept が一致しません")
        except BaseException:
            sock.close()
            raise
        self.sock = sock
        self._buf = buf[end + 4:]
        self._frags: list[bytes] = []
        self._frag_op = 0
        self.closed = False

    def _fill(self, timeout: float) -> bool:
        self.sock.settimeout(max(timeout, 0.001))
        try:
            chunk = self.sock.recv(1 << 16)
        except (TimeoutError, socket.timeout):  # 3.10 未満では別の例外
            return False
        if not chunk:
            raise ConnectionError("接続が閉じられました")
        self._buf += chunk
        return True

    def _frame(self) -> tuple[bool, int, bytes] | None:
        """バッファに完全なフレームがあれば取り出す。"""
        buf = self._buf
        if len(buf) < 2:
            return None
        b1, b2 = buf[0], buf[1]
        n, i = b2 & 0x7F, 2
        if n == 126:
            if len(buf) < 4:
                return None
            n, i = struct.unpack_from("!H", buf, 2)[0], 4
        elif n == 127:
            if len(buf) < 10:
                return None
            n, i = struct.unpack_from("!Q", buf, 2)[0], 10
        mask = None
        if b2 & 0x80:
            if len(buf) < i + 4:
                return None
            mask, i = bytes(buf[i:i + 4]), i + 4
        if len(buf) < i + n:
            return None
        payload = bytes(buf[i:i + n])
        del buf[:i + n]
        return bool(b1 & 0x80), b1 & 0x0F, _xor(payload, mask) if mask else payload

    def recv(self, timeout: float) -> tuple[int, bytes] | None:
        """テキスト (1) / バイナリ (2) のメッセージを 1 つ返す。timeout 秒で届かなければ None。

        ping には pong を返す。相手が close したら WebSocketClosed。
        """
        deadline = time.monotonic() + timeout
        while True:
            frame = self._frame()
            if frame is None:
                left = deadline - time.monotonic()
                if left <= 0 or not self._fill(left):
                    return None
                continue
            fin, op, payload = frame
            if op == 0x8:
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1005
                if not self.closed:
                    self.closed = True
                    try:
                        self._send_frame(0x8, payload[:2])
                    except OSError:
                        pass
                raise WebSocketClosed(code, payload[2:].decode("utf-8", "replace"))
            if op == 0x9:
                self._send_frame(0xA, payload)
                continue
            if op in (0x1, 0x2):
                self._frag_op, self._frags = op, [payload]
            elif op == 0x0 and self._frags:
                self._frags.append(payload)
            else:
                continue  # pong など
            if fin:
                data, self._frags = b"".join(self._frags), []
                return self._frag_op, data

    def _send_frame(self, op: int, data: bytes) -> None:
        head = bytearray([0x80 | op])
        n = len(data)
        if n < 126:
            head.append(0x80 | n)
        elif n < 1 << 16:
            head.append(0x80 | 126)
            head += struct.pack("!H", n)
        else:
            head.append(0x80 | 127)
            head += struct.pack("!Q", n)
        mask = os.urandom(4)
        self.sock.settimeout(30)
        self.sock.sendall(bytes(head) + mask + _xor(data, mask))

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode())

    def close(self, code: int = 1000) -> None:
        if not self.closed:
            self.closed = True
            try:
                self._send_frame(0x8, struct.pack("!H", code))
            except OSError:
                pass
        try:
            self.sock.close()
        except OSError:
            pass


# -------------------------------------------------------------------- Gateway


class Gateway:
    """stop がセットされるまで Gateway に接続し続け、Dispatch (op 0) を on_dispatch に渡す。

    on_dispatch はこの (run を呼んだ) スレッドから呼ばれるので、重い処理はキューに渡すこと。
    """

    def __init__(
        self,
        token: str,
        on_dispatch: Callable[[str, Any], None],
        *,
        stop: threading.Event,
        url: str = DEFAULT_URL,
        intents: int = INTENTS,
        on_status: Callable[[str, str | None], None] | None = None,
        user_agent: str | None = None,
    ):
        self.token = token
        self.on_dispatch = on_dispatch
        self.stop = stop
        self.url = url or DEFAULT_URL
        self.intents = intents
        self.on_status = on_status
        self.user_agent = user_agent
        self.session_id: str | None = None
        self.resume_url: str | None = None
        self.seq: int | None = None
        self.latency_ms: int | None = None
        self._became_ready = False

    def _status(self, state: str, detail: str | None = None) -> None:
        if self.on_status:
            self.on_status(state, detail)

    def run(self) -> None:
        """致命的なエラーは GatewayError。それ以外は指数バックオフで再接続し続ける。"""
        backoff = 1.0
        try:
            while not self.stop.is_set():
                self._became_ready = False
                try:
                    resume, delay = self._connection()
                except GatewayError:
                    raise
                except (OSError, ValueError, KeyError, zlib.error) as e:
                    # ConnectionError / ssl.SSLError / WebSocketClosed も OSError
                    resume, delay = True, backoff
                    backoff = min(backoff * 2, 60)
                    self._status("reconnecting", f"{e} ({delay:.0f} 秒後に再試行)")
                else:
                    if not self.stop.is_set():
                        self._status("reconnecting", None)
                if self._became_ready:
                    backoff = 1.0
                if not resume:
                    self.session_id = self.resume_url = self.seq = None
                if self.stop.wait(delay):
                    break
        finally:
            self._status("stopped", None)

    def _close_outcome(self, e: WebSocketClosed) -> tuple[bool, float]:
        if e.code in FATAL_CLOSE:
            raise GatewayError(f"{FATAL_CLOSE[e.code]} (close {e.code}{': ' + e.reason if e.reason else ''})")
        if e.code in (4007, 4009):  # seq 不正 / セッションタイムアウト → 新しいセッションで
            return False, 1.0
        if e.code == 4008:  # 送信しすぎ
            return True, 10.0
        return True, 1.0

    def _connection(self) -> tuple[bool, float]:
        """1 回分の接続。戻り値は (次に Resume するか, 再接続までの秒数)。"""
        resume = bool(self.session_id and self.resume_url)
        base = (self.resume_url if resume else self.url) or DEFAULT_URL
        url = f"{base.rstrip('/')}/?v={API_VERSION}&encoding=json&compress=zlib-stream"
        self._status("resuming" if resume else "connecting")
        ws = WebSocket(url, headers={"User-Agent": self.user_agent} if self.user_agent else None)
        inflator = zlib.decompressobj()
        zbuf = bytearray()
        close_code = 4000  # 1000 / 1001 で閉じるとセッションが無効になるので、再接続時は 4000

        def read(timeout: float) -> dict[str, Any] | None:
            deadline = time.monotonic() + timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                msg = ws.recv(left)
                if msg is None:
                    return None
                op, data = msg
                if op == 0x2:  # zlib-stream: 末尾が Z_SYNC_FLUSH になるまで溜める
                    zbuf.extend(data)
                    if zbuf[-4:] != ZLIB_SUFFIX:
                        continue
                    data = inflator.decompress(bytes(zbuf))
                    zbuf.clear()
                return json.loads(data)

        def send(payload: dict[str, Any]) -> None:
            ws.send_text(json.dumps(payload))

        try:
            hello = read(30)
            if not hello or hello.get("op") != OP_HELLO:
                raise ConnectionError("Hello を受信できませんでした")
            interval = float(hello["d"]["heartbeat_interval"]) / 1000

            if resume:
                send({"op": OP_RESUME, "d": {"token": self.token, "session_id": self.session_id, "seq": self.seq}})
            else:
                self.seq = None
                send({"op": OP_IDENTIFY, "d": {
                    "token": self.token,
                    "intents": self.intents,
                    "properties": {"os": platform.system(), "browser": "discord-dumper", "device": "discord-dumper"},
                    "large_threshold": 250,
                }})
                self._status("identifying")

            next_beat = time.monotonic() + interval * random.random()
            awaiting_ack = False
            sent_at = 0.0
            while True:
                if self.stop.is_set():
                    close_code = 1000
                    return True, 0.0
                now = time.monotonic()
                if now >= next_beat:
                    if awaiting_ack:
                        # ゾンビ接続: ACK が返ってこないので切って Resume する
                        return True, 1.0
                    send({"op": OP_HEARTBEAT, "d": self.seq})
                    awaiting_ack, sent_at, next_beat = True, now, now + interval
                p = read(min(1.0, max(0.01, next_beat - now)))
                if p is None:
                    continue
                op = p.get("op")
                if op == OP_DISPATCH:
                    if p.get("s") is not None:
                        self.seq = p["s"]
                    t, d = p.get("t") or "", p.get("d")
                    if t == "READY":
                        self.session_id = d.get("session_id")
                        self.resume_url = d.get("resume_gateway_url")
                        self._became_ready = True
                        self._status("ready")
                    elif t == "RESUMED":
                        self._became_ready = True
                        self._status("ready", "セッションを再開しました")
                    self.on_dispatch(t, d)
                elif op == OP_HEARTBEAT:
                    send({"op": OP_HEARTBEAT, "d": self.seq})
                elif op == OP_HEARTBEAT_ACK:
                    awaiting_ack = False
                    self.latency_ms = int((time.monotonic() - sent_at) * 1000)
                elif op == OP_RECONNECT:
                    return True, 0.5
                elif op == OP_INVALID_SESSION:
                    return bool(p.get("d")), random.uniform(1, 5)
        except WebSocketClosed as e:
            return self._close_outcome(e)
        finally:
            ws.close(close_code)
