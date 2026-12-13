"""Main-API share routes (BE-70 M2): /share/network, /share/sessions..., allow/deny, transfers; token required."""

import socket
from collections import namedtuple

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services import share as share_mod
from tests.conftest import auth
from tests.share_utils import add_file_rows

LAN = (["192.168.1.24"], "192.168.1.24")


@pytest.fixture
def api(config, tmp_path, monkeypatch):
    monkeypatch.setattr(share_mod, "lan_addresses", lambda: LAN)
    root = tmp_path / "ws"
    root.mkdir()
    with TestClient(create_app(config)) as c:
        auth(c)
        assert c.put("/api/v1/workspace", json={"root_path": str(root)}).status_code == 200
        ids = add_file_rows(c.app.state.ctx, root, {"Mietvertrag_2024.pdf": b"x" * 188416, "b.txt": b"bb"})
        yield c, ids


def test_every_share_route_needs_the_token(api):
    c, _ = api
    bare = TestClient(c.app)
    for method, url in [("GET", "/api/v1/share/network"), ("POST", "/api/v1/share/sessions"),
                        ("GET", "/api/v1/share/sessions/x"), ("DELETE", "/api/v1/share/sessions/x"),
                        ("POST", "/api/v1/share/sessions/x/peers/y/allow"), ("GET", "/api/v1/share/transfers"),
                        ("DELETE", "/api/v1/share/transfers"), ("GET", "/api/v1/share/events")]:
        r = bare.request(method, url)
        assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHORIZED", (method, url)


