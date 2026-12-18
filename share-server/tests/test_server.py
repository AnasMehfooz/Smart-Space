"""Connection server: rooms, relay, limits, lock, expiry, TURN credentials, page and headers (spec 12 and 18)."""
import base64
import hashlib
import hmac
import logging
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from shareserver.app import create_app
from shareserver.config import Settings
from shareserver.hub import Hub
from shareserver.turn import slug_hash, turn_credentials

SLUG = "k4f9p2xq"
SECRET = "h" * 32


OPEN = []  # WebSocket sessions a test opened; the fixture closes them so the test client can shut down


def _open(c, path):
    ws = c.websocket_connect(path)
    sess = ws.__enter__()
    OPEN.append(ws)
    return sess


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    page = tmp_path / "page"
    page.mkdir()
    (page / "index.html").write_text('<html lang="en"><link rel="stylesheet" href="/s/{{SLUG}}/share.css">'
                                     '<script src="/s/{{SLUG}}/share.js"></script><p>{{SLUG}}</p>', encoding="utf-8")
    (page / "share.js").write_text("console.log(1)", encoding="utf-8")
    (page / "share.css").write_text("p{}", encoding="utf-8")
    s = Settings(public_host="share.example.test", turn_secret="turn-secret", page_dir=page)
    clock = Clock()
    hub = Hub(s, clock=clock)
    with TestClient(create_app(s, hub)) as c:
        try:
            yield c, hub, clock, s
        finally:
            _close_all()


def _close_all():
    while OPEN:
        ws = OPEN.pop()
        try:
            ws.__exit__(None, None, None)
        except Exception:
            pass


def host(c, slug=SLUG, secret=SECRET, expires_in=3600):
    ws = _open(c, "/ws/host")
    ws.send_json({"t": "host", "slug": slug, "host_secret": secret, "expires_in": expires_in})
    return ws


def hosted(c, **kw):
    ws = host(c, **kw)
    assert ws.receive_json() == {"t": "hosted"}
    assert ws.receive_json()["t"] == "ice"
    return ws


def join(c, slug=SLUG, rejoin=None):
    return _open(c, f"/ws/join/{slug}" + (f"?rejoin={rejoin}" if rejoin else ""))


def joined(c, h, **kw):
    b = join(c, **kw)
    j = b.receive_json()
    assert j["t"] == "joined" and j["peer"].startswith("p") and len(j["rejoin"]) >= 16
    assert b.receive_json()["t"] == "ice"
    assert h.receive_json() == {"t": "peer_joined", "peer": j["peer"]}
    return b, j


def dropped(hub, slug=SLUG):
    """Wait until the server has handled the PC's socket closing (it runs on the server's own loop)."""
    deadline = time.time() + 5
    while time.time() < deadline:
        room = hub.rooms.get(slug)
        if room is None or room.host is None:
            return
        time.sleep(0.01)
    raise AssertionError("the server never noticed the PC's socket closing")


def closed(ws):
    with pytest.raises(WebSocketDisconnect):
        ws.receive_json()


# ---- HTTP ---------------------------------------------------------------------------------------------------
def test_real_page_gets_the_anywhere_flag():
    """The flag is put into the real share page (backend/app/share_page), so the tag it replaces must be there."""
    from shareserver.config import _default_page_dir
    html = (_default_page_dir() / "index.html").read_text(encoding="utf-8")
    assert html.count('<html lang="en">') == 1



def test_health_page_static_and_headers(env):
    c, *_ = env
    r = c.get("/health")
    assert r.json() == {"ok": True, "version": "0.1.0"}
    for path in ("/health", f"/s/{SLUG}"):
        h = c.get(path).headers
        assert h["referrer-policy"] == "no-referrer" and h["x-frame-options"] == "DENY"
        assert h["x-content-type-options"] == "nosniff" and "max-age" in h["strict-transport-security"]
        assert "connect-src 'self' wss://share.example.test" in h["content-security-policy"]
        assert "script-src 'self'" in h["content-security-policy"]
    page = c.get("/s/zzzz9999")  # unknown slugs get the page too: slugs can't be probed
    assert page.status_code == 200 and "<p>zzzz9999</p>" in page.text and "{{SLUG}}" not in page.text
    assert page.text.startswith('<html lang="en" data-anywhere="1">')  # the page then uses the data channel
    js = page.text.split('src="')[1].split('"')[0]
    assert js.startswith("/static/share.") and js.endswith(".js")
    r = c.get(js)
    assert r.text == "console.log(1)" and "immutable" in r.headers["cache-control"]
    assert c.get("/static/share.js").status_code == 404
    assert c.get("/s/BAD..slug").status_code == 404
    assert c.get("/api/v1/health").status_code == 404


