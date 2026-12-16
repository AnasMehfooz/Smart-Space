"""The connection server's HTTP and WebSocket endpoints (spec section 12).

GET /health, GET /s/{slug} (the share page, also for unknown slugs so slugs can't be probed), GET /static/...
(the page's JS and CSS under hashed names), WSS /ws/host (the PC), WSS /ws/join/{slug} (the browser).
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging

from fastapi import FastAPI, WebSocket
from fastapi.responses import JSONResponse, Response
from starlette.websockets import WebSocketDisconnect, WebSocketState

from . import __version__
from .config import Settings
from .hub import SLUG_RE, Hub, Peer, Room

log = logging.getLogger("shareserver")

ASSETS = {"share.js": "text/javascript; charset=utf-8", "share.css": "text/css; charset=utf-8"}


class Page:
    """index.html with its JS and CSS under content-hashed /static/ names (long cache, new name on every change)."""

    def __init__(self, page_dir):
        self.ok = False
        self.static: dict[str, tuple[bytes, str]] = {}
        self.html = ""
        try:
            html = (page_dir / "index.html").read_text(encoding="utf-8")
            assets = dict(ASSETS)
            if (page_dir / "rtc.js").is_file():  # the encrypted (WebRTC) page script, when the page has it
                html = html.replace("/s/{{SLUG}}/share.js", "/s/{{SLUG}}/rtc.js")
                assets = {"rtc.js": ASSETS["share.js"], "share.css": ASSETS["share.css"]}
            for name, ctype in assets.items():
                body = (page_dir / name).read_bytes()
                stem, ext = name.rsplit(".", 1)
                hashed = f"{stem}.{hashlib.sha256(body).hexdigest()[:12]}.{ext}"
                self.static[hashed] = (body, ctype)
                html = html.replace(f"/s/{{{{SLUG}}}}/{name}", f"/static/{hashed}")
            self.html, self.ok = html, True
        except OSError:
            log.warning("page_missing")

    def render(self, slug: str) -> str:
        return self.html.replace("{{SLUG}}", slug)  # the slug matched SLUG_RE: [a-z0-9] only


class WsSocket:
    def __init__(self, ws: WebSocket):
        self.ws = ws

    async def send(self, msg: dict) -> None:
        if self.ws.application_state == WebSocketState.CONNECTED:
            await self.ws.send_text(json.dumps(msg, separators=(",", ":")))

    async def close(self, code: int = 1000) -> None:
        if self.ws.application_state == WebSocketState.CONNECTED:
            await self.ws.close(code)


def client_ip(settings: Settings, scope_client, headers) -> str:
    if settings.trust_cf and scope_client is not None and scope_client.host in ("127.0.0.1", "::1"):
        cf = headers.get("cf-connecting-ip")
        if cf:
            return cf.strip()  # set by Cloudflare's edge, through cloudflared on 127.0.0.1 (a device on the Wi-Fi
                               # connects directly, so its own header is never believed)
    if settings.trust_proxy:
        xff = headers.get("x-forwarded-for")
        if xff:
            return xff.split(",")[-1].strip()  # the entry the trusted proxy (Caddy) added
    return scope_client.host if scope_client else "?"


def create_app(settings: Settings | None = None, hub: Hub | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    hub = hub or Hub(settings)
    page = Page(settings.page_dir)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        async def sweeper():
            while True:
                await asyncio.sleep(5)
                try:
                    await hub.sweep()
                except Exception as e:  # keep sweeping
                    log.warning("sweep_failed %s", e.__class__.__name__)

        task = asyncio.create_task(sweeper())
        try:
            yield
        finally:
            task.cancel()
            await hub.shutdown()

    app = FastAPI(title="Smart Space connection server", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.hub, app.state.settings = hub, settings

    def csp() -> str:  # public_host can be set after start (the tunnel's name is known only then)
        return ("default-src 'self'; connect-src 'self'" + (f" wss://{settings.public_host}" if settings.public_host else "")
                + "".join(f" ws://{o}" for o in settings.lan_origins)
                + "; img-src 'self' data:; style-src 'self'; script-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                "form-action 'self'")

    @app.middleware("http")
    async def headers(request, call_next):
        resp = await call_next(request)
        resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        resp.headers["Content-Security-Policy"] = csp()
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    @app.get("/health")
    def health():
        return {"ok": True, "version": __version__}

    @app.get("/s/{slug}")
    def share_page(slug: str):
        if not SLUG_RE.match(slug):
            return JSONResponse({"error": "not_found"}, status_code=404)
        if not page.ok:
            return JSONResponse({"error": "page_missing"}, status_code=503)
        return Response(page.render(slug), media_type="text/html; charset=utf-8")

    @app.get("/static/{name}")
    def static(name: str):
        item = page.static.get(name)
        if item is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return Response(item[0], media_type=item[1], headers={"Cache-Control": "public, max-age=31536000, immutable"})

    async def receive(ws: WebSocket, timeout: float) -> dict | None:
        """The next JSON object, or None when the socket is done (closed, idle, too big, not text, not JSON)."""
        try:
            m = await asyncio.wait_for(ws.receive(), timeout)
        except asyncio.TimeoutError:
            await WsSocket(ws).close(1001)
            return None
        if m["type"] == "websocket.disconnect":
            return None
        text = m.get("text")
        if text is None:
            await WsSocket(ws).close(1003)
            return None
        if len(text.encode()) > settings.max_message:
            await WsSocket(ws).close(1009)
            return None
        try:
            msg = json.loads(text)
        except ValueError:
            await WsSocket(ws).close(1007)
            return None
        return msg if isinstance(msg, dict) else {}

    async def admitted(ws: WebSocket) -> bool:
        if not hub.allow_socket(client_ip(settings, ws.client, ws.headers)):
            await ws.close(1008)  # before accept: the handshake is refused
            return False
        await ws.accept()
        return True

    @app.websocket("/ws/host")
    async def ws_host(ws: WebSocket):
        if settings.host_token:
            given = ws.headers.get("x-ss-host-token", "")
            if not hmac.compare_digest(given.encode(), settings.host_token.encode()):
                await ws.close(1008)  # before accept: only this PC may open rooms
                return
        if not await admitted(ws):
            return
        sock = WsSocket(ws)
        room: Room | None = None
        try:
            first = await receive(ws, settings.first_message_s)
            if first is None:
                return
            room = await hub.host(sock, client_ip(settings, ws.client, ws.headers), first)
            if room is None:
                await sock.close(1008)
                return
            while True:
                msg = await receive(ws, settings.idle_s)
                if msg is None or not await hub.from_host(room, sock, msg):
                    break
        except WebSocketDisconnect:
            pass
        finally:
            if room is not None:
                await hub.host_left(room, sock)
            await sock.close()

    @app.websocket("/ws/join/{slug}")
    async def ws_join(ws: WebSocket, slug: str):
        if not await admitted(ws):
            return
        sock = WsSocket(ws)
        joined: tuple[Room, Peer] | None = None
        try:
            if not SLUG_RE.match(slug):
                await sock.send({"t": "error", "code": "not_found"})
                return
            joined = await hub.join(sock, slug, ws.query_params.get("rejoin"))
            if joined is None:
                return
            room, peer = joined
            while True:
                msg = await receive(ws, settings.idle_s)
                if msg is None or not await hub.from_peer(room, peer, msg):
                    break
        except WebSocketDisconnect:
            pass
        finally:
            if joined is not None:
                await hub.peer_left(*joined)
            await sock.close()

    return app
