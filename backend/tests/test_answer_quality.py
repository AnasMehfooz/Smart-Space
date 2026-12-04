"""Answer quality on the synthetic payslip / invoice set (scripts/eval/synthetic.example.json), offline: hash
embedder and stub LLM, so it runs anywhere in about a minute.

What this covers: the fields read at index time, exact answers (SS-3) for key fields with no wrong amount, the
deterministic "not found" for a missing month, the month focus and month labels the model gets, and the amount
check that turns a made-up number into "not found". What the real model writes for the other questions needs the
GGUF models: run scripts/eval_numbers.py with the same cases file on a PC that has them.

Run with -s to see the per-question table.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services.chat import NOT_FOUND, number_set
from tests.conftest import auth, make_config, parse_sse, wait_for
from tests.fixtures.synthetic_docs import build_synthetic_folder
from tests.stub_llm import StubLLMServer

REPO = Path(__file__).resolve().parents[2]
CASES = json.loads((REPO / "scripts" / "eval" / "synthetic.example.json").read_text(encoding="utf-8"))["cases"]
BY_ID = {c["id"]: c for c in CASES}

_spec = importlib.util.spec_from_file_location("eval_numbers", REPO / "scripts" / "eval_numbers.py")
ev = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("eval_numbers", ev)
_spec.loader.exec_module(ev)

# Questions the stored fields must answer (SS-3). The others go to the model: their shop or employer name is not
# in the file (English question, German invoice), the field is ambiguous (two VAT rates), the question is negated,
# or it is not about a payslip or invoice field at all.
EXACT = {"p01-net-oct", "p02-gross-sep", "p03-tax-aug", "p04-tax-ytd-oct", "p05-payout-sep",
         "p06-payout-oct-employer", "p07-gross-ytd", "p08-health-oct", "p09-net-jan-en", "p10-gross-feb-en",
         "p11-no-march", "p12-no-dec-2025", "p13-cafe-payout", "p14-gross-ytd-sep", "p15-cafe-pension",
         "p16-church-sep", "p17-pension-aug", "p18-bluefin-gross-feb", "i01-elektro-total", "i02-elektro-vat",
         "i03-hosting-number", "i04-hosting-total", "i05-elektro-date", "i07-books-net", "i08-bike-total"}


def _idle(c) -> bool:
    s = c.get("/api/v1/index/status").json()
    return s["state"] == "idle" and s["pending"] == 0 and s["processing"] == 0 and s["summaries_pending"] == 0


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    base = tmp_path_factory.mktemp("synthetic")
    ws = base / "workspace"
    build_synthetic_folder(ws)
    with StubLLMServer() as llm:
        with TestClient(create_app(make_config(base / "app", llm_url=llm.url))) as c:
            auth(c)
            assert c.post("/api/v1/models/emb-test/activate").status_code == 200
            assert c.post("/api/v1/models/llm-test/activate").status_code == 200
            assert c.put("/api/v1/workspace", json={"root_path": str(ws)}).status_code == 200
            assert c.post("/api/v1/index/start").status_code == 202
            assert wait_for(lambda: _idle(c), timeout=240), c.get("/api/v1/index/status").json()
            yield c, llm


def ask(c, question: str) -> tuple[str, dict, list]:
    sid = c.post("/api/v1/chat/sessions", json={}).json()["id"]
    with c.stream("POST", f"/api/v1/chat/sessions/{sid}/messages", json={"content": question}) as r:
        events = parse_sse(r.iter_lines())
    text = "".join(d["t"] for e, d in events if e == "token")
    done = next(d for e, d in events if e == "done")
    cites = next((d["citations"] for e, d in events if e == "sources"), [])
    return text, done, cites


def _system_prompt(llm) -> str:
    return next(b["messages"][0]["content"] for b in reversed(llm.app.state.requests)
                if b["messages"] and b["messages"][0]["role"] == "system")


def _file_text(c, rel_path: str) -> str:
    fid = next(f["id"] for f in c.get("/api/v1/files?limit=200").json()["items"] if f["rel_path"] == rel_path)
    return "\n".join(ch["text"] for ch in c.get(f"/api/v1/files/{fid}/chunks?limit=50").json()["items"])


def test_every_expected_value_is_in_its_document(env):
    """Guards the cases file against drift from the generator: each expected value is in the cited file."""
    c, _ = env
    for case in CASES:
        if case.get("not_found"):
            continue
        sources = case["source"] if isinstance(case["source"], list) else [case["source"]]
        text = _file_text(c, sources[0])
        expects = case["expect"] if isinstance(case["expect"], list) else [case["expect"]]
        assert any((ev.is_text_value(e) and e in text) or (not ev.is_text_value(e) and ev.canon(e) in
                                                            {ev.canon(t) for t in ev._NUM.findall(text)})
                   for e in expects), (case["id"], sources[0])


def test_exact_answers_are_never_wrong(env):
    c, _ = env
    rows = []
    for case in CASES:
        text, done, cites = ask(c, case["q"])
        r = ev.judge(case, text, cites, exact=False)
        rows.append((case["id"], done.get("exact"), r.verdict, text))
        if case["id"] in EXACT:
            assert done["exact"] is True, (case["id"], text)
            assert r.verdict == "correct", (case["id"], text, r)
        else:
            assert done["exact"] is False, (case["id"], text)
    print("\nSynthetic set, offline (stub LLM: only the exact answers are meaningful)")
    for cid, exact, verdict, text in rows:
        print(f"  {cid:<26} {'exact' if exact else 'model':<6} {verdict:<9} {' '.join(text.split())[:100]}")
    exact_rows = [r for r in rows if r[1]]
    print(f"  exact answers: {len(exact_rows)}/{len(rows)}, correct "
          f"{sum(r[2] == 'correct' for r in exact_rows)}, wrong {sum(r[2] == 'wrong' for r in exact_rows)}")


def test_exact_answer_text_and_citation(env):
    c, _ = env
    text, done, cites = ask(c, "Wie hoch war der Auszahlungsbetrag im September 2026?")
    assert text == "Auszahlungsbetrag für September 2026: 2.611,46 € [1]."
    assert [x["rel_path"] for x in cites] == ["Gehalt/Brutto-Netto-Abrechnung_2026-09.pdf"]
    assert cites[0]["chunk_id"] and cites[0]["page"] == 1
    text, _, _ = ask(c, "Lohnsteuer kumuliert laut Abrechnung September 2026?")  # the file's label says "Jahr"
    assert text == "Lohnsteuer für 2026 bis einschließlich September (Jahreswert): 3.740,46 € („Lohnsteuer · Jahr“) [1]."
    text, _, _ = ask(c, "Wie hoch ist der Gesamtbetrag der Rechnung von Elektro Schmitz?")
    assert text == "Gesamtbetrag der Rechnung RE-2026-0412: 999,60 [1]."  # the invoice writes no currency
    text, _, cites = ask(c, "What was my net pay in October 2026?")  # two jobs in October: both, each cited
    assert text.startswith("Net pay for October 2026 (2 payslips):")
    assert "2.573,65 €" in text and "526,06 (" in text and len(cites) == 2
    text, _, _ = ask(c, "Gross and net pay in September and October 2026 at Rheinwerk?")
    assert all(v in text for v in ("4.350,00", "2.712,71", "4.030,00", "2.573,65")), text
    assert "31.480,00" not in text and "27.450,00" not in text  # never the year-to-date values


def test_missing_month_is_not_found_without_the_model(env):
    c, llm = env
    before = len(llm.app.state.requests)
    text, done, cites = ask(c, "Wie hoch war mein Netto im März 2026?")
    assert done["exact"] is True and cites == []
    assert text.startswith("Ich konnte keine Gehaltsabrechnung für März 2026") and "Oktober 2026" in text
    assert len(llm.app.state.requests) == before  # the model was not asked


def test_month_focus_keeps_other_months_out_of_the_prompt(env):
    c, llm = env
    # not a stored field, so the model answers; it must only see September's payslip, with its month in the label
    _, done, _ = ask(c, "Was steht in der Abrechnung für September 2026 zum Jobrad-Leasing?")
    assert done["exact"] is False
    system = _system_prompt(llm)
    assert "Brutto-Netto-Abrechnung_2026-09.pdf · payslip · month: September 2026" in system
    assert "Brutto-Netto-Abrechnung_2026-08.pdf" not in system and "Brutto-Netto-Abrechnung_2026-10.pdf" not in system


def test_model_questions_get_the_value_in_the_prompt(env):
    """For questions the fields do not answer, the right value reaches the model (retrieval recall on this set)."""
    c, llm = env
    missed, asked = [], 0
    for case in CASES:
        if case["id"] in EXACT or case.get("not_found"):
            continue
        asked += 1
        ask(c, case["q"])
        system = _system_prompt(llm)
        expects = case["expect"] if isinstance(case["expect"], list) else [case["expect"]]
        if not any(ev.canon(e) in {ev.canon(t) for t in ev._NUM.findall(system)} for e in expects):
            missed.append(case["id"])
    print(f"\nvalue in the model's sources: {asked - len(missed)}/{asked}; missed: {missed}")
    # keyword search alone (the hash test embedder has no meaning): English questions about German invoices are
    # found through the EN/DE money words ("VAT" -> "MwSt", "electrician" -> "Elektro")
    assert missed == [], missed


def test_made_up_amount_becomes_not_found(env):
    c, llm = env
    before = sum(1 for b in llm.app.state.requests if b["messages"] and b["messages"][0]["role"] == "system")
    text, done, cites = ask(c, "UNKNOWN_NUMBERS Wie hoch ist die Kaltmiete im Mietvertrag?")
    after = sum(1 for b in llm.app.state.requests if b["messages"] and b["messages"][0]["role"] == "system")
    assert text == NOT_FOUND["de"] and cites == [] and done["exact"] is False
    assert after == before + 2  # one retry with the grounding hint, then "not found"
    assert "quote every amount exactly" in _system_prompt(llm)
    assert number_set(text) == set()


def test_purge_removes_stored_amounts(env):
    c, _ = env
    db = c.app.state.ctx.db
    assert db.scalar("SELECT COUNT(*) FROM doc_fields") > 0
    fid = db.scalar("SELECT file_id FROM doc_info WHERE kind = 'payslip' LIMIT 1")
    c.app.state.ctx.purge._purge_files([fid])
    assert db.scalar("SELECT COUNT(*) FROM doc_fields WHERE file_id = ?", (fid,)) == 0
