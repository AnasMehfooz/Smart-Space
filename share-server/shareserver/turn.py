"""ICE servers for a room: STUN plus TURN with coturn REST-API credentials (use-auth-secret).

username = "<expiry_unix>:<slug_hash>", credential = base64(HMAC-SHA1(secret, username)), valid 2 hours.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import time

from .config import Settings


def slug_hash(slug: str) -> str:
    """What logs and TURN usernames carry instead of the slug."""
    return hashlib.sha256(slug.encode()).hexdigest()[:12]


def turn_credentials(secret: str, slug: str, ttl_s: int, now: float | None = None) -> tuple[str, str]:
    expiry = int((time.time() if now is None else now) + ttl_s)
    username = f"{expiry}:{slug_hash(slug)}"
    mac = hmac.new(secret.encode(), username.encode(), hashlib.sha1).digest()
    return username, base64.b64encode(mac).decode()


def ice_servers(settings: Settings, slug: str, now: float | None = None, stun: bool = True) -> list[dict]:
    """stun=False: the room is for the same network only (host candidates, nothing asks a server outside)."""
    if not stun:
        return []
    host = settings.turn_host or (settings.public_host if not settings.stun_urls else "")
    if not host:
        # the PC's own server (quick tunnel): public STUN only, no relay of ours; local development: nothing
        return [{"urls": list(settings.stun_urls)}] if settings.stun_urls else []
    servers: list[dict] = [{"urls": [f"stun:{host}:3478"]}]
    if settings.turn_secret:
        username, credential = turn_credentials(settings.turn_secret, slug, settings.turn_ttl_s, now)
        servers.append({
            "urls": [f"turn:{host}:3478?transport=udp", f"turn:{host}:3478?transport=tcp", f"turns:{host}:5349"],
            "username": username,
            "credential": credential,
        })
    return servers
