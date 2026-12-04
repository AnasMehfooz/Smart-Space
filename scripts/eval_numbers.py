"""Answer-quality eval for amounts (SS-1): ask a fixed list of questions against a running backend and check
each answer for the expected amount and the expected source file.

The questions live in a private JSON file that is NEVER committed (real payslips). Default location:
    Windows: %LOCALAPPDATA%\\SmartSpaceEval\\payslips.json
    other:   ~/.local/share/SmartSpaceEval/payslips.json
Override with --cases or SS_EVAL_CASES. Format: see scripts/eval/payslips.example.json (made-up values that match
the fixture/demo workspace, so it also works as a smoke test).

Usage (backend running, e.g. scripts/dev_backend.ps1):
    python scripts/eval_numbers.py                       # private payslip set, port 8765, token "dev"
    python scripts/eval_numbers.py --port 8800 --token dev --cases scripts/eval/payslips.example.json
    python scripts/eval_numbers.py --compare <older results json>   # per-question diff against an earlier run

Standard library only, so any Python >= 3.10 runs it. Every run writes a results JSON (it holds the answers, so it
goes to the private eval folder, not the repo).

Verdicts per question:
    correct    the expected amount is in the answer, no "reject" amount is, and (if given) the expected file is cited
    wrong      the answer names other amounts, a reject amount, or cites the wrong file
    not found  the model refused or the answer holds no amount at all
    error      the backend returned an error event or the request failed
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_FILE = REPO_ROOT / "scripts" / "eval" / "payslips.example.json"


def private_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return Path(base) / "SmartSpaceEval" if base else Path.home() / ".local" / "share" / "SmartSpaceEval"


# --- matching ---------------------------------------------------------------------------------------------------
# Same number reading as app.services.chat.canon_number, minus the "too common" filter: an expected amount is
# always meaningful here. Kept local so this script needs no backend imports.

_NUM = re.compile(r"\d[\d.,]*\d|\d")
_REFUSAL = re.compile(
    r"could(?: not|n[’']t) find|can(?:not|[’']t) find|unable to find|no (?:information|files?|mention) "
    r"(?:about|on|of|related)|not (?:in|found in|mentioned in) the (?:indexed|provided)|nicht (?:finden|gefunden)"
    r"|keine .{0,80}? (?:finden|gefunden)|nichts .{0,60}? (?:finden|gefunden)|install a language model"
    r"|installiere ein sprachmodell",
    re.IGNORECASE,
)


def canon(token: str) -> str | None:
    """'2.345,67' / '2,345.67' / '2345,67' -> '2345.67'; '950,00' / '950' -> '950'; '1.240' -> '1240'."""
    t = token.strip(".,")
    if not t:
        return None
    if "." in t and "," in t:
        dec, thou = (".", ",") if t.rfind(".") > t.rfind(",") else (",", ".")
        t = t.replace(thou, "").replace(dec, ".")
    elif "." in t or "," in t:
        sep = "." if "." in t else ","
        parts = t.split(sep)
        t = t.replace(sep, "") if len(parts) > 2 or len(parts[1]) == 3 else t.replace(sep, ".")
    try:
        v = float(t)
    except ValueError:
        return None
    return f"{v:.2f}".rstrip("0").rstrip(".")


def amounts_in(text: str) -> set[str]:
    return {c for c in (canon(t) for t in _NUM.findall(text or "")) if c}


def exact_in(expected: str, text: str) -> bool:
    """The expected spelling as a whole number token (so '345,67' does not match inside '2.345,67')."""
    return re.search(rf"(?<![\d.,]){re.escape(expected)}(?![\d]|[.,]\d)", text or "") is not None


def _norm_path(p: str) -> str:
    return p.replace("\\", "/").strip("/").lower()


def source_ok(expected: str | list[str] | None, citations: list[dict]) -> bool | None:
    if not expected:
        return None
    wanted = [_norm_path(e) for e in ([expected] if isinstance(expected, str) else expected)]
    for c in citations:
        rel = _norm_path(c.get("rel_path") or "")
        name = (c.get("name") or "").lower()
        if any(rel == w or rel.endswith("/" + w) or name == w for w in wanted):
            return True
    return False


@dataclass
class Result:
    id: str
    q: str
    expect: list[str]
    verdict: str = "error"
    amount_ok: bool = False
    source_ok: bool | None = None
    reject_hit: list[str] = field(default_factory=list)
    answer: str = ""
    cited: list[str] = field(default_factory=list)
    took_ms: int | None = None
    error: str | None = None


def judge(case: dict, answer: str, citations: list[dict], exact: bool) -> Result:
    expect = case["expect"] if isinstance(case["expect"], list) else [case["expect"]]
    r = Result(id=str(case.get("id", "")), q=case["q"], expect=expect, answer=answer,
               cited=[c.get("rel_path") or c.get("name") or "?" for c in citations])
    found = amounts_in(answer)
    if exact:
        r.amount_ok = any(exact_in(e, answer) for e in expect)
        r.reject_hit = [x for x in case.get("reject", []) if exact_in(x, answer)]
    else:
        r.amount_ok = any(canon(e) in found for e in expect)
        r.reject_hit = [x for x in case.get("reject", []) if canon(x) in found]
    r.source_ok = source_ok(case.get("source"), citations)
    if not r.amount_ok and (_REFUSAL.search(answer) or not found):
        r.verdict = "not found"
    elif r.amount_ok and not r.reject_hit and r.source_ok is not False:
        r.verdict = "correct"
    else:
        r.verdict = "wrong"
    return r


# --- backend client -----------------------------------------------------------------------------------------------

class Backend:
    def __init__(self, base: str, token: str, timeout: float):
        self.base = base.rstrip("/") + "/api/v1"
        self.token = token
        self.timeout = timeout

    def _req(self, method: str, path: str, body: Any = None, accept: str = "application/json"):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json", "Accept": accept})
        return urllib.request.urlopen(req, timeout=self.timeout)

    def call(self, method: str, path: str, body: Any = None) -> Any:
        with self._req(method, path, body) as r:
            raw = r.read()
        return json.loads(raw) if raw else None

    def sse(self, path: str, body: Any) -> Iterator[tuple[str, dict]]:
        with self._req("POST", path, body, accept="text/event-stream") as r:
            event = None
            for raw in r:
                line = raw.decode("utf-8").rstrip("\r\n")
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:") and event:
                    yield event, json.loads(line[5:].strip())
                    if event == "done":
                        return
                elif not line:
                    event = None


def http_error(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        try:
            err = json.loads(e.read()).get("error", {})
            return f"HTTP {e.code} {err.get('code', '')}: {err.get('message', '')}".strip()
        except Exception:
            return f"HTTP {e.code}"
    return f"{e.__class__.__name__}: {e}"


def wait_llm_ready(be: Backend, timeout: float) -> dict:
    """Start the LLM up front so the first question's time is not the model load."""
    st = be.call("GET", "/models/llm/status")
    if st.get("state") != "ready":
        try:
            be.call("POST", "/models/llm/start")
        except urllib.error.HTTPError as e:
            raise SystemExit(f"Cannot start the language model: {http_error(e)}")
        deadline = time.monotonic() + timeout
        while st.get("state") != "ready":
            if st.get("state") == "error" or time.monotonic() > deadline:
                raise SystemExit(f"Language model not ready: {st.get('state')} {st.get('error') or ''}".strip())
            time.sleep(1)
            st = be.call("GET", "/models/llm/status")
    return st


