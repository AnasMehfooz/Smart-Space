"""Settings from SS_* environment variables (see .env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _default_page_dir() -> Path:
    # In the Docker image the page is copied to /app/share_page at build time; in the repo it is the backend's.
    for p in (HERE.parent / "share_page", HERE.parent.parent / "backend" / "app" / "share_page"):
        if (p / "index.html").is_file():
            return p
    return HERE.parent / "share_page"


@dataclass
class Settings:
    public_host: str = ""          # e.g. share.smartspace.app (CSP wss:// origin, TURN host); empty in local dev
    turn_host: str = ""            # where coturn listens; defaults to public_host
    turn_secret: str = ""          # coturn static-auth-secret; empty = STUN only
    trust_proxy: bool = False      # take the client IP from X-Forwarded-For (only behind Caddy)
    # Run by the PC itself behind a Cloudflare quick tunnel (the free setup): the client IP comes from
    # CF-Connecting-IP, STUN is Cloudflare's, and only the PC that knows host_token may open rooms.
    trust_cf: bool = False
    stun_urls: list[str] = field(default_factory=list)  # e.g. ["stun:stun.cloudflare.com:3478"]; used when turn_host is empty
    host_token: str = ""           # when set, /ws/host needs the X-SS-Host-Token header with this value
    # "<ip>:<port>" where the PC also serves Same Wi-Fi shares over plain http (CSP ws:// origins); set while open
    lan_origins: list[str] = field(default_factory=list)
    page_dir: Path = field(default_factory=_default_page_dir)
    # limits (section 12.2)
    max_message: int = 64 * 1024
    idle_s: float = 60.0           # a socket that sends nothing (not even a ping) for this long is closed
    first_message_s: float = 10.0  # the host must say "host" within this
    room_ttl_max_s: int = 3600     # a room nobody joined expires after at most 1 h
    host_grace_s: float = 120.0    # a room is removed 2 min after the PC's socket dropped
    max_browsers: int = 2          # concurrent browser sockets per room
    max_joins_per_hour: int = 20   # per room
    max_ws_per_minute: int = 30    # per IP
    max_rooms_per_ip: int = 10
    turn_ttl_s: int = 7200         # TURN credentials are valid 2 h
    tombstone_s: float = 7200.0    # remember why a room ended (expired / closed / host_offline) this long

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        s = cls(
            public_host=env.get("SS_PUBLIC_HOST", "").strip(),
            turn_host=env.get("SS_TURN_HOST", "").strip(),
            turn_secret=env.get("SS_TURN_SECRET", ""),
            trust_proxy=env.get("SS_TRUST_PROXY", "") in ("1", "true", "yes"),
        )
        if env.get("SS_PAGE_DIR"):
            s.page_dir = Path(env["SS_PAGE_DIR"])
        if not s.turn_host:
            s.turn_host = s.public_host
        return s
