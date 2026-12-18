"""Share Anywhere, PC side (BE-71 M10): sessions host a room on a local connection server, the PC offers a WebRTC
data channel to a browser that joins, and the room goes away with the session. Nothing reaches the internet."""

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services import share_anywhere as anywhere_mod
from tests.conftest import auth, make_config, wait_for
from tests.share_anywhere_utils import Browser, LocalSignalServer
from tests.share_utils import add_file_rows, names, record_events, wait_event


@pytest.fixture
def signal():
    srv = LocalSignalServer()
    yield srv
    srv.stop()


@pytest.fixture
def anywhere(tmp_path, signal, monkeypatch):
    cfg = make_config(tmp_path)
    cfg.signal_url = signal.url
    cfg.share_page_url = "https://share.example.test"
    root = tmp_path / "ws"
    root.mkdir()
    with TestClient(create_app(cfg)) as c:
        auth(c)
        assert c.put("/api/v1/workspace", json={"root_path": str(root)}).status_code == 200
        ctx = c.app.state.ctx
        ids = add_file_rows(ctx, root, {"Report.pdf": b"%PDF" * 1000})
        events = record_events(ctx, monkeypatch)
        yield c, ctx, ids, events, signal


def new(c, ids, direction="send"):
    body = {"mode": "anywhere", "direction": direction}
    if direction == "send":
        body["file_ids"] = [ids["Report.pdf"]]
    r = c.post("/api/v1/share/sessions", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def test_network_reports_anywhere_available(anywhere):
    c, ctx, *_ = anywhere
    assert c.get("/api/v1/share/network").json()["anywhere"] == {"available": True, "reason": None}


def test_create_hosts_a_room_and_delete_removes_it(anywhere):
    c, ctx, ids, events, signal = anywhere
    s = new(c, ids)
    sess = ctx.share.get(s["id"])
    assert s["mode"] == "anywhere" and s["code"] is None and s["status"] == "waiting"
    assert len(sess.slug) == 8
    assert s["url"] == s["qr_url"] == f"https://share.example.test/s/{sess.slug}#k={sess.key}"
    left = time.time() + 3600 - sess.expires_at
    assert -5 < left < 5  # 1 hour
    assert wait_for(lambda: sess.slug in signal.hub.rooms, 5)
    assert not ctx.share.server_running  # Anywhere opens no listening port
    assert c.delete(f"/api/v1/share/sessions/{s['id']}").status_code == 204
    assert wait_for(lambda: sess.slug not in signal.hub.rooms, 5)
    assert signal.hub.tombstones[sess.slug][0] == "closed"
    assert "session_closed" in names(events)


def test_receive_session_too(anywhere):
    c, ctx, ids, events, signal = anywhere
    s = new(c, ids, "receive")
    assert s["save_folder"] == "Received" and s["files"] == []
    assert wait_for(lambda: ctx.share.get(s["id"]).slug in signal.hub.rooms, 5)


def test_a_browser_joins_and_the_data_channel_opens(anywhere):
    c, ctx, ids, events, signal = anywhere
    s = new(c, ids)
    sess = ctx.share.get(s["id"])
    opened = []
    ctx.share.anywhere.on_channel_open = lambda host, link: opened.append(link)

    async def browser():
        b = Browser(signal.url, sess.slug)
        first = await b.join()
        assert first["t"] == "joined"
        await asyncio.wait_for(b.opened.wait(), 20)
        assert b.channel.label == "ss" and b.channel.ordered
        await b.close()

    asyncio.run(browser())
    assert wait_for(lambda: len(opened) == 1, 10)
    link = opened[0]
    assert link.pc.localDescription.type == "offer"
    assert anywhere_mod.fingerprint(link.pc.localDescription.sdp)
    assert anywhere_mod.fingerprint(link.pc.remoteDescription.sdp)
    # the browser closed: the PC drops that peer connection
    host = ctx.share.anywhere.hosts[sess.id]
    assert wait_for(lambda: not host.links, 30)


def test_the_room_survives_a_dropped_socket(anywhere):
    """The PC's socket to the connection server drops: it reconnects with its secret and keeps the room."""
    c, ctx, ids, events, signal = anywhere
    s = new(c, ids)
    sess = ctx.share.get(s["id"])
    host = ctx.share.anywhere.hosts[sess.id]
    assert wait_for(lambda: sess.slug in signal.hub.rooms, 5)
    room = signal.hub.rooms[sess.slug]
    old = room.host
    signal.call(old.close)  # the server side drops the socket
    assert wait_for(lambda: signal.hub.rooms[sess.slug].host not in (None, old), 10)
    assert host.ws is not None and ctx.share.get(s["id"]).is_open


def test_unavailable_when_the_server_is_down(tmp_path):
    cfg = make_config(tmp_path)  # signal_url points at a port nobody listens on
    root = tmp_path / "ws"
    root.mkdir()
    with TestClient(create_app(cfg)) as c:
        auth(c)
        c.put("/api/v1/workspace", json={"root_path": str(root)})
        net = c.get("/api/v1/share/network").json()["anywhere"]
        assert net["available"] is False and net["reason"] in ("server_down", "no_internet")
        r = c.post("/api/v1/share/sessions", json={"mode": "anywhere", "direction": "receive"})
        assert r.status_code == 503 and r.json()["error"]["code"] == "ANYWHERE_UNAVAILABLE"
        assert not c.app.state.ctx.share.open_sessions()


def test_anywhere_down_when_the_server_stays_away(anywhere, monkeypatch):
    c, ctx, ids, events, signal = anywhere
    ctx.share.anywhere.down_after_s = 0.5
    monkeypatch.setattr(anywhere_mod, "BACKOFF_S", (0.1,))
    s = new(c, ids)
    sess = ctx.share.get(s["id"])
    signal.stop()  # the connection server goes away
    d = wait_event(events, "anywhere_down", 15)
    assert d == {"session_id": sess.id, "reason": "server_down"}
    assert ctx.share.get(s["id"]).is_open  # the session stays: the server may come back


def test_slug_taken_picks_another(anywhere, monkeypatch):
    c, ctx, ids, events, signal = anywhere
    from app.services import share as share_mod

    real = ctx.share._new_slug
    first = {"n": 0}

    def taken_once(length):
        first["n"] += 1
        return "takenslg" if first["n"] == 1 else real(length)

    s1 = new(c, ids)  # owns a random slug
    sess1 = ctx.share.get(s1["id"])
    # someone else holds "takenslg" on the server
    from websockets.sync.client import connect
    other = connect(signal.url + "/ws/host")
    other.send('{"t":"host","slug":"takenslg","host_secret":"' + "z" * 32 + '","expires_in":600}')
    assert '"hosted"' in other.recv(5)
    monkeypatch.setattr(ctx.share, "_new_slug", taken_once)
    s2 = new(c, ids)
    sess2 = ctx.share.get(s2["id"])
    assert sess2.slug != "takenslg" and f"/s/{sess2.slug}#" in s2["url"]
    assert ctx.share._by_slug.get(sess2.slug) is sess2 and "takenslg" not in ctx.share._by_slug
    assert sess1.slug != sess2.slug
    other.close()


def test_backend_shutdown_closes_the_rooms(tmp_path, signal):
    cfg = make_config(tmp_path)
    cfg.signal_url = signal.url
    root = tmp_path / "ws"
    root.mkdir()
    with TestClient(create_app(cfg)) as c:
        auth(c)
        c.put("/api/v1/workspace", json={"root_path": str(root)})
        r = c.post("/api/v1/share/sessions", json={"mode": "anywhere", "direction": "receive"})
        slug = c.app.state.ctx.share.get(r.json()["id"]).slug
        assert wait_for(lambda: slug in signal.hub.rooms, 5)
    assert wait_for(lambda: slug not in signal.hub.rooms, 5)


def test_lan_sessions_are_unchanged_by_anywhere(anywhere, monkeypatch):
    c, ctx, ids, events, signal = anywhere
    from app.services import share as share_mod

    monkeypatch.setattr(share_mod, "lan_addresses", lambda: (["192.168.1.24"], "192.168.1.24"))
    r = c.post("/api/v1/share/sessions", json={"direction": "send", "file_ids": [ids["Report.pdf"]]})
    s = r.json()
    assert s["mode"] == "lan" and s["code"] and s["url"].startswith("http://192.168.1.24:")
    assert not signal.hub.rooms and ctx.share.server_running


def test_fingerprint_parsing():
    sdp = "v=0\r\na=fingerprint:sha-256 ab:CD:01\r\na=setup:actpass\r\n"
    assert anywhere_mod.fingerprint(sdp) == "AB:CD:01"
    assert anywhere_mod.fingerprint("v=0\r\na=fingerprint:sha-1 AA\r\n") is None
    assert anywhere_mod.fingerprint(None) is None


def test_offer_and_answer_carry_one_fingerprint():
    """A browser checks the certificate against one of the offer's lines (Chrome: the sha-512 one) and aiortc against
    any of the answer's, while the authentication is bound to the sha-256 value. So the PC sends only the sha-256
    line and refuses an answer with any other."""
    sdp = ("v=0\r\na=fingerprint:sha-256 AA:BB\r\na=fingerprint:sha-384 CC\r\n"
           "a=fingerprint:sha-512 DD\r\na=setup:actpass\r\n")
    assert anywhere_mod.only_sha256(sdp) == "v=0\r\na=fingerprint:sha-256 AA:BB\r\na=setup:actpass\r\n"
    assert anywhere_mod.sole_fingerprint(anywhere_mod.only_sha256(sdp)) == "AA:BB"
    assert anywhere_mod.sole_fingerprint(sdp) is None
    two = "a=fingerprint:sha-256 AA:BB\r\na=fingerprint:sha-256 EE:FF\r\n"
    assert anywhere_mod.sole_fingerprint(two) is None
    assert anywhere_mod.sole_fingerprint("a=fingerprint:sha-1 AA\r\n") is None


def test_ice_config_skips_bad_entries():
    cfg = anywhere_mod.ice_config([{"urls": ["stun:h:3478"]}, {"urls": "turn:h:3478", "username": "u", "credential": "c"},
                                   {"urls": ["http://evil"]}, "x", {"urls": 5}])
    assert [s.urls for s in cfg.iceServers] == [["stun:h:3478"], ["turn:h:3478"]]
    assert cfg.iceServers[1].username == "u"


async def _connected_browser(signal, slug):
    b = Browser(signal.url, slug)
    assert (await b.join())["t"] == "joined"
    await asyncio.wait_for(b.opened.wait(), 20)
    return b


def test_browsers_that_leave_early_dont_use_up_the_room(anywhere):
    """Joins that never answer (closed tab, reload) must not fill the PC's peer connection slots."""
    c, ctx, ids, events, signal = anywhere
    s = new(c, ids)
    sess = ctx.share.get(s["id"])
    host = ctx.share.anywhere.hosts[sess.id]

    async def go():
        from websockets.asyncio.client import connect

        for _ in range(6):  # join, wait for the PC's offer, leave without answering
            ws = await connect(f"{signal.url}/ws/join/{sess.slug}")
            while '"signal"' not in await ws.recv():
                pass
            await ws.close()
        signal.hub.rooms[sess.slug].joins.clear()
        b = await _connected_browser(signal, sess.slug)  # a real device still gets in
        await b.close()

    asyncio.run(go())
    assert wait_for(lambda: not host.links, 30)


def test_an_unanswered_peer_connection_is_dropped_after_a_while(anywhere):
    c, ctx, ids, events, signal = anywhere
    ctx.share.anywhere.link_setup_s = 0.5
    s = new(c, ids)
    sess = ctx.share.get(s["id"])
    host = ctx.share.anywhere.hosts[sess.id]

    async def go():
        from websockets.asyncio.client import connect

        ws = await connect(f"{signal.url}/ws/join/{sess.slug}")  # stays connected, never answers
        while '"signal"' not in await ws.recv():
            pass
        assert len(host.links) == 1
        pc = next(iter(host.links.values())).pc
        for _ in range(100):
            if not host.links:
                break
            await asyncio.sleep(0.05)
        assert not host.links and pc.connectionState == "closed"
        await ws.close()

    asyncio.run(go())


def test_a_live_connection_survives_the_pcs_socket_reconnecting(anywhere):
    c, ctx, ids, events, signal = anywhere
    s = new(c, ids)
    sess = ctx.share.get(s["id"])
    host = ctx.share.anywhere.hosts[sess.id]

    async def go():
        b = await _connected_browser(signal, sess.slug)
        link = next(iter(host.links.values()))
        old = signal.hub.rooms[sess.slug].host
        signal.call(old.close)  # only the PC <-> server socket drops; the server replays peer_joined
        for _ in range(200):
            room = signal.hub.rooms.get(sess.slug)
            if room is not None and room.host not in (None, old):
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(1.0)  # let the replayed peer_joined arrive
        assert next(iter(host.links.values())) is link and not link.closed
        assert b.channel.readyState == "open"
        await b.close()

    asyncio.run(go())


def test_ending_the_session_closes_every_peer_connection(anywhere):
    c, ctx, ids, events, signal = anywhere
    s = new(c, ids)
    sess = ctx.share.get(s["id"])
    host = ctx.share.anywhere.hosts[sess.id]

    async def go():
        b = await _connected_browser(signal, sess.slug)
        pcs = [l.pc for l in host.links.values()]
        assert c.delete(f"/api/v1/share/sessions/{s['id']}").status_code == 204
        for _ in range(100):
            if all(pc.connectionState == "closed" for pc in pcs) and not host.links:
                break
            await asyncio.sleep(0.05)
        assert all(pc.connectionState == "closed" for pc in pcs) and not host.links
        await asyncio.wait_for(_until(lambda: b.channel.readyState == "closed"), 30)
        await b.close()

    asyncio.run(go())
    assert wait_for(lambda: sess.slug not in signal.hub.rooms, 5)


async def _until(fn):
    while not fn():
        await asyncio.sleep(0.05)


def test_the_log_has_no_addresses_sdp_or_keys(anywhere, caplog):
    import logging

    caplog.set_level(logging.INFO)  # pytest resets the root level after fixture setup; the app runs at INFO
    c, ctx, ids, events, signal = anywhere
    s = new(c, ids)
    sess = ctx.share.get(s["id"])

    async def go():
        b = await _connected_browser(signal, sess.slug)
        await b.close()

    asyncio.run(go())

    def log_text():
        return "".join(p.read_text(encoding="utf-8", errors="replace") for p in ctx.cfg.logs_dir.glob("*.log*"))

    assert wait_for(lambda: "share_anywhere_channel_open" in log_text(), 10)  # the log file is the one written
    assert c.delete(f"/api/v1/share/sessions/{s['id']}").status_code == 204
    assert wait_for(lambda: "share_anywhere_room_closed" in log_text(), 10)
    text = log_text()
    for bad in ("CandidatePair", "candidate:", "a=fingerprint", "v=0", sess.key, "127.0.0.1:"):
        assert bad not in text, bad