def ask(be: Backend, case: dict, exact: bool, keep: bool) -> tuple[Result, str | None]:
    session = be.call("POST", "/chat/sessions", {"title": f"eval {case.get('id', '')}".strip()})
    answer, citations, model, took, err = "", [], None, None, None
    try:
        body: dict[str, Any] = {"content": case["q"]}
        if case.get("filters"):
            body["filters"] = case["filters"]
        for ev, data in be.sse(f"/chat/sessions/{session['id']}/messages", body):
            if ev == "meta":
                model = data.get("model_id")
            elif ev == "token":
                answer += data.get("t", "")
            elif ev == "sources":
                citations = data.get("citations", [])
            elif ev == "error":
                err = f"{data.get('code')}: {data.get('message')}"
            elif ev == "done":
                took = data.get("took_ms")
    except Exception as e:  # network / HTTP error: record it and move on to the next question
        err = http_error(e)
    finally:
        if not keep:
            try:
                be.call("DELETE", f"/chat/sessions/{session['id']}")
            except Exception:
                pass
    r = judge(case, answer, citations, exact)
    r.took_ms = took
    if err:
        r.verdict, r.error = "error", err
    return r, model


# --- output -------------------------------------------------------------------------------------------------------

MARK = {"correct": "OK", "wrong": "WRONG", "not found": "NOT FOUND", "error": "ERROR"}


