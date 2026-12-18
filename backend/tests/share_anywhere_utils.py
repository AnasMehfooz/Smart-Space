"""Helpers for the Anywhere tests: a local copy of the connection server (share-server/) on 127.0.0.1, and a
"browser" made of aiortc + a WebSocket client, so nothing reaches the internet."""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import threading
import time
from pathlib import Path

SHARE_SERVER_DIR = Path(__file__).resolve().parents[2] / "share-server"


class LocalSignalServer:
    """share-server's app in a uvicorn.Server on its own thread and event loop."""

    def __init__(self, **settings):
        if str(SHARE_SERVER_DIR) not in sys.path:
            sys.path.insert(0, str(SHARE_SERVER_DIR))
        import uvicorn
        from shareserver.app import create_app
        from shareserver.config import Settings
        from shareserver.hub import Hub

        self.settings = Settings(page_dir=SHARE_SERVER_DIR / "missing", **settings)
        self.hub = Hub(self.settings)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        cfg = uvicorn.Config(create_app(self.settings, self.hub), log_config=None, access_log=False,
                             ws_max_size=64 * 1024, ws_ping_interval=None, lifespan="on",
                             log_level="warning")  # as in production: no "<ip> - WebSocket /ws/join/<slug>" lines
        self.server = uvicorn.Server(cfg)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.thread = threading.Thread(target=self._run, name="test-share-server", daemon=True)
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline or not self.thread.is_alive():
                raise RuntimeError("the local connection server didn't start")
            time.sleep(0.02)

    def _run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self.server.serve(sockets=[self.sock]))

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    def call(self, fn, *args):
        """Run a hub coroutine on the server's loop."""
        return asyncio.run_coroutine_threadsafe(fn(*args), self.loop).result(5)

    def stop(self):
        self.server.should_exit = True
        self.thread.join(10)
        self.sock.close()


