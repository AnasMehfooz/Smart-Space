"""End to end over real sockets (BE-70 M6): the backend on uvicorn, /share/events read as a live SSE stream while a
"device" uses the share server's real port; history in /share/transfers; the shares purge scope."""

import json
import threading
import time

import httpx
import pytest
import uvicorn

from app.config import free_port
from app.main import create_app
from app.services import share as share_mod
from tests.conftest import TOKEN
from tests.share_utils import add_file_rows

H = {"Authorization": f"Bearer {TOKEN}"}


class Backend:
    def __init__(self, config):
        config.port = free_port()
        self.app = create_app(config)
        self.server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=config.port, log_config=None,
                                                    lifespan="on", log_level="error"))
        self.url = f"http://127.0.0.1:{config.port}/api/v1"
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.time() + 30
        while not self.server.started and time.time() < deadline:
            time.sleep(0.05)
        assert self.server.started
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(15)


class EventReader(threading.Thread):
    """Reads /share/events as the frontend does (fetch streaming with the token header)."""

    def __init__(self, url):
        super().__init__(daemon=True)
        self.url, self.events, self.ready, self.stop = url, [], threading.Event(), threading.Event()

    def run(self):
        with httpx.stream("GET", f"{self.url}/share/events", headers=H, timeout=None) as r:
            assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
            self.ready.set()
            ev = None
            for line in r.iter_lines():
                if self.stop.is_set():
                    return
                if line.startswith("event:"):
                    ev = line[6:].strip()
                elif line.startswith("data:") and ev:
                    self.events.append((ev, json.loads(line[5:])))

    def wait_for(self, name, timeout=10, **match):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for e, d in self.events:
                if e == name and all(d.get(k) == v for k, v in match.items()):
                    return d
            time.sleep(0.05)
        raise AssertionError(f"no {name} {match} in {[e for e, _ in self.events]}")


@pytest.fixture
def live(config, tmp_path, monkeypatch):
    monkeypatch.setattr(share_mod, "lan_addresses", lambda: (["127.0.0.1"], "127.0.0.1"))
    root = tmp_path / "ws"
    root.mkdir()
    with Backend(config) as be:
        api = httpx.Client(base_url=be.url, headers=H, timeout=30)
        assert api.put("/workspace", json={"root_path": str(root)}).status_code == 200
        ctx = be.app.state.ctx
        ctx.share.wrong_code_delay = 0
        reader = EventReader(be.url)
        reader.start()
        assert reader.ready.wait(10)
        yield api, ctx, root, reader
        reader.stop.set()
        api.close()


