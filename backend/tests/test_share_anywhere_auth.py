"""Share Anywhere, authentication (BE-71 M11, spec section 13): mutual HMAC bound to both DTLS fingerprints,
wrong key, swapped fingerprints, a real man in the middle, 3 failures lock the session, one device per link,
resume without a second Allow."""

import asyncio

from app.services import share_anywhere as anywhere_mod
from tests.conftest import wait_for
from tests.share_anywhere_utils import Browser, ManInTheMiddle
from tests.share_utils import names, wait_event
from tests.test_share_anywhere import anywhere, new, signal  # noqa: F401  (fixtures)


def _session(c, ctx, ids, direction="send"):
    s = new(c, ids, direction)
    return s, ctx.share.get(s["id"])


async def _open(signal, slug, rejoin=None):
    b = Browser(signal.url, slug, rejoin=rejoin)
    first = await b.join()
    assert first["t"] == "joined", first
    await asyncio.wait_for(b.opened.wait(), 20)
    return b


def test_auth_ok_both_ways_and_the_room_is_locked(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _session(c, ctx, ids)

    async def go():
        b = await _open(signal, sess.slug)
        reply = await b.auth(sess.key, label="Pixel 8")
        assert reply["t"] == "auth_ok" and b.pc_mac_ok(sess.key, reply)  # the browser knows it's the real PC
        assert reply["direction"] == "send" and reply["pc_name"] == ctx.share.pc_name
        assert reply["peer_status"] == "waiting_approval" and len(reply["resume_token"]) >= 40
        assert not b.pc_mac_ok("another-key", reply)
        # one device per link: the server now turns others away
        for _ in range(100):
            if signal.hub.rooms[sess.slug].locked_peer is not None:
                break
            await asyncio.sleep(0.05)
        assert signal.hub.rooms[sess.slug].locked_peer == b.joined["peer"]
        other = Browser(signal.url, sess.slug)
        assert await other.join() == {"t": "error", "code": "already_used"}
        await other.close()
        await b.close()
        return reply

    reply = asyncio.run(go())
    d = wait_event(events, "peer_joined")
    assert d["peer"]["label"] == "Pixel 8" and d["peer"]["status"] == "waiting_approval"
    assert d["peer"]["connection"] is None  # known once the page reports it
    peer = next(iter(sess.peers.values()))
    assert peer.resume_token == reply["resume_token"] and peer.cookie is None and peer.ip is None
    out = c.get(f"/api/v1/share/sessions/{s['id']}").json()
    assert out["status"] == "connected" and out["peers"][0]["label"] == "Pixel 8"


def test_wrong_key_fails(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _session(c, ctx, ids)

    async def go():
        b = await _open(signal, sess.slug)
        assert await b.auth("not-the-key") == {"t": "auth_fail"}
        await b.closed()
        await b.close()

    asyncio.run(go())
    assert not sess.peers and sess.failed_code_attempts == 1 and sess.status == "waiting"
    assert "peer_joined" not in names(events)


def test_swapped_fingerprints_fail(anywhere):
    """The MAC covers both fingerprints in a fixed order: the right key with them swapped is no proof."""
    c, ctx, ids, events, signal = anywhere
    s, sess = _session(c, ctx, ids)

    async def go():
        b = await _open(signal, sess.slug)
        fp_pc, fp_browser = b.fingerprints()
        assert fp_pc != fp_browser
        assert await b.auth(sess.key, fps=(fp_browser, fp_pc)) == {"t": "auth_fail"}
        await b.close()

    asyncio.run(go())
    assert not sess.peers


def test_a_man_in_the_middle_is_caught(anywhere):
    """A server that swaps the SDP to sit in the middle relays the real browser's proof unchanged, but each side
    sees the attacker's fingerprint: the PC rejects it, and nothing is shared."""
    c, ctx, ids, events, signal = anywhere
    s, sess = _session(c, ctx, ids)

    async def go():
        victim = Browser(signal.url, sess.slug)
        mitm = ManInTheMiddle(signal.url, sess.slug)
        await mitm.connect(victim)
        assert victim.fingerprints()[0] != anywhere_mod.fingerprint(ctx.share.anywhere.hosts[sess.id].links[
            mitm.to_pc.joined["peer"]].pc.localDescription.sdp)
        reply = await victim.auth(sess.key)  # the real key, relayed untouched
        assert reply == {"t": "auth_fail"}
        await mitm.close()
        await victim.close()

    asyncio.run(go())
    assert not sess.peers and sess.failed_code_attempts == 1


def test_three_failures_lock_the_session(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _session(c, ctx, ids)

    async def go():
        for _ in range(3):
            b = await _open(signal, sess.slug)
            assert await b.auth("wrong") == {"t": "auth_fail"}
            await b.close()
            for _ in range(100):  # the server let the socket go
                room = signal.hub.rooms.get(sess.slug)
                if room is None or not room.peers:
                    break
                await asyncio.sleep(0.05)

    asyncio.run(go())
    wait_event(events, "code_locked")
    assert sess.status == "locked"
    assert wait_for(lambda: sess.slug not in signal.hub.rooms, 5)  # nobody can try again
    r = c.get(f"/api/v1/share/sessions/{s['id']}").json()
    assert r["status"] == "locked"


def test_resume_skips_a_second_allow(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _session(c, ctx, ids)

    async def go():
        b = await _open(signal, sess.slug)
        reply = await b.auth(sess.key)
        assert reply["t"] == "auth_ok"
        peer = next(iter(sess.peers.values()))
        r = await asyncio.to_thread(c.post, f"/api/v1/share/sessions/{s['id']}/peers/{peer.id}/allow")
        assert r.status_code == 204
        rejoin = b.joined["rejoin"]
        await b.close()  # the phone drops
        await asyncio.to_thread(wait_event, events, "peer_offline", 30)
        b2 = await _open(signal, sess.slug, rejoin=rejoin)  # the server lets the same device back in
        r2 = await b2.auth(sess.key, resume_token=reply["resume_token"])
        assert r2["t"] == "auth_ok" and r2["peer_status"] == "allowed" and b2.pc_mac_ok(sess.key, r2)
        assert r2["resume_token"] == reply["resume_token"]
        await b2.close()
        return peer

    peer = asyncio.run(go())
    assert list(sess.peers) == [peer.id]  # the same device, no new prompt
    assert names(events).count("peer_joined") == 1


def test_the_first_device_is_the_links_device(anywhere):
    """Two browsers joined before the lock, both with the key: only the first one to authenticate gets a prompt on
    the PC; the other gets already_used (Allow can't go to a device the room isn't locked to), and is sent away by
    the server too. Its failed attempts no longer count: they can't lock the share of the device that got in."""
    c, ctx, ids, events, signal = anywhere
    s, sess = _session(c, ctx, ids)

    async def go():
        a = await _open(signal, sess.slug)
        b = await _open(signal, sess.slug)  # both joined before the lock
        assert (await a.auth(sess.key))["t"] == "auth_ok"
        assert await b.auth(sess.key, resume_token="made-up") == {"t": "error", "code": "already_used"}
        for _ in range(3):
            b2 = await _open(signal, sess.slug, rejoin=a.joined["rejoin"])  # even past the server's lock
            assert await b2.auth("wrong") == {"t": "auth_fail"}
            await b2.close()
        await a.close()
        await b.close()

    asyncio.run(go())
    assert len(sess.peers) == 1 and names(events).count("peer_joined") == 1
    assert sess.status == "connected" and sess.failed_code_attempts == 0
    assert "code_locked" not in names(events)


def test_the_lock_is_sent_again_until_the_server_confirms_it(anywhere):
    """The server lost the lock (it restarted, or the PC's socket was down when the device got in): the PC locks
    the room again as soon as its socket is back."""
    c, ctx, ids, events, signal = anywhere
    s, sess = _session(c, ctx, ids)
    host = ctx.share.anywhere.hosts[sess.id]

    async def go():
        b = await _open(signal, sess.slug)
        assert (await b.auth(sess.key))["t"] == "auth_ok"
        for _ in range(100):
            if host.locked_peer == b.joined["peer"]:
                break
            await asyncio.sleep(0.05)
        assert host.locked_peer == b.joined["peer"]  # confirmed by the server
        room = signal.hub.rooms[sess.slug]
        room.locked_peer = room.locked_rejoin = None  # the server forgets it
        old = room.host
        signal.call(old.close)  # and the PC's socket drops
        for _ in range(200):
            room = signal.hub.rooms.get(sess.slug)
            if room is not None and room.host not in (None, old) and room.locked_peer is not None:
                break
            await asyncio.sleep(0.05)
        assert signal.hub.rooms[sess.slug].locked_peer == b.joined["peer"]
        for _ in range(100):
            if host.locked_peer == b.joined["peer"]:
                break
            await asyncio.sleep(0.05)
        assert host.locked_peer == b.joined["peer"]
        await b.close()

    asyncio.run(go())


def test_a_denied_device_cant_resume(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _session(c, ctx, ids)

    async def go():
        b = await _open(signal, sess.slug)
        reply = await b.auth(sess.key)
        peer = next(iter(sess.peers.values()))
        r = await asyncio.to_thread(c.post, f"/api/v1/share/sessions/{s['id']}/peers/{peer.id}/deny")
        assert r.status_code == 204
        rejoin = b.joined["rejoin"]
        await b.close()
        b2 = Browser(signal.url, sess.slug, rejoin=rejoin)
        first = await b2.join()
        if first["t"] == "joined":  # (the session may already be over for the server)
            await asyncio.wait_for(b2.opened.wait(), 20)
            assert (await b2.auth(sess.key, resume_token=reply["resume_token"]))["t"] == "error"
        await b2.close()

    asyncio.run(go())
    assert all(p.status == "denied" for p in sess.peers.values())


def test_the_pc_closing_a_connection_tells_the_app_the_device_is_offline(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _session(c, ctx, ids)

    async def go():
        b = await _open(signal, sess.slug)
        assert (await b.auth(sess.key))["t"] == "auth_ok"
        b.channel.send("x" * (17 * 1024))  # over the 16 KB limit: the PC closes the connection
        await b.closed()
        await b.close()

    asyncio.run(go())
    peer = next(iter(sess.peers.values()))
    assert wait_event(events, "peer_offline", 20)["peer_id"] == peer.id


def test_resuming_on_a_new_connection_sends_no_stale_offline(anywhere):
    """The device comes back under a new room id (the server lost the lock) while its old connection still looks
    open: the old one is closed without a peer_offline."""
    c, ctx, ids, events, signal = anywhere
    s, sess = _session(c, ctx, ids)
    host = ctx.share.anywhere.hosts[sess.id]

    async def go():
        a = await _open(signal, sess.slug)
        reply = await a.auth(sess.key)
        for _ in range(100):
            if host.locked_peer is not None:
                break
            await asyncio.sleep(0.05)
        room = signal.hub.rooms[sess.slug]
        room.locked_peer = room.locked_rejoin = None  # the server forgot the lock
        a2 = await _open(signal, sess.slug)  # the same device, a new room id
        r2 = await a2.auth(sess.key, resume_token=reply["resume_token"])
        assert r2["t"] == "auth_ok"
        await a.closed()  # the PC closed the old connection
        await asyncio.sleep(0.5)
        assert "peer_offline" not in names(events)
        for _ in range(100):
            if host.locked_peer == a2.joined["peer"]:
                break
            await asyncio.sleep(0.05)
        assert host.locked_peer == a2.joined["peer"]  # the room is locked to the new id
        await a2.close()
        await a.close()

    asyncio.run(go())
    assert len(sess.peers) == 1


def test_silence_times_out_without_counting_as_a_failure(anywhere):
    c, ctx, ids, events, signal = anywhere
    ctx.share.anywhere.auth_timeout_s = 0.5
    s, sess = _session(c, ctx, ids)

    async def go():
        b = await _open(signal, sess.slug)
        await b.closed()
        await b.close()

    asyncio.run(go())
    assert sess.failed_code_attempts == 0 and not sess.peers


def test_bytes_or_garbage_before_auth_fail(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _session(c, ctx, ids)

    async def go():
        b = await _open(signal, sess.slug)
        b.channel.send(b"\x00" * 10)
        assert await b.recv() == {"t": "auth_fail"}
        await b.close()
        b = await _open(signal, sess.slug)
        b.send({"t": "hello"})
        assert await b.recv() == {"t": "auth_fail"}
        await b.close()

    asyncio.run(go())
    assert sess.failed_code_attempts == 2 and not sess.peers


def test_ping_and_connection_type(anywhere):
    c, ctx, ids, events, signal = anywhere
    s, sess = _session(c, ctx, ids)

    async def go():
        b = await _open(signal, sess.slug)
        assert (await b.auth(sess.key, label="‮iPhone\x00 " + "x" * 80))["t"] == "auth_ok"
        b.send({"t": "ping"})
        assert await b.recv() == {"t": "pong"}
        b.send({"t": "conn", "type": "relay"})
        b.send({"t": "conn", "type": "teleport"})  # ignored
        b.send({"t": "ping"})
        await b.recv()
        await b.close()

    asyncio.run(go())
    peer = next(iter(sess.peers.values()))
    assert peer.label.startswith("iPhone") and len(peer.label) <= 40 and "‮" not in peer.label
    d = wait_event(events, "peer_connection")
    assert d == {"session_id": sess.id, "peer_id": peer.id, "connection": "relay"}
    assert c.get(f"/api/v1/share/sessions/{s['id']}").json()["peers"][0]["connection"] == "relay"


def test_fingerprint_text_covers_every_line():
    """All fingerprint lines count, in a canonical order: a line added by someone in the middle (DTLS would accept
    any listed fingerprint) changes the text, so the proof no longer matches. A browser that re-writes the SDP and
    keeps one line is not a problem: it uses the offer text as received."""
    real = "v=0\r\na=fingerprint:sha-256 aa:bb\r\na=fingerprint:sha-512 CC:DD\r\n"
    same = "v=0\r\na=fingerprint:SHA-512 cc:dd\r\na=fingerprint:sha-256 AA:BB\r\n"
    added = real + "a=fingerprint:sha-256 EE:FF\r\n"
    assert anywhere_mod.fingerprint(real) == anywhere_mod.fingerprint(same) == "sha-256 AA:BB,sha-512 CC:DD"
    assert anywhere_mod.fingerprint(added) != anywhere_mod.fingerprint(real)
    assert anywhere_mod.fingerprint("v=0") is None
