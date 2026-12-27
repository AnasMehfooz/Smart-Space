"""The free sharing setup: this PC runs the connection server itself behind a Cloudflare quick tunnel while a share
is open (no paid server). cloudflared is replaced by tests/fake_cloudflared.py; nothing reaches the internet.

Also: sharing is off until the user turns it on (GDPR notice), a held share lives only while the app keeps it,
and a same-network share gets no STUN servers."""

import asyncio
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services import share_tunnel
from tests.conftest import auth, make_config, wait_for
from tests.share_anywhere_utils import Browser
from tests.share_utils import add_file_rows, names, record_events

FAKE = Path(__file__).with_name("fake_cloudflared.py")
PUBLIC = "https://test-quiet-river-0042.trycloudflare.com"


@pytest.fixture
def pc_mode(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    cfg.signal_url = ""          # the free setup
    cfg.share_page_url = ""
    monkeypatch.setattr(share_tunnel, "find_cloudflared", lambda cfg: Path(sys.executable))
    monkeypatch.setattr(share_tunnel.PcServer, "command", lambda self, exe: [sys.executable, str(FAKE)])

    async def resolves(self, host):
        return True  # the fake address isn't real; publishing it is Cloudflare's part

    monkeypatch.setattr(share_tunnel.PcServer, "_resolves", resolves)
    monkeypatch.setattr(share_tunnel, "STOP_GRACE_S", 0.2)
    monkeypatch.setattr(share_tunnel, "lan_host", lambda: "127.0.0.1")  # the "Wi-Fi address" in tests
    root = tmp_path / "ws"
    root.mkdir()
    with TestClient(create_app(cfg)) as c:
        auth(c)
        assert c.put("/api/v1/workspace", json={"root_path": str(root)}).status_code == 200
        ctx = c.app.state.ctx
        ids = add_file_rows(ctx, root, {"Report.pdf": b"%PDF" * 1000})
        events = record_events(ctx, monkeypatch)
        yield c, ctx, ids, events


def turn_on(c):
    r = c.put("/api/v1/settings", json={"sharing_enabled": True})
    assert r.status_code == 200 and r.json()["sharing_enabled"] is True


def new(c, ids, network="internet", hold=True, direction="send"):
    body = {"direction": direction, "network": network, "hold": hold}
    if direction == "send":
        body["file_ids"] = [ids["Report.pdf"]]
    r = c.post("/api/v1/share/sessions", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def test_sharing_is_off_until_the_user_turns_it_on(pc_mode):
    c, ctx, ids, _ = pc_mode
    assert c.get("/api/v1/settings").json()["sharing_enabled"] is False
    r = c.post("/api/v1/share/sessions", json={"direction": "receive"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "SHARING_OFF"
    assert ctx.share.anywhere.pc.port is None  # nothing was started
    turn_on(c)
    s = new(c, ids)
    sess = ctx.share.get(s["id"])
    assert s["url"] == f"{PUBLIC}/s/{sess.slug}#k={sess.key}"
    assert s["network"] == "internet" and s["hold"] is True
    assert wait_for(lambda: ctx.share.anywhere.pc.ready, 5)
    assert c.get(f"/api/v1/share/sessions/{s['id']}").json()["link_ready"] is True


def test_network_status_in_the_free_setup(pc_mode, monkeypatch):
    c, *_ = pc_mode
    assert c.get("/api/v1/share/network").json()["anywhere"] == {"available": True, "reason": None}
    monkeypatch.setattr(share_tunnel, "find_cloudflared", lambda cfg: None)
    assert c.get("/api/v1/share/network").json()["anywhere"] == {"available": False, "reason": "not_installed"}


def test_the_whole_way_through_the_pc_server(pc_mode):
    """A device joins the PC's own room server, authenticates with the key from the link inside the encrypted
    channel, and the PC user is asked. The server sits on 127.0.0.1 and needs the host token to open rooms."""
    c, ctx, ids, events = pc_mode
    turn_on(c)
    s = new(c, ids, network="internet")
    sess = ctx.share.get(s["id"])
    pc = ctx.share.anywhere.pc
    assert pc.port and pc.signal_url.startswith("ws://127.0.0.1:")
    assert pc.settings.public_host == PUBLIC.split("://")[1]

    async def device():
        b = Browser(pc.signal_url, sess.slug)
        first = await b.join()
        assert first["t"] == "joined"
        await asyncio.wait_for(b.opened.wait(), 20)
        reply = await b.auth(sess.key)
        assert reply["t"] == "auth_ok" and b.pc_mac_ok(sess.key, reply)
        await b.close()

    asyncio.run(device())
    assert wait_for(lambda: "peer_joined" in names(events), 10)


def test_same_network_rooms_get_no_stun_and_internet_rooms_get_cloudflare_only(pc_mode):
    c, ctx, ids, _ = pc_mode
    turn_on(c)
    local = ctx.share.get(new(c, ids, network="local")["id"])
    internet = ctx.share.get(new(c, ids, network="internet")["id"])
    pc = ctx.share.anywhere.pc
    assert wait_for(lambda: ctx.share.anywhere.hosts[local.id].ice == [], 5)
    assert wait_for(lambda: ctx.share.anywhere.hosts[internet.id].ice == [{"urls": share_tunnel.STUN_URLS}], 5)
    assert all("google" not in u for u in share_tunnel.STUN_URLS)
    assert pc.running


def test_a_held_share_lives_while_the_app_keeps_it(pc_mode):
    c, ctx, ids, events = pc_mode
    turn_on(c)
    s = new(c, ids)
    sess = ctx.share.get(s["id"])
    assert sess.expires_at - time.time() < 100  # no 10-minute or 1-hour link time
    ctx.share.sweep(now=time.time() + 60)
    assert sess.is_open
    assert c.post(f"/api/v1/share/sessions/{s['id']}/keepalive").status_code == 204
    ctx.share.sweep(now=time.time() + 60)
    assert sess.is_open  # kept
    ctx.share.sweep(now=time.time() + 200)  # the app stopped sending keepalives (closed or crashed)
    assert not sess.is_open and sess.status == "expired"
    assert wait_for(lambda: "session_expired" in names(events), 5)


def off(c):
    assert c.put("/api/v1/settings", json={"sharing_enabled": False}).status_code == 200


def test_the_tunnel_runs_while_sharing_is_on_one_address_for_all_shares(pc_mode):
    c, ctx, ids, _ = pc_mode
    pc = ctx.share.anywhere.pc
    turn_on(c)
    assert wait_for(lambda: pc.tunnel_up, 10)  # started with sharing, before any share
    proc = pc._proc
    a, b = new(c, ids), new(c, ids)
    assert a["url"].split("/s/")[0] == b["url"].split("/s/")[0] == PUBLIC  # the same address ...
    assert a["url"] != b["url"]                                              # ... each share its own code and key
    assert pc._proc is proc
    for s in (a, b):
        assert c.delete(f"/api/v1/share/sessions/{s['id']}").status_code == 204
    time.sleep(0.6)
    assert pc.tunnel_up and pc._proc is proc  # no share open, still there for the next one
    off(c)
    assert wait_for(lambda: proc.poll() is not None and pc.port is None, 10)


def test_shares_end_when_the_tunnel_dies(pc_mode):
    c, ctx, ids, events = pc_mode
    turn_on(c)
    s = new(c, ids)
    sess = ctx.share.get(s["id"])
    ctx.share.anywhere.pc._proc.kill()  # cloudflared crashed: the address is gone for good
    assert wait_for(lambda: not sess.is_open, 10)
    assert wait_for(lambda: "session_expired" in names(events), 5)


def test_the_link_is_shown_only_once_its_address_resolves(pc_mode, monkeypatch):
    c, ctx, ids, events = pc_mode
    state = {"dns": False}

    async def resolves(self, host):
        return state["dns"]

    monkeypatch.setattr(share_tunnel.PcServer, "_resolves", resolves)
    monkeypatch.setattr(share_tunnel, "DNS_POLL_S", 0.1)
    turn_on(c)
    s = new(c, ids)
    assert s["link_ready"] is False  # the share is open (room hosted), the link isn't shown yet
    time.sleep(0.5)
    assert "link_ready" not in names(events)
    state["dns"] = True
    assert wait_for(lambda: "link_ready" in names(events), 5)
    assert c.get(f"/api/v1/share/sessions/{s['id']}").json()["link_ready"] is True


# ---- Same Wi-Fi: the PC's own Wi-Fi address, no tunnel -------------------------------------------------------------

def test_a_same_wifi_link_is_the_pcs_own_address_and_ready_at_once(pc_mode):
    """No Cloudflare for Same Wi-Fi: the link is http://<Wi-Fi address>:<port>, shown at once, and works offline."""
    import httpx

    c, ctx, ids, events = pc_mode
    turn_on(c)
    s = new(c, ids, network="local")
    pc = ctx.share.anywhere.pc
    assert s["link_ready"] is True
    assert PUBLIC not in s["url"]  # never through Cloudflare (whose tunnel runs anyway while sharing is on)
    assert pc.lan_port and pc.lan_port != pc.port
    assert s["url"].startswith(f"http://127.0.0.1:{pc.lan_port}/s/") and "#k=" in s["url"]
    sess = ctx.share.get(s["id"])
    page = httpx.get(s["url"].split("#")[0], timeout=5)
    assert page.status_code == 200 and "/static/rtc." in page.text
    assert f"ws://127.0.0.1:{pc.lan_port}" in page.headers["content-security-policy"]

    async def device():  # the phone talks to the Wi-Fi listener, not the loopback one
        b = Browser(f"ws://127.0.0.1:{pc.lan_port}", sess.slug)
        first = await b.join()
        assert first["t"] == "joined"
        await asyncio.wait_for(b.opened.wait(), 20)
        reply = await b.auth(sess.key)
        assert reply["t"] == "auth_ok" and b.pc_mac_ok(sess.key, reply)
        await b.close()

    asyncio.run(device())
    assert wait_for(lambda: "peer_joined" in names(events), 10)


def test_each_listener_stops_when_its_last_share_ends(pc_mode):
    c, ctx, ids, _ = pc_mode
    turn_on(c)
    local, internet = new(c, ids, network="local"), new(c, ids, network="internet")
    pc = ctx.share.anywhere.pc
    proc = pc._proc
    assert pc.lan_up and pc.tunnel_up
    assert c.delete(f"/api/v1/share/sessions/{local['id']}").status_code == 204
    assert wait_for(lambda: not pc.lan_up, 10)
    assert pc.tunnel_up and pc.server_up  # the Anywhere share still has its link
    assert c.delete(f"/api/v1/share/sessions/{internet['id']}").status_code == 204
    off(c)
    assert wait_for(lambda: proc.poll() is not None and not pc.server_up and pc.port is None, 10)


def test_the_tunnel_stops_when_only_same_wifi_shares_are_left(pc_mode):
    c, ctx, ids, _ = pc_mode
    turn_on(c)
    internet, local = new(c, ids, network="internet"), new(c, ids, network="local")
    pc = ctx.share.anywhere.pc
    proc = pc._proc
    assert c.delete(f"/api/v1/share/sessions/{internet['id']}").status_code == 204
    off(c)  # sharing stays on for the open Wi-Fi share's sake? No: off ends the tunnel, the listener lives on
    assert wait_for(lambda: proc.poll() is not None and not pc.tunnel_up, 10)
    assert pc.lan_up and ctx.share.get(local["id"]).is_open


def test_same_wifi_shares_live_on_when_the_tunnel_dies(pc_mode):
    c, ctx, ids, events = pc_mode
    turn_on(c)
    local = ctx.share.get(new(c, ids, network="local")["id"])
    internet = ctx.share.get(new(c, ids, network="internet")["id"])
    ctx.share.anywhere.pc._proc.kill()
    assert wait_for(lambda: not internet.is_open, 10)
    time.sleep(0.5)
    assert local.is_open


def test_same_wifi_needs_a_network(pc_mode, monkeypatch):
    c, ctx, ids, _ = pc_mode
    monkeypatch.setattr(share_tunnel, "lan_host", lambda: None)
    turn_on(c)
    r = c.post("/api/v1/share/sessions", json={"direction": "receive", "network": "local", "hold": True})
    assert r.status_code == 503, r.text
    assert r.json()["error"]["details"]["reason"] == "no_network"