def _yn(v: bool | None) -> str:
    return "-" if v is None else ("yes" if v else "no")


def _cut(s: str, n: int) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def print_table(results: list[Result], verbose: bool) -> None:
    w_id = max([len("id")] + [len(r.id) for r in results])
    print(f"{'#':>3}  {'id':<{w_id}}  {'result':<9}  {'amount':<6}  {'source':<6}  {'time s':>6}  question")
    print("-" * (52 + w_id))
    for i, r in enumerate(results, 1):
        t = f"{r.took_ms / 1000:.1f}" if r.took_ms is not None else "-"
        print(f"{i:>3}  {r.id:<{w_id}}  {MARK[r.verdict]:<9}  {_yn(r.amount_ok):<6}  {_yn(r.source_ok):<6}  "
              f"{t:>6}  {_cut(r.q, 60)}")
        if verbose or r.verdict != "correct":
            detail = r.error or _cut(r.answer, 140)
            print(f"{'':>5}expected {' | '.join(r.expect)}"
                  + (f"  (also named reject {', '.join(r.reject_hit)})" if r.reject_hit else "")
                  + (f"  cited {', '.join(r.cited)}" if r.cited else "  cited nothing"))
            print(f"{'':>5}> {detail}")


def summarize(results: list[Result], model: str | None, llm: dict) -> dict:
    n = len(results)
    count = {v: sum(r.verdict == v for r in results) for v in MARK}
    times = [r.took_ms for r in results if r.took_ms is not None and r.verdict != "error"]
    return {
        "model": model, "device": llm.get("device"), "backend": llm.get("backend"), "ctx": llm.get("ctx"),
        "n": n, "correct": count["correct"], "wrong": count["wrong"], "not_found": count["not found"],
        "errors": count["error"], "source_ok": sum(r.source_ok is True for r in results),
        "median_s": round(statistics.median(times) / 1000, 2) if times else None,
    }


def print_summary(s: dict) -> None:
    print()
    print(f"Model:   {s['model'] or '(none active)'}  [{s['backend'] or '?'} / {s['device'] or '?'}, ctx {s['ctx']}]")
    print(f"Score:   {s['correct']}/{s['n']} correct   {s['wrong']} wrong   {s['not_found']} not found   "
          f"{s['errors']} errors")
    print(f"Source:  {s['source_ok']}/{s['n']} cited the expected file")
    print(f"Median:  {s['median_s']} s per answer" if s["median_s"] is not None else "Median:  -")


def print_compare(results: list[Result], old_path: Path) -> None:
    old = json.loads(old_path.read_text(encoding="utf-8"))
    before = {r["id"] or r["q"]: r["verdict"] for r in old["results"]}
    print(f"\nCompared with {old_path.name} ({old['summary'].get('model')}, "
          f"{old['summary']['correct']}/{old['summary']['n']}):")
    changed = False
    for r in results:
        b = before.get(r.id or r.q)
        if b is not None and b != r.verdict:
            changed = True
            sign = "+" if r.verdict == "correct" else ("-" if b == "correct" else "~")
            print(f"  {sign} {r.id or _cut(r.q, 50)}: {b} -> {r.verdict}")
    if not changed:
        print("  no per-question changes")


