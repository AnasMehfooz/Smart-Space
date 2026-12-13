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
        from aiortc import RTCPeerConnection, RTCSessionDescription

        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                if msg.get("t") == "signal" and msg["data"].get("type") == "offer":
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

                    await self.pc.setRemoteDescription(RTCSessionDescription(**msg["data"]))
                    await self.pc.setLocalDescription(await self.pc.createAnswer())
                    await self.ws.send(json.dumps({"t": "signal", "data": {
                        "type": "answer", "sdp": self.pc.localDescription.sdp}}))
        except Exception:
            pass

    async def close(self):
        if self.reader:
            self.reader.cancel()
        if self.pc:
            await self.pc.close()
        if self.ws:
            await self.ws.close()
