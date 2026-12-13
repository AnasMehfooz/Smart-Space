"""Receive over the LAN (BE-70 M5): offer, Accept, chunked uploads with offsets and resume, safe names, the
Received/ folder, disk check, .part cleanup."""

import os
import zlib

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services import share as share_mod
from app.services.share import safe_name
from tests.conftest import auth
from tests.share_utils import names, record_events, wait_event

LAN_HOST = "192.168.1.24"
MB = 1024 * 1024


@pytest.fixture
def rx(config, tmp_path, monkeypatch):
    monkeypatch.setattr(share_mod, "lan_addresses", lambda: ([LAN_HOST], LAN_HOST))
    root = tmp_path / "ws"
    root.mkdir()
    with TestClient(create_app(config)) as c:
        auth(c)
        assert c.put("/api/v1/workspace", json={"root_path": str(root)}).status_code == 200
        ctx = c.app.state.ctx
        ctx.share.wrong_code_delay = 0
        events = record_events(ctx, monkeypatch)

        def device():
            s = c.post("/api/v1/share/sessions", json={"direction": "receive"}).json()
            slug = s["url"].rsplit("/", 1)[-1]
            d = TestClient(ctx.share.app, base_url=f"http://{LAN_HOST}:8731",
                           headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)"})
            assert d.post(f"/s/{slug}/auth", json={"code": s["code"]}).status_code == 200
            pid = [e for e in events if e[0] == "peer_joined" and e[1]["session_id"] == s["id"]][-1][1]["peer"]["id"]
            return s, slug, d, pid

        def offer_and_accept(s, slug, d, pid, files):
            r = d.post(f"/s/{slug}/offer", json={"files": files})
            assert r.status_code == 200, r.text
            assert c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow").status_code == 204
            return d.get(f"/s/{slug}/state").json()["uploads"]

        yield c, ctx, root, events, device, offer_and_accept


def put(d, slug, uid, offset, data, **headers):
    return d.put(f"/s/{slug}/uploads/{uid}?offset={offset}", content=data,
                 headers={"Content-Type": "application/octet-stream", **headers})


def history(ctx):
    return [dict(r) for r in ctx.db.query("SELECT * FROM share_transfers ORDER BY id")]


def test_offer_accept_and_upload_in_three_chunks(rx):
    c, ctx, root, events, device, _ = rx
    s, slug, d, pid = device()
    data = os.urandom(10 * MB + 123)
    files = [{"name": "Garden.mp4", "size_bytes": len(data), "last_modified": 1_700_000_000_000},
             {"name": "a.jpg", "size_bytes": 3, "last_modified": None}, {"name": "b.txt", "size_bytes": 0}]
    r = d.post(f"/s/{slug}/offer", json={"files": files})
    assert r.status_code == 200 and r.json()["status"] == "waiting_approval"
    offer = wait_event(events, "offer")
    assert offer["peer_id"] == pid and offer["total_bytes"] == len(data) + 3 and offer["offer_id"] == r.json()["offer_id"]
    assert [f["name"] for f in offer["files"]] == ["Garden.mp4", "a.jpg", "b.txt"]
    st = d.get(f"/s/{slug}/state").json()
    assert st["offers"][0]["status"] == "waiting_approval" and st["uploads"] == []
    assert put(d, slug, "nope", 0, b"x").status_code == 403  # nothing before Accept
    assert c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/allow").status_code == 204
    st = d.get(f"/s/{slug}/state").json()
    assert st["peer_status"] == "allowed" and st["offers"][0]["status"] == "allowed"
    ups = {u["name"]: u for u in st["uploads"]}
    assert set(ups) == {"Garden.mp4", "a.jpg", "b.txt"} and all(u["received"] == 0 for u in ups.values())
    uid = ups["Garden.mp4"]["upload_id"]
    for start in (0, 4 * MB, 8 * MB):
        chunk = data[start:start + 4 * MB]
        r = put(d, slug, uid, start, chunk, **{"X-Chunk-CRC32": f"{zlib.crc32(chunk):08x}"})
        assert r.status_code == 200, r.text
        assert r.json()["received"] == min(start + 4 * MB, len(data))
    assert r.json()["status"] == "done"
    saved = root / "Received" / "Garden.mp4"
    assert saved.read_bytes() == data and saved.stat().st_mtime_ns == 1_700_000_000_000 * 1_000_000
    assert d.get(f"/s/{slug}/uploads/{uid}").json() == {"received": len(data), "size_bytes": len(data), "status": "done"}
    assert put(d, slug, ups["a.jpg"]["upload_id"], 0, b"abc").json()["status"] == "done"
    assert put(d, slug, ups["b.txt"]["upload_id"], 0, b"").json()["status"] == "done"  # an empty file
    assert (root / "Received" / "b.txt").read_bytes() == b""
    rows = {r["file_name"]: r for r in history(ctx)}
    assert rows["Garden.mp4"]["status"] == "done" and rows["Garden.mp4"]["saved_rel_path"] == "Received/Garden.mp4"
    assert rows["Garden.mp4"]["direction"] == "receive" and rows["Garden.mp4"]["peer_label"] == "iPhone"
    assert rows["Garden.mp4"]["bytes_done"] == len(data)
    done = [d_ for e, d_ in events if e == "transfer_done"]
    assert {"transfer_id": rows["Garden.mp4"]["id"], "session_id": s["id"],
            "saved_rel_path": "Received/Garden.mp4"} in done
    assert not list(ctx.share.part_dir.glob("*.part"))