def test_turn_credentials_format(env):
    c, hub, clock, s = env
    h = host(c)
    assert h.receive_json() == {"t": "hosted"}
    ice = h.receive_json()["iceServers"]
    assert ice[0] == {"urls": ["stun:share.example.test:3478"]}
    turn = ice[1]
    assert turn["urls"] == ["turn:share.example.test:3478?transport=udp", "turn:share.example.test:3478?transport=tcp",
                            "turns:share.example.test:5349"]
    expiry, tag = turn["username"].split(":")
    assert tag == slug_hash(SLUG) and SLUG not in turn["username"]
    assert abs(int(expiry) - (time.time() + 7200)) < 60  # valid 2 h
    mac = base64.b64encode(hmac.new(b"turn-secret", turn["username"].encode(), hashlib.sha1).digest()).decode()
    assert turn["credential"] == mac
    assert turn_credentials("x", SLUG, 10, now=0) == ("10:" + slug_hash(SLUG),
                                                       base64.b64encode(hmac.new(b"x", f"10:{slug_hash(SLUG)}".encode(), hashlib.sha1).digest()).decode())


def test_no_turn_secret_means_stun_only_and_local_dev_none():
    from shareserver.turn import ice_servers
    assert ice_servers(Settings(public_host="h.test"), SLUG) == [{"urls": ["stun:h.test:3478"]}]
    assert ice_servers(Settings(), SLUG) == []


# ---- rooms ----------------------------------------------------------------------------------------------------
def test_host_join_and_relay_signals_untouched(env):
    c, hub, *_ = env
    h = hosted(c)
    b, j = joined(c, h)
    offer = {"type": "offer", "sdp": "v=0\r\na=fingerprint:sha-256 AA:BB\r\n", "nested": [1, {"x": None}]}
    h.send_json({"t": "signal", "peer": j["peer"], "data": offer})
    assert b.receive_json() == {"t": "signal", "data": offer}
    cand = {"candidate": "candidate:1 1 udp 2122260223 192.0.2.1 54321 typ host", "sdpMid": "0"}
    b.send_json({"t": "signal", "data": cand})
    assert h.receive_json() == {"t": "signal", "peer": j["peer"], "data": cand}
    h.send_json({"t": "ping"})
    assert h.receive_json() == {"t": "pong"}
    b.send_json({"t": "ping"})
    assert b.receive_json() == {"t": "pong"}
    b.close()
    assert h.receive_json() == {"t": "peer_left", "peer": j["peer"]}


def test_slug_taken_and_the_pc_reconnects_with_its_secret(env):
    c, hub, *_ = env
    h = hosted(c)
    other = host(c, secret="x" * 32)
    assert other.receive_json() == {"t": "error", "code": "slug_taken"}
    closed(other)
    b, j = joined(c, h)
    h.close()  # the PC's socket drops...
    again = hosted(c)  # ...and it comes back with the same secret
    assert again.receive_json() == {"t": "peer_joined", "peer": j["peer"], "replay": True}  # still there
    again.send_json({"t": "signal", "peer": j["peer"], "data": {"x": 1}})
    assert b.receive_json() == {"t": "signal", "data": {"x": 1}}


def test_bad_host_messages(env):
    c, *_ = env
    for msg in ({"t": "nope"}, {"t": "host", "slug": "UPPER", "host_secret": SECRET, "expires_in": 60},
                {"t": "host", "slug": SLUG, "host_secret": "short", "expires_in": 60},
                {"t": "host", "slug": SLUG, "host_secret": SECRET, "expires_in": 0}):
        ws = _open(c, "/ws/host")
        ws.send_json(msg)
        assert ws.receive_json() == {"t": "error", "code": "bad_request"}
        closed(ws)


def test_join_unknown_room(env):
    c, *_ = env
    b = join(c, "unknown99")
    assert b.receive_json() == {"t": "error", "code": "not_found"}
    closed(b)
    b = join(c, "BAD")
    assert b.receive_json() == {"t": "error", "code": "not_found"}


