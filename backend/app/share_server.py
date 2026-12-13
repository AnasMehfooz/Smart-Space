"""The LAN share server (BE-70): what a phone or another PC on the same Wi-Fi talks to.

A second, tiny FastAPI app, served by its own uvicorn.Server in the backend's event loop, on 0.0.0.0:<share port>,
only while a Same Wi-Fi share is open (ShareService starts and stops it). It has no token middleware and no CORS,
and none of the /api/v1 routes: everything is under /s/{slug}, unlocked by the 6-digit code or the QR key, and
every byte needs Allow on the PC first.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import re
from typing import TYPE_CHECKING, Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from app.config import app_dir
from app.errors import AppError, install_error_handlers

if TYPE_CHECKING:
    from app.services.share import Peer, ShareService, ShareSession

COOKIE = "ss_peer"
JSON_LIMIT = 256 * 1024
PAGE_DIR = "share_page"
PAGE_CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
SECURITY_HEADERS = [
    (b"cache-control", b"no-store"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
    (b"content-security-policy", PAGE_CSP.encode()),
]
STATIC = {"share.js": "text/javascript; charset=utf-8", "share.css": "text/css; charset=utf-8"}


class ShareServer(uvicorn.Server):
    """uvicorn.Server that leaves the process's signal handlers to the main server."""

    def __init__(self, app: FastAPI):
        super().__init__(uvicorn.Config(app, log_config=None, access_log=False, lifespan="off", server_header=False,
                                        timeout_graceful_shutdown=1, limit_concurrency=64, timeout_keep_alive=10))

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def _host_ok(host: str) -> bool:
    """Links are always http://<IPv4>:<port>/s/...; a request for another host name (DNS rebinding) is refused."""
    name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).version == 4
    except ValueError:
        return False


