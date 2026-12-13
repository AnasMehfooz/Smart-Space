"""LAN share server (BE-70 M3): unlocking with code or QR key, lock after 5, expiry, cookies, 404s, the server's
lifecycle (only listening while a share is open)."""

import re
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services import share as share_mod
from app.share_server import device_label
from tests.conftest import auth
from tests.share_utils import add_file_rows, names, record_events, wait_event

LAN_HOST = "192.168.1.24"
PIXEL_UA = "Mozilla/5.0 (Linux; Android 14; Pixel 8 Build/AP2A.240805.005) AppleWebKit/537.36 Chrome/131.0 Mobile"


@pytest.fixture
def srv(config, tmp_path, monkeypatch):
    monkeypatch.setattr(share_mod, "lan_addresses", lambda: ([LAN_HOST], LAN_HOST))
    root = tmp_path / "ws"
    root.mkdir()
    with TestClient(create_app(config)) as c:
        auth(c)
        assert c.put("/api/v1/workspace", json={"root_path": str(root)}).status_code == 200
        ctx = c.app.state.ctx
        ctx.share.wrong_code_delay = 0
        ids = add_file_rows(ctx, root, {"Report.pdf": bytes(range(256)) * 4000, "b.txt": b"hello"})
        events = record_events(ctx, monkeypatch)

        def new_session(direction="send", file_ids=None):
            body = {"direction": direction}
            if direction == "send":
                body["file_ids"] = file_ids or [ids["Report.pdf"]]
            r = c.post("/api/v1/share/sessions", json=body)
            assert r.status_code == 201, r.text
            s = r.json()
            slug = s["url"].rsplit("/", 1)[-1]
            return s, slug

        def device(ua=PIXEL_UA):
            return TestClient(ctx.share.app, base_url=f"http://{LAN_HOST}:8731", headers={"User-Agent": ua})

        yield c, ctx, ids, events, new_session, device


def test_wrong_code_five_times_locks(srv):
    c, ctx, _, events, new_session, device = srv
    s, slug = new_session()
    d = device()
    wrong = "000000" if s["code"] != "000000" else "111111"
    for left in (4, 3, 2, 1):
        r = d.post(f"/s/{slug}/auth", json={"code": wrong})
        assert r.status_code == 401 and r.json()["error"]["code"] == "WRONG_CODE"
        assert r.json()["error"]["details"]["attempts_left"] == left
    r = d.post(f"/s/{slug}/auth", json={"code": wrong})
    assert r.status_code == 423 and r.json()["error"]["code"] == "SHARE_LOCKED"
    assert ("code_locked", {"session_id": s["id"]}) in events
    assert d.post(f"/s/{slug}/auth", json={"code": s["code"]}).status_code == 423  # even the right code now
    assert d.get(f"/s/{slug}/state").status_code == 423
    assert d.get(f"/s/{slug}").status_code == 423  # the page loads and shows "Too many wrong codes"
    assert c.get(f"/api/v1/share/sessions/{s['id']}").json()["status"] == "locked"