def test_network(api, monkeypatch):
    c, _ = api
    body = c.get("/api/v1/share/network").json()
    assert body["addresses"] == ["192.168.1.24"] and body["preferred"] == "192.168.1.24"
    assert body["connected"] is True and body["pc_name"] == socket.gethostname()
    assert body["anywhere"]["available"] is False and isinstance(body["port"], int)
    monkeypatch.setattr(share_mod, "lan_addresses", lambda: ([], None))
    assert c.get("/api/v1/share/network").json()["connected"] is False
    r = c.post("/api/v1/share/sessions", json={"direction": "receive"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "NO_NETWORK"


def test_send_session_lifecycle(api):
    c, ids = api
    r = c.post("/api/v1/share/sessions", json={"mode": "lan", "direction": "send",
                                               "file_ids": [ids["Mietvertrag_2024.pdf"]]})
    assert r.status_code == 201, r.text
    s = r.json()
    assert s["mode"] == "lan" and s["direction"] == "send" and s["status"] == "waiting"
    if s["url"]:  # known once the share server listens (M3 tests check it)
        assert s["url"].startswith("http://192.168.1.24:") and s["qr_url"].startswith(s["url"] + "#k=")
    assert len(s["code"]) == 6 and s["save_folder"] is None and s["peers"] == []
    assert s["files"] == [{"file_id": ids["Mietvertrag_2024.pdf"], "name": "Mietvertrag_2024.pdf", "size_bytes": 188416}]
    sid = s["id"]
    assert c.get(f"/api/v1/share/sessions/{sid}").json()["code"] == s["code"]
    s2 = c.post(f"/api/v1/share/sessions/{sid}/files", json={"file_ids": [ids["b.txt"]]}).json()
    assert [f["name"] for f in s2["files"]] == ["Mietvertrag_2024.pdf", "b.txt"]
    s3 = c.delete(f"/api/v1/share/sessions/{sid}/files/{ids['Mietvertrag_2024.pdf']}").json()
    assert [f["name"] for f in s3["files"]] == ["b.txt"]
    assert c.delete(f"/api/v1/share/sessions/{sid}").status_code == 204
    r = c.get(f"/api/v1/share/sessions/{sid}")
    assert r.status_code == 404 and r.json()["error"]["code"] == "SHARE_SESSION_NOT_FOUND"
    assert c.delete(f"/api/v1/share/sessions/{sid}").status_code == 404


def test_create_errors(api, config):
    c, ids = api
    r = c.post("/api/v1/share/sessions", json={"direction": "send", "file_ids": [999]})
    assert r.status_code == 404 and r.json()["error"]["code"] == "FILE_NOT_FOUND"
    r = c.post("/api/v1/share/sessions", json={"mode": "anywhere", "direction": "receive"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "ANYWHERE_UNAVAILABLE"
    assert c.post("/api/v1/share/sessions", json={"direction": "sideways"}).status_code == 422
    assert c.post("/api/v1/share/sessions", json={"direction": "send"}).status_code == 422
    r = c.post("/api/v1/share/sessions", json={"direction": "receive"})
    assert r.status_code == 201 and r.json()["save_folder"] == "Received" and r.json()["files"] == []
    sid = r.json()["id"]
    r = c.post(f"/api/v1/share/sessions/{sid}/files", json={"file_ids": [ids["b.txt"]]})
    assert r.status_code == 422
    assert c.delete("/api/v1/workspace").status_code == 200
    r = c.post("/api/v1/share/sessions", json={"direction": "receive"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "WORKSPACE_NOT_SET"


def test_allow_and_deny(api):
    c, ids = api
    ctx = c.app.state.ctx
    sid = c.post("/api/v1/share/sessions", json={"direction": "send", "file_ids": [ids["b.txt"]]}).json()["id"]
    sess = ctx.share.get(sid)
    for pid, label in (("p1", "Pixel 8"), ("p2", "iPhone"), ("p3", "Windows PC")):
        sess.peers[pid] = share_mod.Peer(pid, label, "192.168.1.30")
    assert c.post(f"/api/v1/share/sessions/{sid}/peers/nope/allow").status_code == 404
    assert c.post(f"/api/v1/share/sessions/{sid}/peers/p3/deny").status_code == 204
    assert c.post(f"/api/v1/share/sessions/{sid}/peers/p1/allow").status_code == 204
    peers = {p["id"]: p["status"] for p in c.get(f"/api/v1/share/sessions/{sid}").json()["peers"]}
    assert peers == {"p1": "allowed", "p2": "denied", "p3": "denied"}  # one device per share
    r = c.post(f"/api/v1/share/sessions/{sid}/peers/p2/allow")
    assert r.status_code == 422  # already declined


def test_transfers_history(api):
    c, _ = api
    ctx = c.app.state.ctx
    sess = ctx.share.create("lan", "receive", None, "h")
    peer = share_mod.Peer("p", "iPhone", None)
    done = ctx.share.start_transfer(sess, "a", peer, "a.jpg", 3)
    ctx.share.finish_transfer(sess, done, "done", saved_rel_path="Received/a.jpg")
    ctx.share.start_transfer(sess, "b", peer, "b.jpg", 9)  # still running
    page = c.get("/api/v1/share/transfers?limit=10").json()
    assert page["total"] == 2 and page["limit"] == 10
    assert set(page["items"][0]) >= {"id", "mode", "direction", "peer_label", "file_name", "size_bytes", "bytes_done",
                                     "status", "saved_rel_path", "file_id", "error", "started_at", "finished_at"}
    assert c.get("/api/v1/share/transfers?direction=send").json()["total"] == 0
    assert c.get("/api/v1/share/transfers?mode=lan&direction=receive").json()["total"] == 2
    assert c.get("/api/v1/share/transfers?mode=bluetooth").status_code == 422
    assert c.delete("/api/v1/share/transfers").status_code == 204
    left = c.get("/api/v1/share/transfers").json()
    assert left["total"] == 1 and left["items"][0]["status"] == "in_progress"


def test_openapi_lists_share_routes(api):
    c, _ = api
    paths = c.get("/openapi.json").json()["paths"]
    for p in ["/api/v1/share/network", "/api/v1/share/sessions", "/api/v1/share/sessions/{session_id}",
              "/api/v1/share/sessions/{session_id}/peers/{peer_id}/allow", "/api/v1/share/transfers",
              "/api/v1/share/events"]:
        assert p in paths, p


Addr = namedtuple("Addr", "family address netmask broadcast ptp")
Stat = namedtuple("Stat", "isup duplex speed mtu flags")


def test_lan_address_detection(monkeypatch):
    import psutil

    ifs = {
        "WLAN": [Addr(socket.AF_INET, "192.168.1.24", None, None, None), Addr(socket.AF_INET6, "fe80::1", None, None, None)],
        "Ethernet 2": [Addr(socket.AF_INET, "10.0.0.5", None, None, None)],
        "vEthernet (WSL)": [Addr(socket.AF_INET, "172.20.0.1", None, None, None)],
        "VirtualBox Host-Only Network": [Addr(socket.AF_INET, "192.168.56.1", None, None, None)],
        "Loopback Pseudo-Interface 1": [Addr(socket.AF_INET, "127.0.0.1", None, None, None)],
        "Ethernet 3": [Addr(socket.AF_INET, "169.254.3.3", None, None, None)],      # link-local: not private here
        "Cable (down)": [Addr(socket.AF_INET, "192.168.9.9", None, None, None)],
    }
    stats = {n: Stat(n != "Cable (down)", 0, 0, 1500, "") for n in ifs}
    monkeypatch.setattr(psutil, "net_if_addrs", lambda: ifs)
    monkeypatch.setattr(psutil, "net_if_stats", lambda: stats)
    addrs, preferred = share_mod.lan_addresses()
    assert addrs == ["192.168.1.24", "10.0.0.5"] and preferred in addrs
