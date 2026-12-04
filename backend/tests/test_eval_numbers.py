"""Scoring rules of scripts/eval_numbers.py (SS-1). The script is stdlib-only and lives outside the package, so it is
loaded by path; the live run against a backend is covered by test_eval_numbers_live."""

from __future__ import annotations

import importlib.util
import json
import socket
import sys
import threading
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "eval_numbers.py"
_spec = importlib.util.spec_from_file_location("eval_numbers", SCRIPT)
ev = importlib.util.module_from_spec(_spec)
sys.modules["eval_numbers"] = ev
_spec.loader.exec_module(ev)

CIT = [{"rel_path": "Gehalt/Lohnabrechnung_2024_03.pdf", "name": "Lohnabrechnung_2024_03.pdf"}]
CASE = {"id": "net", "q": "Nettogehalt März?", "expect": "2.345,67", "source": "Gehalt/Lohnabrechnung_2024_03.pdf",
        "reject": ["28.140,04"]}


@pytest.mark.parametrize("tok,want", [
    ("2.345,67", "2345.67"), ("2,345.67", "2345.67"), ("2345,67", "2345.67"), ("950,00", "950"), ("950", "950"),
    ("1.240", "1240"), ("7,90", "7.9"), ("207.40", "207.4"), ("1.299,00.", "1299"),
])
def test_canon(tok, want):
    assert ev.canon(tok) == want


def test_correct_by_value_any_spelling():
    for answer in ("Dein Nettogehalt beträgt 2.345,67 € [1].", "Net pay was 2,345.67 EUR.", "2345,67 Euro"):
        assert ev.judge(CASE, answer, CIT, exact=False).verdict == "correct"


def test_exact_mode_needs_german_spelling_and_whole_token():
    assert ev.judge(CASE, "Netto: 2.345,67 €", CIT, exact=True).verdict == "correct"
    assert ev.judge(CASE, "Net pay was 2,345.67 EUR.", CIT, exact=True).verdict == "wrong"
    assert not ev.exact_in("345,67", "2.345,67")
    assert not ev.exact_in("2.345,6", "2.345,67")
    assert ev.exact_in("2.345,67", "(2.345,67).")


def test_wrong_amount_reject_and_source():
    assert ev.judge(CASE, "Netto 2.100,00 € [1]", CIT, exact=False).verdict == "wrong"
    r = ev.judge(CASE, "Monat 2.345,67 €, Jahr 28.140,04 €", CIT, exact=False)
    assert (r.verdict, r.amount_ok, r.reject_hit) == ("wrong", True, ["28.140,04"])
    other = [{"rel_path": "Gehalt/Lohnabrechnung_2024_02.pdf", "name": "Lohnabrechnung_2024_02.pdf"}]
    r = ev.judge(CASE, "2.345,67 € [1]", other, exact=False)
    assert (r.verdict, r.source_ok) == ("wrong", False)
    assert ev.judge(CASE, "2.345,67 €", [], exact=False).verdict == "wrong"  # amount right but nothing cited


def test_source_matches_by_suffix_name_or_list_and_is_optional():
    assert ev.source_ok("Lohnabrechnung_2024_03.pdf", CIT)
    assert ev.source_ok("gehalt\\lohnabrechnung_2024_03.pdf", CIT)
    assert ev.source_ok(["x.pdf", "Lohnabrechnung_2024_03.pdf"], CIT)
    assert not ev.source_ok("Abrechnung_2024_03.pdf", CIT)  # suffix must be a whole path segment
    case = {k: v for k, v in CASE.items() if k != "source"}
    r = ev.judge(case, "2.345,67 €", [], exact=False)
    assert (r.verdict, r.source_ok) == ("correct", None)