def test_wrong_offset_then_resume(rx):
    c, ctx, root, events, device, offer_and_accept = rx
    s, slug, d, pid = device()
    data = os.urandom(300_000)
    uid = offer_and_accept(s, slug, d, pid, [{"name": "x.bin", "size_bytes": len(data)}])[0]["upload_id"]
    assert put(d, slug, uid, 0, data[:100_000]).json()["received"] == 100_000
    r = put(d, slug, uid, 50_000, data[50_000:150_000])  # a chunk the PC already has
    assert r.status_code == 409 and r.json()["error"]["code"] == "UPLOAD_OFFSET_MISMATCH"
    assert r.json()["error"]["details"]["received"] == 100_000
    r = put(d, slug, uid, 200_000, data[200_000:])  # a gap
    assert r.status_code == 409 and r.json()["error"]["details"]["received"] == 100_000
    # the connection dropped: the page asks where to continue, then continues from there
    resume = d.get(f"/s/{slug}/uploads/{uid}").json()
    assert resume == {"received": 100_000, "size_bytes": len(data), "status": "uploading"}
    assert put(d, slug, uid, 100_000, data[100_000:]).json()["status"] == "done"
    assert (root / "Received" / "x.bin").read_bytes() == data
    r = put(d, slug, uid, 0, data[:10])  # a late repeat after done: nothing changes
    assert r.status_code == 200 and r.json()["status"] == "done"
    assert put(d, slug, uid, 0, b"").json()["received"] == len(data)


def test_same_name_twice_is_never_overwritten(rx):
    c, ctx, root, events, device, offer_and_accept = rx
    (root / "Received").mkdir()
    (root / "Received" / "photo.jpg").write_bytes(b"mine")
    s, slug, d, pid = device()
    ups = offer_and_accept(s, slug, d, pid, [{"name": "photo.jpg", "size_bytes": 1}, {"name": "photo.jpg", "size_bytes": 2}])
    put(d, slug, ups[0]["upload_id"], 0, b"1")
    put(d, slug, ups[1]["upload_id"], 0, b"22")
    got = sorted(p.name for p in (root / "Received").iterdir())
    assert got == ["photo (1).jpg", "photo (2).jpg", "photo.jpg"]
    assert (root / "Received" / "photo.jpg").read_bytes() == b"mine"
    assert (root / "Received" / "photo (1).jpg").read_bytes() == b"1"