def test_right_code_cookie_and_approval(srv):
    c, ctx, ids, events, new_session, device = srv
    s, slug = new_session()
    d = device()
    page = d.get(f"/s/{slug}")
    assert page.status_code == 200 and f'/s/{slug}/share.js' in page.text
    assert d.get(f"/s/{slug}/state").status_code == 403  # no cookie yet
    r = d.post(f"/s/{slug}/auth", json={"code": f"{s['code'][:3]} {s['code'][3:]}"})
    assert r.status_code == 200, r.text
    assert r.json() == {"peer_status": "waiting_approval", "pc_name": ctx.share.pc_name, "direction": "send"}
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("ss_peer=") and "HttpOnly" in cookie and "SameSite=strict" in cookie.replace("Strict", "strict")
    assert f"Path=/s/{slug}" in cookie
    joined = wait_event(events, "peer_joined")
    assert joined["session_id"] == s["id"] and joined["peer"]["label"] == "Pixel 8"
    assert joined["peer"]["status"] == "waiting_approval" and joined["peer"]["connection"] == "lan"
    st = d.get(f"/s/{slug}/state").json()
    assert st["peer_status"] == "waiting_approval" and "files" not in st  # no names before Allow
    assert d.post(f"/s/{slug}/auth", json={}).json()["peer_status"] == "waiting_approval"  # reload: same device
    session = c.get(f"/api/v1/share/sessions/{s['id']}").json()
    assert session["status"] == "connected" and session["peers"][0]["label"] == "Pixel 8"
    assert c.post(f"/api/v1/share/sessions/{s['id']}/peers/{joined['peer']['id']}/allow").status_code == 204
    st = d.get(f"/s/{slug}/state").json()
    assert st["peer_status"] == "allowed"
    assert st["files"] == [{"index": 0, "name": "Report.pdf", "size_bytes": 1024000}]
    # one device per share: a second device can't get in, even with the right code
    other = device("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)")
    r = other.post(f"/s/{slug}/auth", json={"code": s["code"]})
    assert r.status_code == 403 and r.json()["error"]["code"] == "SHARE_ALREADY_USED"


def test_qr_key_unlocks_and_deny(srv):
    c, ctx, _, events, new_session, device = srv
    s, slug = new_session("receive")
    key = s["qr_url"].split("#k=", 1)[1]
    d = device()
    assert d.post(f"/s/{slug}/auth", json={"key": key + "x"}).status_code == 401
    r = d.post(f"/s/{slug}/auth", json={"key": key})
    assert r.status_code == 200 and r.json()["direction"] == "receive"
    pid = wait_event(events, "peer_joined")["peer"]["id"]
    assert c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/deny").status_code == 204
    assert d.get(f"/s/{slug}/state").json()["peer_status"] == "denied"  # "The PC said no."


def test_expired_link_is_410(srv):
    c, ctx, _, _, new_session, device = srv
    s, slug = new_session()
    ctx.share.get(s["id"]).expires_at = time.time() - 1
    d = device()
    r = d.post(f"/s/{slug}/auth", json={"code": s["code"]})
    assert r.status_code == 410 and r.json()["error"]["code"] == "SHARE_EXPIRED"
    assert d.get(f"/s/{slug}").status_code == 410
    r = c.get(f"/api/v1/share/sessions/{s['id']}")
    assert r.status_code == 410 and r.json()["error"]["code"] == "SHARE_EXPIRED"


def test_unknown_closed_and_api_paths_are_404(srv):
    c, ctx, _, _, new_session, device = srv
    s, slug = new_session()
    d = device()
    for path in ("/s/zzzz", "/s/zzzz/state", "/api/v1/health", "/api/v1/share/network", "/api/v1/settings", "/",
                 "/docs", "/openapi.json", "/s/zzzz/share.js"):
        assert d.get(path).status_code == 404, path
    assert d.post("/s/zzzz/auth", json={"code": "123456"}).status_code == 404
    other_slug_session, other = new_session()  # keeps the server running after the first one is closed
    assert c.delete(f"/api/v1/share/sessions/{s['id']}").status_code == 204
    assert d.get(f"/s/{slug}").status_code == 404 and d.get(f"/s/{slug}/state").status_code == 404
    assert d.get(f"/s/{other}").status_code == 200


def test_security_headers_and_host_check(srv):
    c, ctx, _, _, new_session, device = srv
    _, slug = new_session()
    d = device()
    r = d.get(f"/s/{slug}")
    assert r.headers["cache-control"] == "no-store" and r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer" and r.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert "access-control-allow-origin" not in r.headers
    assert d.get(f"/s/{slug}/share.js").headers["content-type"].startswith("text/javascript")
    rebinding = TestClient(ctx.share.app, base_url="http://evil.example:8731")
    assert rebinding.get(f"/s/{slug}").status_code == 404
    assert device().get(f"/s/{slug}/auth").status_code == 405