class ShareHeadersMiddleware:
    """Security headers on every response; unknown Host header -> 404."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        host = next((v.decode("latin-1") for k, v in scope.get("headers", []) if k == b"host"), "")
        if not _host_ok(host):
            resp = PlainTextResponse("Not found", status_code=404)
            return await resp(scope, receive, self._wrap(send))
        await self.app(scope, receive, self._wrap(send))

    @staticmethod
    def _wrap(send):
        async def _send(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", [])
                           if k.lower() not in {h for h, _ in SECURITY_HEADERS}]
                message["headers"] = headers + SECURITY_HEADERS
            await send(message)

        return _send


# ---- helpers ------------------------------------------------------------------------------------------------
def device_label(user_agent: str | None) -> str:
    """"Pixel 8", "iPhone", "Windows PC"... from the User-Agent (shown on the PC as "Pixel 8 wants to...")."""
    ua = user_agent or ""
    label = "Browser"
    if "iPhone" in ua:
        label = "iPhone"
    elif "iPad" in ua:
        label = "iPad"
    elif "Android" in ua:
        label = "Android phone"
        m = re.search(r"Android [\d.]+; (?:[a-z]{2}[-_][A-Za-z]{2}; )?([^;)]+?)(?: Build/[^;)]*)?\)", ua)
        if m and m.group(1).strip() not in ("K", "wv", "Mobile", "Tablet"):
            label = m.group(1).strip()
    elif "Windows" in ua:
        label = "Windows PC"
    elif "CrOS" in ua:
        label = "Chromebook"
    elif "Macintosh" in ua or "Mac OS X" in ua:
        label = "Mac"
    elif "Linux" in ua:
        label = "Linux PC"
    label = "".join(ch for ch in label if ch.isprintable())[:40].strip()
    return label or "Browser"


async def read_body(request: Request, limit: int) -> bytes:
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            if int(cl) > limit:
                raise AppError("PAYLOAD_TOO_LARGE", "Request body is too large", details={"limit": limit})
        except ValueError:
            raise AppError("VALIDATION_ERROR", "Bad Content-Length") from None
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > limit:
            raise AppError("PAYLOAD_TOO_LARGE", "Request body is too large", details={"limit": limit})
    return bytes(buf)


async def read_json(request: Request, limit: int = JSON_LIMIT) -> dict[str, Any]:
    """JSON bodies only (a cross-site form or text/plain post can't reach these routes), at most 256 KB."""
    if not request.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json":
        raise AppError("VALIDATION_ERROR", "Send JSON (Content-Type: application/json)", status=415)
    raw = await read_body(request, limit)
    try:
        body = json.loads(raw or b"{}")
    except (ValueError, UnicodeDecodeError):
        raise AppError("VALIDATION_ERROR", "Body is not valid JSON") from None
    if not isinstance(body, dict):
        raise AppError("VALIDATION_ERROR", "Body must be a JSON object")
    return body


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def create_share_app(svc: "ShareService") -> FastAPI:
    app = FastAPI(title="SMART SPACE share server", docs_url=None, redoc_url=None, openapi_url=None)
    install_error_handlers(app)
    app.add_middleware(ShareHeadersMiddleware)
    page_dir = app_dir() / PAGE_DIR

    def require_peer(sess: "ShareSession", request: Request, allowed: bool = False) -> "Peer":
        peer = svc.peer_for(sess, request.cookies.get(COOKIE))
        if peer is None or peer.status == "denied" or (allowed and peer.status != "allowed"):
            raise AppError("NOT_ALLOWED_YET", "Wait until the PC allows this device")
        return peer

    # ---- the page ---------------------------------------------------------------------------------------
    @app.get("/s/{slug}", include_in_schema=False)
    def page(slug: str):
        try:
            svc.by_slug(slug)
            status = 200
        except AppError as e:
            if e.code == "NOT_FOUND":
                return PlainTextResponse("Not found", status_code=404)
            status = e.status  # 410 expired / 423 locked: the page shows the matching screen
        html = (page_dir / "index.html").read_text(encoding="utf-8").replace("{{SLUG}}", slug)
        return HTMLResponse(html, status_code=status)

    def asset(slug: str, name: str) -> Response:
        try:
            svc.by_slug(slug)
        except AppError as e:
            if e.code == "NOT_FOUND":
                return PlainTextResponse("Not found", status_code=404)
        return Response((page_dir / name).read_bytes(), media_type=STATIC[name])

    @app.get("/s/{slug}/share.js", include_in_schema=False)
    def share_js(slug: str):
        return asset(slug, "share.js")

    @app.get("/s/{slug}/share.css", include_in_schema=False)
    def share_css(slug: str):
        return asset(slug, "share.css")

    # ---- unlocking --------------------------------------------------------------------------------------
    @app.post("/s/{slug}/auth")
    async def auth(slug: str, request: Request):
        import asyncio

        sess = svc.by_slug(slug)
        ip = _ip(request)
        wait = svc.ip_wait(ip)
        if wait:
            await asyncio.sleep(wait)
        peer = svc.peer_for(sess, request.cookies.get(COOKIE))
        if peer is not None:  # already unlocked on this device (e.g. a page reload)
            return {"peer_status": peer.status, "pc_name": svc.pc_name, "direction": sess.direction}
        body = await read_json(request, 4096)
        code, key = body.get("code"), body.get("key")
        if not isinstance(code, (str, type(None))) or not isinstance(key, (str, type(None))) or not (code or key):
            raise AppError("VALIDATION_ERROR", "Send {code} or {key}")
        if sess.allowed_peer() is not None:
            raise AppError("SHARE_ALREADY_USED", "This link is already used by another device")
        if not svc.check_code(sess, code, key):
            left = svc.wrong_code(sess, ip)
            if svc.wrong_code_delay:
                await asyncio.sleep(svc.wrong_code_delay)
            if left <= 0:
                raise AppError("SHARE_LOCKED", "Too many wrong codes. This link is closed.")
            raise AppError("WRONG_CODE", f"Wrong code, {left} tries left", details={"attempts_left": left})
        peer = svc.add_peer(sess, device_label(request.headers.get("user-agent")), ip)
        resp = JSONResponse({"peer_status": peer.status, "pc_name": svc.pc_name, "direction": sess.direction})
        resp.set_cookie(COOKIE, peer.cookie or "", httponly=True, samesite="strict", path=f"/s/{slug}")
        return resp

    @app.get("/s/{slug}/state")
    def state(slug: str, request: Request):
        sess = svc.by_slug(slug)
        peer = svc.peer_for(sess, request.cookies.get(COOKIE))
        if peer is None:
            raise AppError("NOT_ALLOWED_YET", "Unlock this link first")
        return svc.device_state(sess, peer)

    return app