EVIL = ["..\\..\\x.exe", "../../../etc/passwd", "CON.txt", "con", "LPT9.log", "a/b/c.pdf", "C:\\Windows\\win.ini",
        "x" * 300 + ".pdf", '"<>|', ".", "..", "...", "  spaced  ", "trail. . .", "nul .txt", "re\u202egnp.exe",
        "tab\there.txt", "\\\\server\\share\\f.txt", "AUX.tar.gz"]


def test_evil_names_land_safely_in_received(rx):
    c, ctx, root, events, device, offer_and_accept = rx
    s, slug, d, pid = device()
    ups = offer_and_accept(s, slug, d, pid, [{"name": n, "size_bytes": 1} for n in EVIL])
    assert len(ups) == len(EVIL)
    for u in ups:
        assert put(d, slug, u["upload_id"], 0, b"!").json()["status"] == "done"
    received = (root / "Received").resolve()
    saved = list(received.iterdir())
    assert len(saved) == len(EVIL)
    for p in saved:
        assert p.resolve().parent == received
        assert len(p.name) <= 210 and not p.name.endswith((".", " "))
        assert p.name.split(".", 1)[0].upper() not in {"CON", "AUX", "NUL", "LPT9"}
        assert not any(ch in p.name for ch in '<>:"|?*\\/\t\u202e')
    assert sorted(x for x in os.listdir(root) if x != "Received") == []  # nothing outside Received/


@pytest.mark.parametrize("raw,expected", [
    ("..\\..\\x.exe", "x.exe"), ("a/b/c.pdf", "c.pdf"), ("CON.txt", "_CON.txt"), ("con", "_con"),
    ("COM1", "_COM1"), ("LPT9.log", "_LPT9.log"), ("COM10.txt", "COM10.txt"), ('"<>|', "file"), (".", "file"),
    ("..", "file"), ("", "file"), ("trail. . .", "trail"), ("  spaced  ", "spaced"), ("re\u202egnp.exe", "regnp.exe"),
    ("Rechnung März.pdf", "Rechnung März.pdf"), ("a\x00b.txt", "ab.txt"),
])
def test_safe_name(raw, expected):
    assert safe_name(raw) == expected


def test_long_name_keeps_extension():
    n = safe_name("x" * 300 + ".pdf")
    assert len(n) == 200 and n.endswith(".pdf")
    assert len(safe_name("y" * 300)) == 200


def test_disk_full_and_offer_limits(rx, monkeypatch):
    c, ctx, root, events, device, _ = rx
    s, slug, d, pid = device()
    monkeypatch.setattr(ctx.share, "disk_free", lambda path: 2 * 1024 ** 3)
    r = d.post(f"/s/{slug}/offer", json={"files": [{"name": "big.iso", "size_bytes": 1024 ** 3 + 1}]})
    assert r.status_code == 507 and r.json()["error"]["code"] == "DISK_FULL"
    assert d.post(f"/s/{slug}/offer", json={"files": [{"name": "ok.iso", "size_bytes": 1024 ** 3}]}).status_code == 200
    too_many = [{"name": f"{i}.jpg", "size_bytes": 1} for i in range(501)]
    assert d.post(f"/s/{slug}/offer", json={"files": too_many}).status_code == 422
    assert d.post(f"/s/{slug}/offer", json={"files": []}).status_code == 422
    for bad in ({"name": "", "size_bytes": 1}, {"name": "a", "size_bytes": -1}, {"name": "a", "size_bytes": "1"},
                {"name": "a", "size_bytes": True}, {"name": 5, "size_bytes": 1}, "a.jpg"):
        assert d.post(f"/s/{slug}/offer", json={"files": [bad]}).status_code == 422, bad
    huge = b'{"files": [' + b",".join([b'{"name": "' + b"n" * 1000 + b'", "size_bytes": 1}'] * 300) + b"]}"
    r = d.post(f"/s/{slug}/offer", content=huge, headers={"Content-Type": "application/json"})
    assert r.status_code == 413  # JSON bodies are at most 256 KB