# --- main ---------------------------------------------------------------------------------------------------------

def guard_private(path: Path) -> None:
    """A cases file inside the repo must be the committed example or git-ignored; real payslips must never be staged."""
    try:
        path.resolve().relative_to(REPO_ROOT)
    except ValueError:
        return
    if path.resolve() == EXAMPLE_FILE:
        return
    ignored = subprocess.run(["git", "-C", str(REPO_ROOT), "check-ignore", "-q", str(path.resolve())],
                             capture_output=True).returncode == 0
    if not ignored:
        raise SystemExit(f"Refusing to use {path}: it is inside the repository and not git-ignored. "
                         f"Keep private eval data in {private_dir()}.")


def load_cases(path: Path, only: set[str] | None) -> list[dict]:
    if not path.is_file():
        raise SystemExit(f"No eval file at {path}.\nCopy {EXAMPLE_FILE.relative_to(REPO_ROOT)} there and fill in "
                         f"your own questions, or pass --cases.")
    guard_private(path)
    cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
    for i, c in enumerate(cases, 1):
        if "q" not in c or "expect" not in c:
            raise SystemExit(f"Case {i} in {path} needs 'q' and 'expect'.")
        c.setdefault("id", f"q{i:02d}")
    if only:
        cases = [c for c in cases if c["id"] in only]
    return cases


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--cases", type=Path, default=Path(os.environ.get("SS_EVAL_CASES") or private_dir() / "payslips.json"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("SS_PORT", 8765)))
    ap.add_argument("--token", default=os.environ.get("SS_TOKEN", "dev"))
    ap.add_argument("--only", help="comma-separated case ids")
    ap.add_argument("--exact", action="store_true",
                    help="match the expected string as written (e.g. '2.345,67') instead of by value")
    ap.add_argument("--timeout", type=float, default=300, help="seconds per answer and for the model to start")
    ap.add_argument("--keep-sessions", action="store_true", help="keep the eval chats in the app")
    ap.add_argument("--out", type=Path, help="results JSON path (default: private eval folder)")
    ap.add_argument("--compare", type=Path, help="earlier results JSON to diff against")
    ap.add_argument("-v", "--verbose", action="store_true", help="print every answer, not just the misses")
    args = ap.parse_args(argv)

    cases = load_cases(args.cases, set(args.only.split(",")) if args.only else None)
    if not cases:
        raise SystemExit("No cases selected.")
    be = Backend(f"http://{args.host}:{args.port}", args.token, args.timeout)
    try:
        health = be.call("GET", "/health")
    except Exception as e:
        raise SystemExit(f"Backend not reachable at {be.base}: {http_error(e)}")
    if not health.get("ready"):
        raise SystemExit("Backend is up but not ready yet; try again in a few seconds.")
    llm = wait_llm_ready(be, args.timeout)

    print(f"{len(cases)} questions from {args.cases} -> {be.base}  (match: {'exact string' if args.exact else 'value'})\n")
    results, model = [], llm.get("model_id")
    for case in cases:
        r, m = ask(be, case, args.exact, args.keep_sessions)
        model = m or model
        results.append(r)
        print(f"  {len(results):>2}/{len(cases)} {MARK[r.verdict]:<9} {case['id']}", file=sys.stderr, flush=True)
    print(file=sys.stderr)

    print_table(results, args.verbose)
    summary = summarize(results, model, llm)
    print_summary(summary)
    if args.compare:
        print_compare(results, args.compare)

    out = args.out or private_dir() / "results" / f"{datetime.now():%Y%m%d-%H%M%S}-{(model or 'none').replace('/', '_')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"cases_file": str(args.cases), "exact": args.exact, "summary": summary,
                               "results": [asdict(r) for r in results]}, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print(f"\nResults: {out}")
    return 0 if summary["errors"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