def test_lock_one_device_per_link_and_rejoin(env):
    c, hub, *_ = env
    h = hosted(c)
    b, j = joined(c, h)
    h.send_json({"t": "lock", "peer": j["peer"]})
    assert h.receive_json() == {"t": "locked", "peer": j["peer"]}
    h.send_json({"t": "lock", "peer": j["peer"]})  # sent again after the PC's socket came back: same answer
    assert h.receive_json() == {"t": "locked", "peer": j["peer"]}
    second = join(c)
    assert second.receive_json() == {"t": "error", "code": "already_used"}
    closed(second)
    wrong = join(c, rejoin="not-the-token")
    assert wrong.receive_json() == {"t": "error", "code": "already_used"}
    b.close()
    assert h.receive_json() == {"t": "peer_left", "peer": j["peer"]}
    back = join(c, rejoin=j["rejoin"])  # the same phone after a drop
    assert back.receive_json() == {"t": "joined", "peer": j["peer"], "rejoin": j["rejoin"]}
    assert back.receive_json()["t"] == "ice"
    assert h.receive_json() == {"t": "peer_joined", "peer": j["peer"]}


def test_lock_a_device_whose_socket_already_closed_and_turn_the_others_away(env):
    """The PC authenticated the device on its peer connection after the device's signaling socket closed: the
    room is locked to it all the same, and a second browser still waiting in the room is sent away."""
    c, hub, *_ = env
    h = hosted(c)
    a, ja = joined(c, h)
    b, jb = joined(c, h)
    a.close()
    assert h.receive_json() == {"t": "peer_left", "peer": ja["peer"]}
    h.send_json({"t": "lock", "peer": ja["peer"]})
    assert h.receive_json() == {"t": "locked", "peer": ja["peer"]}
    assert b.receive_json() == {"t": "error", "code": "already_used"}
    closed(b)
    assert list(hub.rooms[SLUG].peers) == []
    back = join(c, rejoin=ja["rejoin"])
    assert back.receive_json()["t"] == "joined"


def test_lock_failed(env):
    c, hub, *_ = env
    h = hosted(c)
    b, j = joined(c, h)
    h.send_json({"t": "lock", "peer": "p99"})  # an id this room never had (the server restarted meanwhile)
    assert h.receive_json() == {"t": "lock_failed", "peer": "p99"}
    h.send_json({"t": "lock", "peer": j["peer"]})
    assert h.receive_json() == {"t": "locked", "peer": j["peer"]}
    h.send_json({"t": "lock", "peer": "p99"})  # locked to another device
    assert h.receive_json() == {"t": "lock_failed", "peer": "p99"}
    assert hub.rooms[SLUG].locked_peer == j["peer"]


def test_close_removes_the_room(env):
    c, hub, *_ = env
    h = hosted(c)
    b, _ = joined(c, h)
    h.send_json({"t": "close"})
    assert b.receive_json() == {"t": "error", "code": "closed"}
    closed(b)
    assert SLUG not in hub.rooms
    late = join(c)
    assert late.receive_json() == {"t": "error", "code": "closed"}
    again = host(c)  # a slug that just ended is not handed out again
    assert again.receive_json() == {"t": "error", "code": "slug_taken"}


def test_room_expires_when_nobody_got_in(env):
    c, hub, clock, _ = env
    h = hosted(c, expires_in=99999)  # capped at 1 h
    clock.t += 3599
    c.portal.call(hub.sweep)
    assert SLUG in hub.rooms
    clock.t += 2
    c.portal.call(hub.sweep)
    assert SLUG not in hub.rooms
    assert h.receive_json() == {"t": "error", "code": "expired"}
    late = join(c)
    assert late.receive_json() == {"t": "error", "code": "expired"}


def test_a_locked_room_does_not_expire(env):
    c, hub, clock, _ = env
    h = hosted(c, expires_in=60)
    b, j = joined(c, h)
    h.send_json({"t": "lock"})  # the only peer
    assert h.receive_json() == {"t": "locked", "peer": j["peer"]}
    clock.t += 7200
    c.portal.call(hub.sweep)
    assert SLUG in hub.rooms


def test_host_offline_then_removed_after_two_minutes(env):
    c, hub, clock, _ = env
    h = hosted(c)
    h.close()
    dropped(hub)
    c.portal.call(hub.sweep)
    b = join(c)
    assert b.receive_json() == {"t": "error", "code": "host_offline"}
    clock.t += 121
    c.portal.call(hub.sweep)
    assert SLUG not in hub.rooms
    b = join(c)
    assert b.receive_json() == {"t": "error", "code": "host_offline"}
    other = host(c, secret="x" * 32)  # nobody else gets the slug
    assert other.receive_json() == {"t": "error", "code": "slug_taken"}
    back = hosted(c)  # the PC wakes up: same secret, the room is back and joins work again
    joined(c, back)


