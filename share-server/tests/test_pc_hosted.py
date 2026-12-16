"""The free setup: the PC runs this server itself behind a Cloudflare quick tunnel (no paid VPS).

Only the PC may open rooms (host token), the client IP comes from CF-Connecting-IP, STUN is Cloudflare's and only
for internet rooms (same-network rooms get no ICE servers at all), and the page uses the encrypted script."""
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from shareserver.app import client_ip, create_app
from shareserver.config import Settings
from shareserver.hub import Hub

SLUG = "k4f9p2xq"
SECRET = "h" * 32
TOKEN = "t" * 43
STUN = ["stun:stun.cloudflare.com:3478"]


@pytest.fixture
def client(tmp_path):
    page = tmp_path / "page"
    page.mkdir()
    (page / "index.html").write_text('<link rel="stylesheet" href="/s/{{SLUG}}/share.css">'
                                     '<script src="/s/{{SLUG}}/share.js"></script>', encoding="utf-8")
    (page / "share.js").write_text("plain()", encoding="utf-8")
    (page / "rtc.js").write_text("rtc()", encoding="utf-8")
    (page / "share.css").write_text("p{}", encoding="utf-8")
    s = Settings(page_dir=page, trust_cf=True, stun_urls=STUN, host_token=TOKEN, room_ttl_max_s=86400)
    with TestClient(create_app(s, Hub(s))) as c:
        yield c, s


def host(c, network=None, token=TOKEN):
    headers = {"x-ss-host-token": token} if token is not None else {}
    ws = c.websocket_connect("/ws/host", headers=headers)
    sess = ws.__enter__()
    msg = {"t": "host", "slug": SLUG, "host_secret": SECRET, "expires_in": 86400}
    if network:
        msg["network"] = network
    sess.send_json(msg)
    return ws, sess


@pytest.mark.parametrize("token", [None, "wrong", ""])
def test_only_the_pc_with_the_token_may_host(client, token):
    c, _ = client
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/ws/host", headers={"x-ss-host-token": token} if token is not None else {}) as ws:
            ws.receive_json()


def test_internet_room_gets_cloudflare_stun_only(client):
    c, _ = client
    ws, h = host(c)
    try:
        assert h.receive_json() == {"t": "hosted"}
        assert h.receive_json() == {"t": "ice", "iceServers": [{"urls": STUN}]}
        with c.websocket_connect(f"/ws/join/{SLUG}") as b:
            assert b.receive_json()["t"] == "joined"
            assert b.receive_json() == {"t": "ice", "iceServers": [{"urls": STUN}]}
    finally:
        ws.__exit__(None, None, None)


def test_same_network_room_gets_no_ice_servers(client):
    c, _ = client
    ws, h = host(c, network="local")
    try:
        assert h.receive_json() == {"t": "hosted"}
        assert h.receive_json() == {"t": "ice", "iceServers": []}
        with c.websocket_connect(f"/ws/join/{SLUG}") as b:
            assert b.receive_json()["t"] == "joined"
            assert b.receive_json() == {"t": "ice", "iceServers": []}
    finally:
        ws.__exit__(None, None, None)


def test_page_uses_the_encrypted_script(client):
    c, _ = client
    html = c.get(f"/s/{SLUG}").text
    assert "/static/rtc." in html and "share.js" not in html
    js = html.split('<script src="')[1].split('"')[0]
    assert c.get(js).text == "rtc()"


def test_csp_follows_the_tunnel_name_set_after_start(client):
    c, s = client
    assert "wss://" not in c.get("/health").headers["content-security-policy"]
    s.public_host = "quiet-river-123.trycloudflare.com"
    assert "wss://quiet-river-123.trycloudflare.com" in c.get("/health").headers["content-security-policy"]


def test_client_ip_from_cloudflare_only_when_trusted():
    class Client:
        host = "127.0.0.1"

    assert client_ip(Settings(trust_cf=True), Client, {"cf-connecting-ip": "203.0.113.9"}) == "203.0.113.9"
    assert client_ip(Settings(), Client, {"cf-connecting-ip": "203.0.113.9"}) == "127.0.0.1"


def test_a_device_on_the_wifi_cannot_claim_another_address():
    """Same Wi-Fi devices connect directly (not through cloudflared on 127.0.0.1): their CF header is ignored."""
    class WifiClient:
        host = "192.168.0.42"

    assert client_ip(Settings(trust_cf=True), WifiClient, {"cf-connecting-ip": "203.0.113.9"}) == "192.168.0.42"


def test_csp_allows_the_wifi_origin_while_same_wifi_shares_are_open(tmp_path):
    s = Settings(page_dir=tmp_path)
    c = TestClient(create_app(s, Hub(s)))
    assert "ws://" not in c.get("/health").headers["content-security-policy"]
    s.lan_origins = ["192.168.0.95:51000"]
    assert "ws://192.168.0.95:51000" in c.get("/health").headers["content-security-policy"]