class Browser:
    """The other device: joins the room over a WebSocket and answers the PC's offer with aiortc."""

    def __init__(self, signal_url: str, slug: str, rejoin: str | None = None):
        self.url = f"{signal_url}/ws/join/{slug}" + (f"?rejoin={rejoin}" if rejoin else "")
        self.ws = None
        self.pc = None
        self.channel = None
        self.opened = asyncio.Event()
        self.messages: asyncio.Queue = asyncio.Queue()
        self.joined: dict | None = None
        self.reader: asyncio.Task | None = None

    async def join(self) -> dict:
        """Connect and return the first message (joined, or an error)."""
        from websockets.asyncio.client import connect

        self.ws = await connect(self.url, max_size=64 * 1024, ping_interval=None)
        first = json.loads(await self.ws.recv())
        if first.get("t") == "joined":
            self.joined = first
            self.reader = asyncio.create_task(self._read())
        return first

    async def _read(self):
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                if msg.get("t") == "signal" and msg["data"].get("type") == "offer":
                    answer = await self.answer(msg["data"])
                    await self.ws.send(json.dumps({"t": "signal", "data": answer}))
        except Exception:
            pass

    async def answer(self, offer: dict) -> dict:
        """Take an SDP offer (from the PC, or from someone in the middle) and return the answer."""
        from aiortc import RTCPeerConnection, RTCSessionDescription

        self.pc = RTCPeerConnection()

        @self.pc.on("datachannel")
        def on_dc(ch):
            self.channel = ch

            @ch.on("message")
            def on_msg(m):
                self.messages.put_nowait(m)

            if ch.readyState == "open":
                self.opened.set()
            else:
                ch.on("open", self.opened.set)

        await self.pc.setRemoteDescription(RTCSessionDescription(**offer))
        await self.pc.setLocalDescription(await self.pc.createAnswer())
        from app.services.share_anywhere import only_sha256

        return {"type": "answer", "sdp": only_sha256(self.pc.localDescription.sdp)}  # as a browser sends it

    # ---- the auth handshake (section 13), as the share page does it -------------------------------------------
    def fingerprints(self) -> tuple[str, str]:
        """(fp_pc, fp_browser) as this browser sees them."""
        from app.services.share_anywhere import fingerprint

        return fingerprint(self.pc.remoteDescription.sdp), fingerprint(self.pc.localDescription.sdp)

    def send(self, msg: dict) -> None:
        self.channel.send(json.dumps(msg))

    async def recv(self, timeout: float = 10.0):
        m = await asyncio.wait_for(self.messages.get(), timeout)
        return json.loads(m) if isinstance(m, str) else m

    async def auth(self, key: str, label: str = "Pixel 8", resume_token: str | None = None,
                   fps: tuple[str, str] | None = None) -> dict:
        from app.services.share_channel import auth_mac

        fp_pc, fp_browser = fps or self.fingerprints()
        msg = {"t": "auth", "v": 1, "label": label, "mac": auth_mac(key, "browser", fp_pc, fp_browser)}
        if resume_token:
            msg["resume_token"] = resume_token
        self.send(msg)
        return await self.recv()

    def pc_mac_ok(self, key: str, reply: dict) -> bool:
        """The browser's check that it talks to the real PC (it knows the key too)."""
        import hmac as _hmac

        from app.services.share_channel import auth_mac

        fp_pc, fp_browser = self.fingerprints()
        return _hmac.compare_digest(auth_mac(key, "pc", fp_pc, fp_browser).encode(), reply.get("mac", "").encode())

    async def recv_json(self, t: str, timeout: float = 10.0) -> dict:
        """The next control message of type t (others in between are skipped)."""
        deadline = time.time() + timeout
        while True:
            m = await self.recv(max(0.1, deadline - time.time()))
            if isinstance(m, dict) and m.get("t") == t:
                return m

    async def download(self, f: int, pieces: int, have: dict[int, bytes] | None = None, stop_after: int | None = None,
                       corrupt: dict[int, int] | None = None, timeout: float = 120.0, _store: dict | None = None) -> dict:
        """What the share page does for one file: want what's missing, check each piece's SHA-256, store it and send
        have (or bad), until file_done. stop_after: return once that many pieces are stored in total (the test then
        cuts the connection). corrupt: {piece: times} to report bad. Returns {"pieces", "sent" (piece numbers the PC
        sent, in order), "end" (file_done, an error, or None)}."""
        import hashlib

        have = _store if _store is not None else dict(have or {})
        corrupt = dict(corrupt or {})
        ranges, run = [], None
        for p in sorted(have):
            if run and p == run[1] + 1:
                run[1] = p
            else:
                run = [p, p]
                ranges.append(run)
        self.send({"t": "want", "f": f, "have": ranges})
        sent: list[int] = []
        deadline = time.time() + timeout
        header, buf = None, bytearray()
        while True:
            if stop_after is not None and len(have) >= stop_after:
                return {"pieces": have, "sent": sent, "end": None}
            m = await self.recv(max(0.1, deadline - time.time()))
            if isinstance(m, (bytes, bytearray)):
                assert header is not None, "bytes without a piece header"
                assert len(m) <= 16 * 1024
                buf += m
                if len(buf) < header["len"]:
                    continue
                assert len(buf) == header["len"]
                p = header["p"]
                ok = hashlib.sha256(buf).hexdigest() == header["sha256"]
                if corrupt.get(p, 0) > 0:
                    corrupt[p] -= 1
                    ok = False
                if ok:
                    have[p] = bytes(buf)
                self.send({"t": "have" if ok else "bad", "f": f, "p": p})
                header, buf = None, bytearray()
                continue
            if m.get("t") == "piece" and m.get("f") == f:
                assert header is None, "a piece header in the middle of a piece"
                header = m
                sent.append(m["p"])
            elif m.get("t") == "file_done" and m.get("f") == f:
                assert len(have) == pieces
                return {"pieces": have, "sent": sent, "end": m}
            elif m.get("t") == "error":
                return {"pieces": have, "sent": sent, "end": m}

    def send_piece(self, u: str, p: int, data: bytes, sha: str | None = None) -> None:
        import hashlib

        self.send({"t": "piece", "u": u, "p": p, "len": len(data), "sha256": sha or hashlib.sha256(data).hexdigest()})
        for i in range(0, len(data), 16 * 1024):
            self.channel.send(data[i:i + 16 * 1024])

    async def upload(self, u: str, data: bytes, skip: set[int] | None = None, stop_after: int | None = None,
                     corrupt: dict[int, int] | None = None, window: int = 4, timeout: float = 120.0) -> dict:
        """What the share page does to send one accepted file: 1 MiB pieces (not those in skip), at most `window`
        unacknowledged, a piece again after "bad". corrupt: {piece: times} to send a wrong SHA-256. stop_after:
        return once that many pieces are acknowledged. Returns {"acked", "sent", "end"}."""
        piece = 1024 * 1024
        n = (len(data) + piece - 1) // piece
        todo = [p for p in range(n) if p not in (skip or set())]
        corrupt = dict(corrupt or {})
        acked: list[int] = []
        sent: list[int] = []
        flight: set[int] = set()
        deadline = time.time() + timeout
        while True:
            while todo and len(flight) < window:
                p = todo.pop(0)
                bad = corrupt.get(p, 0) > 0
                if bad:
                    corrupt[p] -= 1
                self.send_piece(u, p, data[p * piece:(p + 1) * piece], sha="0" * 64 if bad else None)
                flight.add(p)
                sent.append(p)
            if stop_after is not None and len(acked) >= stop_after:
                return {"acked": acked, "sent": sent, "end": None}
            m = await self.recv(max(0.1, deadline - time.time()))
            if not isinstance(m, dict) or m.get("u") != u:
                continue
            if m["t"] == "have":
                flight.discard(m["p"])
                acked.append(m["p"])
            elif m["t"] == "bad":
                flight.discard(m["p"])
                todo.insert(0, m["p"])
            elif m["t"] in ("file_done", "error"):
                return {"acked": acked, "sent": sent, "end": m}

    async def closed(self, timeout: float = 10.0) -> None:
        deadline = time.time() + timeout
        while self.channel is not None and self.channel.readyState != "closed":
            if time.time() > deadline:
                raise AssertionError("the channel stayed open")
            await asyncio.sleep(0.05)

    async def close(self):
        if self.reader:
            self.reader.cancel()
        if self.pc:
            try:  # see PC_CLOSE_TIMEOUT_S: aiortc can hang closing a connection with data still in flight
                await asyncio.wait_for(self.pc.close(), 5)
            except asyncio.TimeoutError:
                pass
        if self.ws:
            await self.ws.close()