def test_auth_body_rules(srv):
    c, ctx, _, _, new_session, device = srv
    s, slug = new_session()
    d = device()
    r = d.post(f"/s/{slug}/auth", content=f'{{"code":"{s["code"]}"}}', headers={"Content-Type": "text/plain"})
    assert r.status_code == 415  # no simple cross-site posts
    r = d.post(f"/s/{slug}/auth", content=b'{"code":"' + b"1" * 5000 + b'"}', headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    assert d.post(f"/s/{slug}/auth", json={"code": 123456}).status_code == 422
    assert d.post(f"/s/{slug}/auth", json=[1, 2]).status_code == 422


def test_wrong_code_delay_per_ip(srv):
    c, ctx, _, _, new_session, device = srv
    s, slug = new_session()
    ctx.share.wrong_code_delay = 0.4
    d = device()
    wrong = "000000" if s["code"] != "000000" else "111111"
    t0 = time.perf_counter()
    d.post(f"/s/{slug}/auth", json={"code": wrong})
    d.post(f"/s/{slug}/auth", json={"code": wrong})
    assert time.perf_counter() - t0 >= 0.8


def test_server_listens_only_while_a_share_is_open(srv):
    c, ctx, _, _, new_session, _ = srv
    assert not ctx.share.server_running
    s1, slug1 = new_session()
    s2, slug2 = new_session("receive")
    port = ctx.share.server_port
    assert ctx.share.server_running and port and s1["url"] == f"http://{LAN_HOST}:{port}/s/{slug1}"
    assert c.get("/api/v1/share/network").json()["port"] == port
    url = f"http://127.0.0.1:{port}"
    assert httpx.get(f"{url}/s/{slug1}", timeout=5).status_code == 200  # a real socket
    assert httpx.get(f"{url}/api/v1/health", timeout=5).status_code == 404
    assert c.delete(f"/api/v1/share/sessions/{s1['id']}").status_code == 204
    assert ctx.share.server_running  # s2 still open
    assert c.delete(f"/api/v1/share/sessions/{s2['id']}").status_code == 204
    assert not ctx.share.server_running and ctx.share.server_port is None
    with pytest.raises((httpx.ConnectError, httpx.ConnectTimeout)):  # Windows: a refused localhost port times out
        httpx.get(f"{url}/s/{slug1}", timeout=2)
    s3, slug3 = new_session()
    assert ctx.share.server_running
    assert httpx.get(f"http://127.0.0.1:{ctx.share.server_port}/s/{slug3}", timeout=5).status_code == 200


def test_server_stops_when_the_last_session_expires(srv):
    c, ctx, _, events, new_session, _ = srv
    s, _ = new_session()
    ctx.share.get(s["id"]).expires_at = time.time() - 1
    deadline = time.time() + 10
    while ctx.share.server_running and time.time() < deadline:
        time.sleep(0.1)
    assert not ctx.share.server_running
    assert "session_expired" in names(events)


@pytest.mark.parametrize("ua,label", [
    (PIXEL_UA, "Pixel 8"),
    ("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36", "Android phone"),
    ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15", "iPhone"),
    ("Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X)", "iPad"),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0", "Windows PC"),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)", "Mac"),
    ("Mozilla/5.0 (Linux; Android 14; SM-S921B) AppleWebKit/537.36", "SM-S921B"),
    ("", "Browser"),
    (None, "Browser"),
])
def test_device_label(ua, label):
    assert device_label(ua) == label


def test_page_works_under_its_csp():
    """The CSP is script-src/style-src 'self': no inline scripts, styles, handlers or remote URLs in the page."""
    from app.config import app_dir

    page = app_dir() / "share_page"
    html = (page / "index.html").read_text(encoding="utf-8")
    assert re.search(r"<script(?![^>]*\bsrc=)", html) is None
    assert "<style" not in html and " style=" not in html
    assert re.search(r"\son[a-z]+=", html) is None
    assert "http://" not in html and "https://" not in html
    js = (page / "share.js").read_text(encoding="utf-8")
    assert "innerHTML" not in js and "eval(" not in js and "fetch(\"http" not in js
    assert "{{SLUG}}" in html