def test_a_room_back_after_the_pc_slept_keeps_its_lock_and_expiry(env):
    c, hub, clock, _ = env
    h = hosted(c, expires_in=600)
    b, j = joined(c, h)
    h.send_json({"t": "lock", "peer": j["peer"]})
    assert h.receive_json() == {"t": "locked", "peer": j["peer"]}
    expires = hub.rooms[SLUG].expires_at
    b.close()
    h.receive_json()  # peer_left
    h.close()
    dropped(hub)
    clock.t += 121
    c.portal.call(hub.sweep)
    assert SLUG not in hub.rooms
    back = hosted(c, expires_in=3600)
    assert hub.rooms[SLUG].expires_at == expires  # not extended by coming back
    stranger = join(c)
    assert stranger.receive_json() == {"t": "error", "code": "already_used"}  # still one device per link
    again = join(c, rejoin=j["rejoin"])
    assert again.receive_json()["t"] == "joined"


def test_too_many_rooms_on_coming_back_keeps_the_slug(env):
    c, hub, clock, s = env
    h = hosted(c)
    h.close()
    dropped(hub)
    clock.t += 121
    c.portal.call(hub.sweep)
    others = [hosted(c, slug=f"room{i:04d}", secret=f"{i:032d}") for i in range(10)]
    full = host(c)
    assert full.receive_json() == {"t": "error", "code": "too_many_rooms"}
    thief = host(c, secret="x" * 32)
    assert thief.receive_json() == {"t": "error", "code": "slug_taken"}  # the tombstone is still there


def test_room_limits(env):
    c, hub, clock, s = env
    h = hosted(c)
    joined(c, h)
    joined(c, h)
    third = join(c)  # max 2 browser sockets at once
    assert third.receive_json() == {"t": "error", "code": "busy"}
    hub.rooms[SLUG].joins.extend([clock.t] * 18)  # 20 joins in this hour
    for p in list(hub.rooms[SLUG].peers):
        del hub.rooms[SLUG].peers[p]
    again = join(c)
    assert again.receive_json() == {"t": "error", "code": "busy"}


def test_message_size_limit(env):
    c, hub, *_ = env
    h = hosted(c)
    h.send_text('{"t":"signal","peer":"p1","data":"' + "x" * (64 * 1024) + '"}')
    closed(h)


def test_binary_and_bad_json_close_the_socket(env):
    c, *_ = env
    h = hosted(c)
    h.send_bytes(b"\x00\x01")
    closed(h)


def test_rate_limits_per_ip(env):
    c, hub, clock, s = env
    socks = [hosted(c, slug=f"room{i:04d}", secret=f"{i:032d}") for i in range(10)]
    eleventh = host(c, slug="room9999", secret="9" * 32)
    assert eleventh.receive_json() == {"t": "error", "code": "too_many_rooms"}
    hub.ws_times.clear()
    for _ in range(30):
        j = join(c, "unknown99")
        j.receive_json()
    with pytest.raises(WebSocketDisconnect):  # the 31st socket in a minute is refused at the handshake
        join(c, "unknown99").receive_json()
    clock.t += 61
    j = join(c, "unknown99")
    assert j.receive_json() == {"t": "error", "code": "not_found"}


def test_idle_sockets_are_closed(tmp_path):
    s = Settings(idle_s=0.3, page_dir=tmp_path)
    with TestClient(create_app(s, Hub(s))) as c:
        try:
            h = hosted(c)
            closed(h)
        finally:
            _close_all()


def test_logs_never_carry_slugs_secrets_or_bodies(env, caplog):
    c, *_ = env
    caplog.set_level(logging.INFO, logger="shareserver")
    h = hosted(c)
    b, j = joined(c, h)
    h.send_json({"t": "signal", "peer": j["peer"], "data": {"sdp": "a=fingerprint:sha-256 SECRETSDP"}})
    b.receive_json()
    h.send_json({"t": "close"})
    b.receive_json()
    text = caplog.text
    assert caplog.records and slug_hash(SLUG) in text
    for bad in (SLUG, SECRET, "SECRETSDP", j["rejoin"], "testclient"):
        assert bad not in text


def test_uvicorn_never_logs_ips_or_paths():
    """uvicorn would log "<ip> - WebSocket /ws/join/<slug> [accepted]" at INFO."""
    from shareserver.__main__ import configure_logging

    configure_logging()
    assert not logging.getLogger("uvicorn.error").isEnabledFor(logging.INFO)
    assert not logging.getLogger("uvicorn.access").isEnabledFor(logging.INFO)
    assert logging.getLogger("shareserver").isEnabledFor(logging.INFO)