def test_not_found():
    assert ev.judge(CASE, "Ich konnte dazu nichts in den indexierten Dateien finden.", [], False).verdict == "not found"
    assert ev.judge(CASE, "I could not find this in the indexed files.", [], False).verdict == "not found"
    assert ev.judge(CASE, "Das steht in der Lohnabrechnung.", CIT, False).verdict == "not found"


def test_list_of_expected_values():
    case = dict(CASE, expect=["2.345,67", "2.400,00"])
    assert ev.judge(case, "Auszahlung 2.400,00 € [1]", CIT, exact=False).verdict == "correct"


def test_example_file_is_valid_and_committed_path_allowed():
    cases = ev.load_cases(ev.EXAMPLE_FILE, None)
    assert len(cases) >= 5 and all(c["id"] and c["q"] and c["expect"] for c in cases)


def test_refuses_unignored_cases_file_in_repo(tmp_path):
    inside = ev.REPO_ROOT / "backend" / "tests" / "_eval_guard_tmp.json"
    inside.write_text(json.dumps({"cases": [{"q": "x", "expect": "1"}]}), encoding="utf-8")
    try:
        with pytest.raises(SystemExit, match="not git-ignored"):
            ev.load_cases(inside, None)
    finally:
        inside.unlink()
    outside = tmp_path / "payslips.json"
    outside.write_text(json.dumps({"cases": [{"q": "x", "expect": "1"}]}), encoding="utf-8")
    assert ev.load_cases(outside, None)[0]["id"] == "q01"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_eval_numbers_live(tmp_path, capsys):
    """End to end over real HTTP: backend + stub LLM + fixture workspace, then the script's main()."""
    import httpx
    import uvicorn

    from app.main import create_app
    from tests.conftest import TOKEN, auth, make_config, wait_for
    from tests.fixtures.make_fixtures import build_fixture_folder
    from tests.stub_llm import StubLLMServer

    ws = build_fixture_folder(tmp_path / "workspace")
    port = _free_port()
    with StubLLMServer() as llm:
        app = create_app(make_config(tmp_path / "app", llm_url=llm.url))
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            assert wait_for(lambda: server.started, 60)
            c = httpx.Client(base_url=f"http://127.0.0.1:{port}/api/v1", timeout=60)
            auth(c)
            assert wait_for(lambda: c.get("/health").json()["ready"], 60)
            assert c.post("/models/emb-test/activate").status_code == 200
            assert c.post("/models/llm-test/activate").status_code == 200
            assert c.put("/workspace", json={"root_path": str(ws)}).status_code == 200
            assert c.post("/index/start").status_code == 202

            def idle() -> bool:
                s = c.get("/index/status").json()
                return s["state"] == "idle" and s["pending"] == 0 and s["processing"] == 0 and s["indexed"] > 0

            assert wait_for(idle, 240), c.get("/index/status").json()

            cases = tmp_path / "cases.json"
            cases.write_text(json.dumps({"cases": [
                {"id": "rent", "q": "Mietvertrag Kaltmiete", "expect": "950,00",
                 "source": "Housing/Mietvertrag_2024.pdf"},
                {"id": "deposit", "q": "How much is the deposit?", "expect": "2.850,00"},
            ]}), encoding="utf-8")
            out = tmp_path / "res.json"
            rc = ev.main(["--cases", str(cases), "--port", str(port), "--token", TOKEN, "--out", str(out)])
            text = capsys.readouterr().out
            assert rc == 0, text
            res = json.loads(out.read_text(encoding="utf-8"))
            by_id = {r["id"]: r for r in res["results"]}
            assert by_id["rent"]["verdict"] == "correct", (by_id["rent"], text)
            assert by_id["deposit"]["verdict"] == "wrong"  # the stub always answers with the rent
            assert res["summary"]["correct"] == 1 and res["summary"]["model"] == "llm-test"
            assert "Score:   1/2 correct" in text
            assert c.get("/chat/sessions").json()["total"] == 0  # eval chats are cleaned up
        finally:
            server.should_exit = True
            thread.join(10)