def test_receive_and_send_with_live_events(live):
    api, ctx, root, reader = live
    # --- receive: a phone sends 2 files to this PC
    s = api.post("/share/sessions", json={"direction": "receive"}).json()
    phone = httpx.Client(base_url=s["url"].rsplit("/s/", 1)[0], timeout=30,
                         headers={"User-Agent": "Mozilla/5.0 (Linux; Android 14; Pixel 8)"})
    slug = s["url"].rsplit("/", 1)[-1]
    assert phone.get(f"/s/{slug}").status_code == 200
    assert phone.post(f"/s/{slug}/auth", json={"key": s["qr_url"].split("#k=")[1]}).status_code == 200
    peer = reader.wait_for("peer_joined", session_id=s["id"])["peer"]
    assert peer["label"] == "Pixel 8" and peer["status"] == "waiting_approval"
    data = bytes(range(256)) * 40_000  # ~10 MB: three 4 MB chunks
    files = [{"name": "Garden.mp4", "size_bytes": len(data), "last_modified": 1_700_000_000_000},
             {"name": "../note.txt", "size_bytes": 2}]
    assert phone.post(f"/s/{slug}/offer", json={"files": files}).json()["status"] == "waiting_approval"
    offer = reader.wait_for("offer", session_id=s["id"])
    assert offer["total_bytes"] == len(data) + 2 and offer["files"][1]["name"] == "note.txt"
    assert api.post(f"/share/sessions/{s['id']}/peers/{peer['id']}/allow").status_code == 204
    uploads = {u["name"]: u for u in phone.get(f"/s/{slug}/state").json()["uploads"]}
    uid = uploads["Garden.mp4"]["upload_id"]
    for off in range(0, len(data), 4 * 1024 * 1024):
        r = phone.put(f"/s/{slug}/uploads/{uid}?offset={off}", content=data[off:off + 4 * 1024 * 1024])
        assert r.status_code == 200, r.text
    phone.put(f"/s/{slug}/uploads/{uploads['note.txt']['upload_id']}?offset=0", content=b"hi")
    done = reader.wait_for("transfer_done", session_id=s["id"], saved_rel_path="Received/Garden.mp4")
    started = reader.wait_for("transfer_started", transfer_id=done["transfer_id"])
    assert started["direction"] == "receive" and started["peer_label"] == "Pixel 8" and started["mode"] == "lan"
    assert started["file_name"] == "Garden.mp4" and started["size_bytes"] == len(data)
    progress = [d for e, d in reader.events if e == "transfer_progress" and d["transfer_id"] == done["transfer_id"]]
    assert progress and progress[-1]["bytes_done"] == len(data)
    assert (root / "Received" / "Garden.mp4").read_bytes() == data
    assert (root / "Received" / "note.txt").read_bytes() == b"hi"
    assert api.delete(f"/share/sessions/{s['id']}").status_code == 204
    reader.wait_for("session_closed", session_id=s["id"])

    # --- send: the received file goes back out to a second PC that types the code
    ids = add_file_rows(ctx, root, {"Received/Garden.mp4": None})
    s2 = api.post("/share/sessions", json={"direction": "send", "file_ids": [ids["Received/Garden.mp4"]]}).json()
    pc = httpx.Client(base_url=s2["url"].rsplit("/s/", 1)[0], timeout=30,
                      headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    slug2 = s2["url"].rsplit("/", 1)[-1]
    assert pc.post(f"/s/{slug2}/auth", json={"code": s2["code"]}).status_code == 200
    peer2 = reader.wait_for("peer_joined", session_id=s2["id"])["peer"]
    assert peer2["label"] == "Windows PC"
    assert pc.get(f"/s/{slug2}/files/0").status_code == 403
    api.post(f"/share/sessions/{s2['id']}/peers/{peer2['id']}/allow")
    part1 = pc.get(f"/s/{slug2}/files/0", headers={"Range": "bytes=0-4999999"})
    assert part1.status_code == 206
    rest = pc.get(f"/s/{slug2}/files/0", headers={"Range": "bytes=5000000-", "If-Range": part1.headers["etag"]})
    assert rest.status_code == 206 and part1.content + rest.content == data
    sent = reader.wait_for("transfer_done", session_id=s2["id"])
    assert sum(1 for e, d in reader.events if e == "transfer_started" and d["session_id"] == s2["id"]) == 1

    # --- history, then purge
    hist = api.get("/share/transfers").json()
    assert hist["total"] == 3 and hist["items"][0]["id"] == sent["transfer_id"]  # newest first
    assert {i["direction"] for i in hist["items"]} == {"send", "receive"}
    assert all(i["status"] == "done" for i in hist["items"])
    assert api.get("/share/transfers?direction=receive").json()["total"] == 2
    r = api.post("/privacy/purge", json={"scope": "shares", "confirm": True})
    assert r.status_code == 200 and r.json()["items_deleted"] == 3
    assert api.get("/share/transfers").json()["total"] == 0
    assert (root / "Received" / "Garden.mp4").exists()  # purge never touches files
    assert api.get("/privacy/audit").json()["items"][0]["scope"] == "shares"
    api.delete(f"/share/sessions/{s2['id']}")
    assert not ctx.share.server_running
