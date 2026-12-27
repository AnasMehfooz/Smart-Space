"""Settings, given by the backend that runs this server (app/services/share_tunnel.py)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent


@dataclass
class Settings:
    public_host: str = ""          # the tunnel's name (CSP wss:// origin), known once the tunnel is up
    # Behind the Cloudflare quick tunnel: the client IP comes from CF-Connecting-IP (only on a loopback connection),
    # and only the PC that knows host_token may open rooms.
    trust_cf: bool = False
    stun_urls: list[str] = field(default_factory=list)  # e.g. ["stun:stun.cloudflare.com:3478"]
    host_token: str = ""           # when set, /ws/host needs the X-SS-Host-Token header with this value
    # "<ip>:<port>" where the PC also serves Same Wi-Fi shares over plain http (CSP ws:// origins); set while open
    lan_origins: list[str] = field(default_factory=list)
    page_dir: Path = field(default_factory=lambda: HERE.parent.parent / "backend" / "app" / "share_page")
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
    tombstone_s: float = 7200.0    # remember why a room ended (expired / closed / host_offline) this long