def test_chunk_limits_and_crc(rx):
    c, ctx, root, events, device, offer_and_accept = rx
    s, slug, d, pid = device()
    size = 5 * MB
    uid = offer_and_accept(s, slug, d, pid, [{"name": "v.mov", "size_bytes": size}])[0]["upload_id"]
    r = put(d, slug, uid, 0, b"\0" * (4 * MB + 64 * 1024 + 1))
    assert r.status_code == 413
    r = put(d, slug, uid, 0, b"abc", **{"X-Chunk-CRC32": "deadbeef"})
    assert r.status_code == 422 and r.json()["error"]["details"]["received"] == 0
    assert put(d, slug, uid, 0, b"abc", **{"X-Chunk-CRC32": "zz"}).status_code == 422
    assert put(d, slug, uid, 0, b"\0" * MB).json()["received"] == MB
    r = put(d, slug, uid, MB, b"\0" * (4 * MB + 1))
    assert r.status_code == 422  # more than the announced size
    assert d.put(f"/s/{slug}/uploads/{uid}", content=b"x").status_code == 422  # offset is required
    assert put(d, slug, "f" * 32, 0, b"x").status_code == 404


def test_deny_offer(rx):
    c, ctx, root, events, device, _ = rx
    s, slug, d, pid = device()
    d.post(f"/s/{slug}/offer", json={"files": [{"name": "a.jpg", "size_bytes": 1}]})
    assert c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/deny").status_code == 204
    st = d.get(f"/s/{slug}/state").json()
    assert st["peer_status"] == "denied" and st["offers"][0]["status"] == "denied" and st["uploads"] == []
    assert d.post(f"/s/{slug}/offer", json={"files": [{"name": "b.jpg", "size_bytes": 1}]}).status_code == 403


def test_second_offer_needs_its_own_accept(rx):
    c, ctx, root, events, device, offer_and_accept = rx
    s, slug, d, pid = device()
    first = offer_and_accept(s, slug, d, pid, [{"name": "1.jpg", "size_bytes": 1}])
    put(d, slug, first[0]["upload_id"], 0, b"1")
    r = d.post(f"/s/{slug}/offer", json={"files": [{"name": "2.jpg", "size_bytes": 1}]})
    second_id = r.json()["offer_id"]
    st = d.get(f"/s/{slug}/state").json()
    assert {o["offer_id"]: o["status"] for o in st["offers"]}[second_id] == "waiting_approval"
    assert [u["name"] for u in st["uploads"]] == ["1.jpg"]
    c.post(f"/api/v1/share/sessions/{s['id']}/peers/{pid}/deny")  # declines only the new offer
    st = d.get(f"/s/{slug}/state").json()
    assert st["peer_status"] == "allowed" and {o["offer_id"]: o["status"] for o in st["offers"]}[second_id] == "denied"


def test_closing_the_session_deletes_part_files(rx):
    c, ctx, root, events, device, offer_and_accept = rx
    s, slug, d, pid = device()
    uid = offer_and_accept(s, slug, d, pid, [{"name": "half.bin", "size_bytes": 1000}])[0]["upload_id"]
    put(d, slug, uid, 0, b"x" * 400)
    part = ctx.share.part_dir / f"{uid}.part"
    assert part.exists()
    assert c.delete(f"/api/v1/share/sessions/{s['id']}").status_code == 204
    assert not part.exists() and not (root / "Received" / "half.bin").exists()
    assert history(ctx)[0]["status"] == "cancelled"
    assert "transfer_failed" in names(events)
    assert put(d, slug, uid, 400, b"x").status_code == 404