def test_pyinstaller_ships_the_page():
    from app.config import app_dir

    spec = (app_dir().parent / "smartspace-backend.spec").read_text(encoding="utf-8")
    assert '("app/share_page", "app/share_page")' in spec


def test_idle_connections_are_dropped_and_capped_per_ip(srv, monkeypatch):
    """Slowloris: a connection that never sends a request is closed; one IP can't hold every slot."""
    import socket

    from app import share_server

    monkeypatch.setattr(share_server, "FIRST_REQUEST_TIMEOUT_S", 0.5)
    c, ctx, _, _, new_session, _ = srv
    _, slug = new_session()
    port = ctx.share.server_port
    idle = socket.create_connection(("127.0.0.1", port), timeout=5)
    idle.sendall(b"GET /s/" + slug.encode() + b" HTTP/1.1\r\nHost: 127.0.0.1\r\n")  # never finishes the head
    idle.settimeout(5)
    assert idle.recv(10) == b""  # closed by the server after the deadline
    idle.close()
    monkeypatch.setattr(share_server, "MAX_CONNECTIONS_PER_IP", 3)
    monkeypatch.setattr(share_server, "FIRST_REQUEST_TIMEOUT_S", 30)
    socks = [socket.create_connection(("127.0.0.1", port), timeout=5) for _ in range(4)]
    socks[3].settimeout(5)
    assert socks[3].recv(10) == b""  # the 4th from this IP is closed at once
    for sk in socks:
        sk.close()
    time.sleep(0.3)
    assert httpx.get(f"http://127.0.0.1:{port}/s/{slug}", timeout=5).status_code == 200


def test_open_pages_learn_the_share_was_stopped(srv):
    """After the last share ends the server stays up briefly, answering only that the link is over, so a phone's
    page shows "Sharing was stopped" instead of "Connection lost"; then the port closes."""
    c, ctx, _, _, new_session, _ = srv
    ctx.cfg.share_stop_grace_s = 1.5
    s, slug = new_session()
    url = f"http://127.0.0.1:{ctx.share.server_port}"
    assert c.delete(f"/api/v1/share/sessions/{s['id']}").status_code == 204
    assert ctx.share.server_running
    assert httpx.get(f"{url}/s/{slug}/state", timeout=5).status_code == 404  # the page ends as "stopped"
    s2, slug2 = new_session()  # a new share during the grace keeps the server
    time.sleep(2)
    assert ctx.share.server_running
    assert httpx.get(f"{url}/s/{slug2}", timeout=5).status_code == 200
    assert c.delete(f"/api/v1/share/sessions/{s2['id']}").status_code == 204
    deadline = time.time() + 10
    while ctx.share.server_running and time.time() < deadline:
        time.sleep(0.1)
    assert not ctx.share.server_running
    closed = False
    while not closed and time.time() < deadline:  # the stop is under way; wait for the port to refuse
        try:
            httpx.get(f"{url}/s/{slug2}", timeout=2)
            time.sleep(0.2)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            closed = True
        except httpx.RemoteProtocolError:
            time.sleep(0.2)
    assert closed


def test_the_stop_grace_counts_from_the_last_share(srv):
    c, ctx, _, _, new_session, _ = srv
    ctx.cfg.share_stop_grace_s = 3.0
    s, _ = new_session()
    assert c.delete(f"/api/v1/share/sessions/{s['id']}").status_code == 204
    time.sleep(1.0)
    s2, _ = new_session()  # opened during the first share's grace
    time.sleep(1.7)
    assert c.delete(f"/api/v1/share/sessions/{s2['id']}").status_code == 204
    closed = time.time()
    while ctx.share.server_running and time.time() - closed < 10:
        time.sleep(0.05)
    assert not ctx.share.server_running and time.time() - closed >= 2.5  # the full grace after the second one