class ManInTheMiddle:
    """A dishonest connection server: it joins the room as "the browser" and, to the real browser, plays the PC
    with its own peer connection, relaying the data channel both ways. It has no key, so it can only pass the
    real browser's messages on: each side then sees the attacker's DTLS fingerprint, not the other's."""

    def __init__(self, signal_url: str, slug: str):
        self.to_pc = Browser(signal_url, slug)   # the attacker's leg to the PC
        self.pc_b = None
        self.ch_b = None

    async def connect(self, victim: Browser) -> None:
        from aiortc import RTCPeerConnection, RTCSessionDescription

        assert (await self.to_pc.join())["t"] == "joined"
        await asyncio.wait_for(self.to_pc.opened.wait(), 20)
        self.pc_b = RTCPeerConnection()
        self.ch_b = self.pc_b.createDataChannel("ss", ordered=True)
        await self.pc_b.setLocalDescription(await self.pc_b.createOffer())
        answer = await victim.answer({"type": "offer", "sdp": self.pc_b.localDescription.sdp})
        await self.pc_b.setRemoteDescription(RTCSessionDescription(**answer))
        await asyncio.wait_for(victim.opened.wait(), 20)
        a = self.to_pc.channel

        @self.ch_b.on("message")
        def to_pc(m):  # victim -> PC, untouched
            a.send(m)

        # PC -> victim: whatever arrives on the attacker's PC leg
        async def pump():
            while True:
                m = await self.to_pc.messages.get()
                if self.ch_b.readyState == "open":
                    self.ch_b.send(m)

        self.pump = asyncio.create_task(pump())

    async def close(self):
        self.pump.cancel()
        await self.pc_b.close()
        await self.to_pc.close()
