"""Exact answers for key fields (SS-3).

A small model picks the wrong number from a payslip (year to date instead of this month, net pay instead of the
payout, another month's payslip). For the questions people ask most ("What was my net pay in October?", "How much is
the invoice?") the number comes from code instead:

1. At extraction time `extract_facts` reads a few fields per payslip (gross, net, payout, taxes, social insurance:
   this month and year to date) and invoice (total, net, VAT, number, date), with the month each page is about.
   It uses the "row · column: value" lines of the PDF reader (SS-2) and lines like "Gesamtbetrag 999,60 €".
   A field whose best lines disagree is left out: no value is better than a guessed one.
2. At chat time `FactService.answer` matches the question (English and German) to a field and a month. If exactly
   one reading fits, the answer is written from a template with the value as the file writes it and a citation;
   the model is not asked. Anything less clear (why/compare questions, relative dates, an unknown employer or
   shop name, a field that is missing) falls back to the normal chat.
3. For the normal chat, `FactService.focus` drops passages of payslips and invoices of another month than the one
   asked for, and brings in the asked month's file when search ranked it too low.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterable

from app.logging_setup import get_logger

if TYPE_CHECKING:
    from app.context import AppContext

log = get_logger("facts")

FACTS_VERSION = 1
MAX_ITEMS = 4  # more matching values than this: let the model summarise instead of a long list
INJECT_FILES = 2
INJECT_CHUNKS_PER_FILE = 2

# ---- months ----------------------------------------------------------------------------------------------------

MONTH_EN = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
            "November", "December"]
MONTH_DE = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
            "November", "Dezember"]
_MONTH_FULL: dict[str, int] = {}
for _i, (_en, _de) in enumerate(zip(MONTH_EN, MONTH_DE), start=1):
    _MONTH_FULL[_en.lower()] = _i
    _MONTH_FULL[_de.lower()] = _i
_MONTH_FULL.update({"maerz": 3, "jänner": 1, "jaenner": 1})
_MONTH_ABBR = {"jan": 1, "feb": 2, "mär": 3, "mrz": 3, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9,
               "sept": 9, "okt": 10, "oct": 10, "nov": 11, "dez": 12, "dec": 12}
_MONTH_ALL = {**_MONTH_ABBR, **_MONTH_FULL}
_MONTH_ALT = "|".join(sorted((re.escape(m) for m in _MONTH_ALL), key=len, reverse=True))
_FULL_ALT = "|".join(sorted((re.escape(m) for m in _MONTH_FULL), key=len, reverse=True))
_YEAR = r"(?:19|20)\d{2}"

# "Oktober 2026", "Okt. 2026", "October, 2026"
_MONTH_YEAR = re.compile(rf"(?<![^\W\d_])({_MONTH_ALT})\.?,?\s+({_YEAR})(?!\d)", re.IGNORECASE)
_NUM_MONTH_YEAR = re.compile(rf"(?<![\d./])(0?[1-9]|1[0-2])[./]({_YEAR})(?![\d.])")
_ISO_MONTH = re.compile(rf"(?<!\d)({_YEAR})-(0[1-9]|1[0-2])(?!\d)")
_DMY = re.compile(rf"(?<![\d.])(\d{{1,2}})\.\s?(\d{{1,2}})\.\s?({_YEAR})(?!\d)")
_RANGE = re.compile(rf"(?<![\d.])(\d{{1,2}})\.(\d{{1,2}})\.({_YEAR})\s*(?:-|–|bis|to)\s*(\d{{1,2}})\.(\d{{1,2}})\.({_YEAR})")
_PERIOD_LABEL = re.compile(
    r"(?:abrechnungs(?:monat|zeitraum|periode)|abrechnung(?:\s+der\s+brutto\s*/\s*netto-?bezüge)?\s+für|"
    r"lohnabrechnung|gehaltsabrechnung|entgeltabrechnung|verdienstabrechnung|pay(?:ment)?\s+period|"
    r"period(?:\s+ending)?|pay\s+date|zeitraum|abrechnungsmonat|monat|month|für)\s*[:.]?\s*$", re.IGNORECASE)
_INVOICE_DATE_LABEL = re.compile(
    r"(?:rechnungs\s?datum|invoice\s+date|date\s+of\s+issue|issue\s+date|ausstellungsdatum|^\s*datum|^\s*date)"
    r"\s*[:.]?\s*$", re.IGNORECASE)
_NOT_INVOICE_DATE = re.compile(r"fällig|due|liefer|leistung|delivery|zahlbar|payable|geburt|eintritt", re.IGNORECASE)


def period_key(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def period_text(period: str | None, lang: str) -> str:
    if not period:
        return ""
    y, m = int(period[:4]), int(period[5:7])
    return f"{(MONTH_DE if lang == 'de' else MONTH_EN)[m - 1]} {y}"


def _month_of(word: str) -> int | None:
    return _MONTH_ALL.get(word.lower().rstrip("."))


def page_period(text: str) -> str | None:
    """The month a payslip or invoice page is about, or None when unclear. A month next to a label ("Abrechnungs-
    monat", "Pay period", "Rechnungsdatum") counts most; the most frequent "Oktober 2026" wins otherwise. Plain dates
    without a label (entry date, birth date) do not count."""
    votes: dict[str, int] = {}

    def vote(year: int, month: int, start: int, weight: int, labelled: int) -> None:
        if not 1 <= month <= 12:
            return
        before = text[max(0, start - 60):start]
        lab = _PERIOD_LABEL.search(before) or _INVOICE_DATE_LABEL.search(before.split("\n")[-1])
        if lab and not _NOT_INVOICE_DATE.search(before.split("\n")[-1]):
            weight = labelled
        k = period_key(year, month)
        votes[k] = votes.get(k, 0) + weight

    for m in _RANGE.finditer(text):
        if m.group(2) == m.group(5) and m.group(3) == m.group(6):
            vote(int(m.group(3)), int(m.group(2)), m.start(), 4, 6)
    for m in _MONTH_YEAR.finditer(text):
        mon = _month_of(m.group(1))
        if mon:
            vote(int(m.group(2)), mon, m.start(), 2, 6)
    for m in _NUM_MONTH_YEAR.finditer(text):
        vote(int(m.group(2)), int(m.group(1)), m.start(), 1, 5)
    for m in _ISO_MONTH.finditer(text):
        vote(int(m.group(1)), int(m.group(2)), m.start(), 1, 5)
    for m in _DMY.finditer(text):  # only labelled dates (Rechnungsdatum: 12.03.2026)
        vote(int(m.group(3)), int(m.group(2)), m.start(), 0, 5)
    votes = {k: v for k, v in votes.items() if v > 0}
    if not votes:
        return None
    best = max(votes.values())
    top = [k for k, v in votes.items() if v == best]
    return top[0] if len(top) == 1 else None


_NAME_ISO = re.compile(r"(?<!\d)(20\d{2})[-_. ]?(0[1-9]|1[0-2])(?!\d)")
_NAME_MY = re.compile(r"(?<!\d)(0?[1-9]|1[0-2])[-_. ](20\d{2})(?!\d)")


def name_period(name: str) -> str | None:
    """Brutto-Netto-Abrechnung-Oktober-2026.pdf, 2026-10_Gehalt.pdf, Lohn_10_2026.pdf -> 2026-10."""
    stem = name.rsplit(".", 1)[0]
    words = re.split(r"[^\wäöüÄÖÜ]+", stem)
    years = [w for w in words if re.fullmatch(r"20\d{2}", w)]
    months = [_MONTH_FULL.get(w.lower()) or (_MONTH_ABBR.get(w.lower()) if len(w) >= 3 else None) for w in words]
    months = [m for m in months if m]
    if len(set(months)) == 1 and len(set(years)) == 1:
        return period_key(int(years[0]), months[0])
    for rx, yi, mi in ((_NAME_ISO, 1, 2), (_NAME_MY, 2, 1)):
        found = {(int(m.group(yi)), int(m.group(mi))) for m in rx.finditer(stem)}
        if len(found) == 1:
            return period_key(*found.pop())
    return None


def date_period(value: str) -> str | None:
    m = _DMY.search(value)
    if m:
        return period_key(int(m.group(3)), int(m.group(2))) if 1 <= int(m.group(2)) <= 12 else None
    m = re.search(rf"({_YEAR})-(0[1-9]|1[0-2])-\d{{2}}", value)
    if m:
        return period_key(int(m.group(1)), int(m.group(2)))
    m = _MONTH_YEAR.search(value) or re.search(rf"({_MONTH_ALT})\.?\s+\d{{1,2}},?\s+({_YEAR})", value, re.IGNORECASE)
    if m and _month_of(m.group(1)):
        return period_key(int(m.group(2)), _month_of(m.group(1)))
    return None


# ---- document kind ---------------------------------------------------------------------------------------------

_PAYSLIP_DOC = re.compile(
    r"brutto\s*[/-]\s*netto|lohnabrechnung|gehaltsabrechnung|entgeltabrechnung|verdienstabrechnung|"
    r"bezügeabrechnung|abrechnung der brutto|payslip|pay slip|pay statement|salary statement|earnings statement|"
    r"pay advice|wage slip|lohnzettel|gehaltszettel", re.IGNORECASE)
_INVOICE_DOC = re.compile(r"(?<![^\W\d_])(?:rechnung|invoice|tax invoice|faktura)(?![^\W\d_])|rechnungs(?:nummer|nr|datum|betrag)",
                          re.IGNORECASE)


def doc_kind(text: str, name: str) -> str:
    head = f"{name}\n{text[:3000]}"
    if _PAYSLIP_DOC.search(head):
        return "payslip"
    if _INVOICE_DOC.search(f"{name}\n{text[:1200]}"):
        return "invoice"
    return "other"


# ---- labels ----------------------------------------------------------------------------------------------------

_AMT = r"-?(?:\d{1,3}(?:[.,]\d{3})+|\d+)[.,]\d{2}-?"
_AMOUNT_IN = re.compile(rf"(?<![\d.,])({_AMT})(?![\d]|[.,]\d)(?!\s*%)")
_TABLE_LINE = re.compile(rf"^(?:(?P<row>[^·\n]+?) · )?(?P<col>[^·:\n]+?):\s+(?P<val>{_AMT})\s*(?:€|EUR|Euro)?$")
_LETTERS = re.compile(r"[^\W\d_]{2,}")


def norm_label(label: str) -> str:
    s = label.lower()
    s = re.sub(r"[-/._:;,()\[\]„“\"'*]+", " ", s)
    return " ".join(s.split())


@dataclass(frozen=True)
class FieldRule:
    name: str
    include: re.Pattern
    exclude: re.Pattern | None = None

    def matches(self, label: str) -> bool:
        return bool(self.include.search(label)) and not (self.exclude and self.exclude.search(label))


def _r(p: str) -> re.Pattern:
    return re.compile(p)


_SV_EXCLUDE = _r(r"brutto|arbeitgeber|\bag\b|employer|zuschuss|vorjahr")
PAYSLIP_RULES = [
    FieldRule("payout", _r(r"auszahlung|überweisung|ausgezahlt|überwiesen|\bzahlbetrag\b|\bnet payment\b|"
                           r"\bamount paid\b|\bpayment amount\b|\btake ?home\b|\btotal paid\b|\bpayout\b|"
                           r"\bpaid to (?:you|bank|account)\b"),
              _r(r"vorjahr|abschlag|vorschuss|\badvance\b")),
    FieldRule("gross", _r(r"\bgesamt ?brutto\b|\bbrutto ?(?:bezüge|bezug|verdienst|lohn|gehalt|entgelt|betrag|summe|"
                          r"arbeitslohn)\b|^brutto$|\bgross(?: pay| salary| earnings| wages?)?\b|\btotal earnings\b|"
                          r"\bgesamt ?bezüge\b|\bjahres ?brutto\b"),
              _r(r"steuer|\bsv\b|\bkv\b|\brv\b|\bav\b|\bpv\b|pausch|einmal|kranken|renten|pflege|arbeitslos|\btax|"
                 r"\bni\b|vorjahr|netto|\bnet\b|abzug|abzüge|deduction|\bag\b|arbeitgeber|employer")),
    FieldRule("net", _r(r"^netto$|\bnetto ?(?:bezüge|bezug|verdienst|lohn|gehalt|entgelt|betrag|summe|einkommen)\b|"
                        r"\bgesamt ?netto\b|\bnet ?(?:pay|salary|earnings|wages?|income)\b|^net$|\btotal net\b"),
              _r(r"abzug|abzüge|vorjahr|brutto|steuer|\bgross|auszahlung")),
    FieldRule("income_tax", _r(r"\blohnsteuer\b|^lohnst$|^lst$|\bincome tax\b|\bpaye\b|\bwage tax\b"),
              _r(r"klasse|brutto|pausch|ident|\btage\b|merkmal|freibetrag|\bid\b|\bnr\b|nummer|faktor|tabelle|code")),
    FieldRule("solidarity", _r(r"solidarität|\bsoli\b|\bsolz\b|solidarity"), _r(r"brutto")),
    FieldRule("church_tax", _r(r"kirchensteuer|\bkist\b|church tax"), _r(r"merkmal|konfession|brutto|\bkonf\b")),
    FieldRule("health_ins", _r(r"krankenversicherung|\bkv ?beitrag\b|^kv$|^kv an$|health insurance"), _SV_EXCLUDE),
    FieldRule("pension_ins", _r(r"rentenversicherung|\brv ?beitrag\b|^rv$|^rv an$|\bpension (?:insurance|contribution)"),
              _SV_EXCLUDE),
    FieldRule("unemployment_ins", _r(r"arbeitslosenversicherung|\bav ?beitrag\b|^av$|^av an$|unemployment insurance"),
              _SV_EXCLUDE),
    FieldRule("care_ins", _r(r"pflegeversicherung|\bpv ?beitrag\b|^pv$|^pv an$|care insurance|long term care"),
              _SV_EXCLUDE),
]
INVOICE_RULES = [
    FieldRule("total", _r(r"\bgesamt ?betrag\b|\brechnungs ?betrag\b|\bend ?betrag\b|\bgesamt ?summe\b|"
                          r"\bbrutto ?betrag\b|\bsumme brutto\b|\bbrutto ?summe\b|^brutto$|\bzu zahlen\b|\bzahlbetrag\b|"
                          r"^total$|\btotal (?:amount|due|incl|inkl|eur|gross|payable|price)\b|\bgrand total\b|"
                          r"\bamount due\b|\bbalance due\b|\binvoice total\b|^gesamt$|^summe$|"
                          r"\bgesamt (?:inkl|incl|eur|brutto)\b"),
              _r(r"netto|\bnet\b|excl|exkl|zzgl|sub ?total|zwischen|"
                 r"^(?!.*\b(?:inkl|incl|including)\b).*\b(?:mwst|ust|umsatzsteuer|vat|tax|steuer)\b")),
    FieldRule("net", _r(r"\bnetto ?betrag\b|\bnetto ?summe\b|\bsumme netto\b|^netto$|\bzwischen ?summe\b|"
                        r"\bsub ?total\b|\bnet (?:amount|total)\b|\btotal (?:net|excl|exkl|before tax)\b|^net$|"
                        r"\bgesamt netto\b|\bnetto gesamt\b|\bwarenwert\b"),
              _r(r"brutto|\bgross|inkl|incl")),
    FieldRule("vat", _r(r"\bmwst\b|mehrwertsteuer|\bust\b|umsatzsteuer|\bvat\b|\bsales tax\b|^tax$|\btax \d"),
              _r(r"\bnr\b|nummer|number|\bid\b|ident|\breg|inkl|incl|netto|brutto|\bnet\b|gesamt ?betrag|"
                 r"total (?:due|amount)|befreit|exempt")),
]
_YTD_LABEL = re.compile(r"jahr|kumul|\bytd\b|year|bisher|aufgelaufen|to date|jahres")
_MONTH_LABEL = re.compile(r"monat|\blfd\b|laufend|period|current|this|betrag|amount|\beur\b|€|wert|abrechnung")
_INVOICE_NO = re.compile(
    r"(?:rechnungs[\s-]?(?:nummer|nr\.?)|rechnung\s+(?:nr\.?|nummer|#)|invoice\s+(?:no\.?|number|nr\.?|#)|"
    r"beleg\s?nr\.?)\s*[:#.]?\s*([A-Z0-9][A-Z0-9\-/_.]{2,30})", re.IGNORECASE)
_INVOICE_NO_HEAD = re.compile(r"^\s*(?:invoice|rechnung)\s+(?:no\.?\s*|nr\.?\s*|#\s*)?([A-Z]{0,6}[-/]?\d[\w\-/]{2,30})\s*$",
                              re.IGNORECASE | re.MULTILINE)
_DATE_VALUE = (rf"\d{{1,2}}\.\s?\d{{1,2}}\.\s?\d{{2,4}}|\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}\.?\s+(?:{_FULL_ALT})\.?\s+\d{{4}}|"
               rf"(?:{_FULL_ALT})\.?\s+\d{{1,2}},?\s+\d{{4}}")
_INVOICE_DATE = re.compile(
    rf"(?:rechnungs\s?datum|invoice\s+date|date\s+of\s+issue|issue\s+date|ausstellungsdatum|(?<![^\W\d_])datum|"
    rf"(?<![^\W\d_])date)\s*[:.]?\s*({_DATE_VALUE})", re.IGNORECASE)


@dataclass
class Fact:
    field: str
    scope: str  # month | ytd | doc
    period: str | None
    value: str
    label: str
    page: int | None


@dataclass
class Facts:
    kind: str
    period: str | None
    fields: list[Fact] = field(default_factory=list)


@dataclass
class _Cand:
    field: str
    scope: str
    value: str
    label: str
    prio: int


def _canon(value: str) -> str:
    """'2.345,67' / '2,345.67' / '2345,67-' -> '2345.67' (same reading as chat.canon_number)."""
    t = value.strip().strip("-").strip(".,")
    if "." in t and "," in t:
        dec, thou = (".", ",") if t.rfind(".") > t.rfind(",") else (",", ".")
        t = t.replace(thou, "").replace(dec, ".")
    elif "." in t or "," in t:
        sep = "." if "." in t else ","
        parts = t.split(sep)
        t = t.replace(sep, "") if len(parts) > 2 or len(parts[1]) == 3 else t.replace(sep, ".")
    try:
        return f"{float(t):.2f}"
    except ValueError:
        return value


def _clean_value(value: str, deduction: bool) -> str:
    v = value.rstrip("-") if value.endswith("-") else value
    return v.lstrip("-") if deduction else v


_DEDUCTIONS = {"income_tax", "solidarity", "church_tax", "health_ins", "pension_ins", "unemployment_ins", "care_ins"}


def _scope_of(col: str | None, label: str) -> tuple[str, bool]:
    """('ytd' | 'month', known) from a column header, or from a label like 'Jahresbrutto'."""
    if col:
        c = norm_label(col)
        if _YTD_LABEL.search(c):
            return "ytd", True
        if _MONTH_LABEL.search(c):
            return "month", True
        return "month", False
    return ("ytd", True) if _YTD_LABEL.search(norm_label(label)) else ("month", True)


def _line_candidates(text: str, kind: str) -> list[_Cand]:
    rules = PAYSLIP_RULES if kind == "payslip" else INVOICE_RULES
    out: list[_Cand] = []

    def rule_for(label: str) -> FieldRule | None:
        n = norm_label(label)
        return next((r for r in rules if r.matches(n)), None)

    for raw in text.splitlines():
        line = raw.strip()
        if not line or not re.search(r"\d", line):
            continue
        m = _TABLE_LINE.match(line)
        if m:
            row, col, val = m.group("row"), m.group("col"), m.group("val")
            if row:  # "Gesamtbrutto · lfd. Monat: 3.200,00": the row names the field, the column the scope
                rule = rule_for(row)
                if rule is None:
                    continue
                scope, known = _scope_of(col, row) if kind == "payslip" else ("doc", True)
                out.append(_Cand(rule.name, scope, val, f"{row.strip()} · {col.strip()}", 3 if known else 2))
            else:  # "Auszahlungsbetrag: 982,90" (label above the amount) or "Gesamtbetrag: 999,60"
                rule = rule_for(col)
                if rule is None:
                    continue
                scope = _scope_of(None, col)[0] if kind == "payslip" else "doc"
                out.append(_Cand(rule.name, scope, val, col.strip(), 2))
            continue
        amounts = list(_AMOUNT_IN.finditer(line))
        if len(amounts) != 1:  # "Gesamtbrutto 3.200,00 38.400,00": month and year; only the table lines tell which
            continue
        a = amounts[0]
        words = line[: a.start()].strip().rstrip(":").split()[-6:]
        label = " ".join(words)
        if not _LETTERS.search(label):
            continue
        rule = rule_for(label)
        if rule is None:
            continue
        scope = _scope_of(None, label)[0] if kind == "payslip" else "doc"
        out.append(_Cand(rule.name, scope, a.group(1), label, 1))
    return out


def _resolve(cands: list[_Cand]) -> dict[tuple[str, str], _Cand]:
    """Per (field, scope) the value of the best-placed lines; a field whose best lines disagree is dropped."""
    best: dict[tuple[str, str], list[_Cand]] = {}
    for c in cands:
        key = (c.field, c.scope)
        cur = best.get(key)
        if cur is None or c.prio > cur[0].prio:
            best[key] = [c]
        elif c.prio == cur[0].prio:
            cur.append(c)
    out: dict[tuple[str, str], _Cand] = {}
    for key, cs in best.items():
        if len({_canon(c.value) for c in cs}) == 1:
            out[key] = cs[0]
    return out


def extract_facts(pages: Iterable[tuple[int | None, str]], name: str) -> Facts:
    """Facts of one file from its page texts (page number, text); pages may repeat (overlapping chunks)."""
    by_page: dict[int | None, list[str]] = {}
    for page, text in pages:
        by_page.setdefault(page, []).append(text or "")
    texts = {p: "\n".join(t) for p, t in by_page.items()}
    full = "\n".join(texts.values())
    kind = doc_kind(full, name)
    if kind == "other":
        return Facts(kind, None)
    page_periods = {p: page_period(t) for p, t in texts.items()}
    known = [x for x in page_periods.values() if x]
    doc_period = (known[0] if len(set(known)) == 1 else None) if known else name_period(name)
    if kind == "invoice":
        dm = _INVOICE_DATE.search(full)
        inv_period = date_period(dm.group(1)) if dm else None
        doc_period = inv_period or doc_period
    facts = Facts(kind, doc_period)

    if kind == "payslip":
        groups: dict[str | None, list[tuple[int | None, str]]] = {}
        for p, t in texts.items():
            groups.setdefault(page_periods[p] or doc_period, []).append((p, t))
        for period, items in groups.items():
            cands: list[tuple[_Cand, int | None]] = []
            for p, t in items:
                cands += [(c, p) for c in _line_candidates(t, kind)]
            resolved = _resolve([c for c, _ in cands])
            page_of = {id(c): p for c, p in cands}
            for (fname, scope), c in sorted(resolved.items()):
                facts.fields.append(Fact(fname, scope, period, _clean_value(c.value, fname in _DEDUCTIONS),
                                         c.label, page_of.get(id(c))))
        if len(groups) > 1:
            facts.period = None
        return facts

    cands = []
    for p, t in texts.items():
        cands += [(c, p) for c in _line_candidates(t, kind)]
    resolved = _resolve([c for c, _ in cands])
    page_of = {id(c): p for c, p in cands}
    for (fname, _), c in sorted(resolved.items()):
        facts.fields.append(Fact(fname, "doc", doc_period, _clean_value(c.value, False), c.label, page_of.get(id(c))))
    numbers = {m.group(1).rstrip(".") for m in _INVOICE_NO.finditer(full) if re.search(r"\d", m.group(1))}
    numbers |= {m.group(1) for m in _INVOICE_NO_HEAD.finditer(full)}
    if len(numbers) == 1:
        page = next((p for p, t in texts.items() if next(iter(numbers)) in t), None)
        facts.fields.append(Fact("number", "doc", doc_period, numbers.pop(), "Invoice number", page))
    dates = {" ".join(m.group(1).split()) for m in _INVOICE_DATE.finditer(full)
             if not _NOT_INVOICE_DATE.search(full[max(0, m.start() - 20):m.start()])}
    if len(dates) == 1:
        d = dates.pop()
        page = next((p for p, t in texts.items() if d in " ".join(t.split())), None)
        facts.fields.append(Fact("date", "doc", doc_period, d, "Invoice date", page))
    return facts


# ---- questions -------------------------------------------------------------------------------------------------

_Q_AMOUNT = re.compile(rf"(?<![\d.,]){_AMT}(?![\d])")
_Q_BLOCK = re.compile(
    r"\bwhy\b|warum|wieso|weshalb|compar|vergleich|differen|unterschied|\bchang|änder|higher|lower|höher|niedriger|"
    r"more than|less than|mehr als|weniger als|average|durchschnitt|\bsum\b|summier|add up|zusammen|addier|trend|"
    r"explain|erklär|calculat|berechn|\bhow is\b|\bwie wird\b|\bif\b|\bwenn\b|\bfalls\b|should|sollte|\bwould\b|"
    r"würde|percent|prozent|%|each month|every month|jeden monat|alle monate|all months|\blist\b|\bliste\b|"
    r"which months|welche monate|highest|lowest|höchste|niedrigste|\bmost\b|\bleast\b|\bdue\b|fällig|zahlungsziel|"
    r"deadline|bis wann|correct|korrekt|richtig|stimmt|wrong|falsch|expect|erwart|next|nächste|future|forecast|"
    r"\bper hour\b|stunde|hourly|rate\b|satz\b|\ball\b|\balle\b|\bnot\b|\bnicht\b|\bkein|\bexcept\b|au(?:ß|ss)er\b",
    re.IGNORECASE)
_Q_RELATIVE = re.compile(
    r"(?:last|letzt\w*|vorig\w*|previous|vergangen\w*|past)\s+(?:month|monat|year|jahr|quarter|quartal)|"
    r"vormonat|vorjahr|this month|diesen monat|dieser monat|diesem monat|current month|aktuellen monat|"
    r"\bago\b|\bvor\s+\w+\s+(?:monaten|jahren)", re.IGNORECASE)
_Q_PAYSLIP = re.compile(
    r"payslip|pay slip|salary|gehalt|(?<!ab)lohn(?!steuer)|abrechnung|verdienst|\bwage|paycheck|pay check|entgelt|"
    r"bezüge|arbeitgeber|employer", re.IGNORECASE)
_Q_INVOICE = re.compile(r"(?<!ab)rechnung|invoice|\bbill\b|\bbills\b", re.IGNORECASE)
_Q_STRONG_YTD = re.compile(
    r"year[- ]to[- ]date|\bytd\b|so far|bisher|seit jahresbeginn|seit anfang des jahres|kumul|aufgelaufen|"
    r"jahreswert|up to now|bis jetzt|bis heute|until now", re.IGNORECASE)
_Q_WEAK_YTD = re.compile(
    r"whole year|entire year|full year|ganze[nm]? jahr|gesamte[nm]? jahr|in total|insgesamt|im jahr|for the year|"
    r"this year|dieses jahr|diesem jahr|per year|pro jahr|jährlich|annual|yearly|jahres", re.IGNORECASE)

Q_PAYSLIP_FIELDS: list[tuple[str, re.Pattern]] = [
    ("payout", re.compile(r"auszahl|ausgezahlt|überwie|ueberwie|überweisung|payout|pa(?:y|ys|id) (?:me )?out|take[- ]?home|"
                          r"transferred|\btransfer\b", re.IGNORECASE)),
    ("income_tax", re.compile(r"lohnsteuer|income tax|wage tax|\bpaye\b", re.IGNORECASE)),
    ("solidarity", re.compile(r"solidarit|\bsoli\b", re.IGNORECASE)),
    ("church_tax", re.compile(r"kirchensteuer|church tax", re.IGNORECASE)),
    ("health_ins", re.compile(r"krankenversicherung|krankenkasse|health insurance|\bkv\b", re.IGNORECASE)),
    ("pension_ins", re.compile(r"rentenversicherung|pension|\brv\b", re.IGNORECASE)),
    ("unemployment_ins", re.compile(r"arbeitslosenversicherung|unemployment", re.IGNORECASE)),
    ("care_ins", re.compile(r"pflegeversicherung|care insurance|long[- ]term care|\bpv\b", re.IGNORECASE)),
    ("net", re.compile(r"netto|\bnet\b", re.IGNORECASE)),
    ("gross", re.compile(r"brutto|\bgross\b", re.IGNORECASE)),
]
Q_INVOICE_FIELDS: list[tuple[str, re.Pattern]] = [
    ("number", re.compile(r"rechnungsnummer|rechnungs-?nr|invoice (?:number|no)|\bnummer\b|\bnumber\b",
                          re.IGNORECASE)),
    ("date", re.compile(r"rechnungsdatum|invoice date|\bdatum\b|\bdate\b|\bwhen\b|\bwann\b|\bdated\b|ausgestellt",
                        re.IGNORECASE)),
    ("vat", re.compile(r"mwst|mehrwertsteuer|umsatzsteuer|\bust\b|\bvat\b|\btax\b|steuer", re.IGNORECASE)),
    ("net", re.compile(r"netto|\bnet\b|subtotal|zwischensumme|before tax|ohne (?:mwst|steuer)|excl", re.IGNORECASE)),
    ("total", re.compile(r"gesamt|total|summe|rechnungsbetrag|endbetrag|how much|wie ?viel|wie hoch|betrag|amount|"
                         r"\bcost|kostet|kosten|price|preis|\bpay\b|\bpaid\b|bezahlt|zahlen", re.IGNORECASE)),
]
_PAYSLIP_ONLY = {"payout", "income_tax", "solidarity", "church_tax", "health_ins", "pension_ins", "unemployment_ins",
                 "care_ins"}

_WORD = re.compile(r"[^\W\d_][\w'’-]*", re.UNICODE)
FILLER = set("""
how much many what was were is are be been my the a an of in on at for to from did do does i me you your mine ever
get got received receive paid pay payment amount value number sum total show tell give find please can could what's
whats which high hoch wie viel viele wieviel war waren ist sind mein meine meinen meinem meiner meines mir mich ich
du dein deine der die das den dem des ein eine einen einem einer im am an auf für vom von zum zur bei mit und oder
bitte zeig zeige sag sage gib finde welche welcher welches was wurde wurden worden hat habe hatte hab bekommen
erhalten gezahlt bezahlt abgezogen deducted taken withheld laut according per as there this that these it its lag
betrug beträgt kostet kosten cost costs and or also auch noch genau exactly about über rund ca circa euro eur month
monat monats monthly monatlich year jahr jahres latest letzte letzten letzter neueste neuesten aktuell aktuelle
aktuellen current recent payslip payslips slip slips abrechnung abrechnungen gehaltsabrechnung lohnabrechnung
entgeltabrechnung verdienstabrechnung salary gehalt gehalts lohn lohns invoice invoices rechnung rechnungen bill bills
earned verdient verdiente bekam got money geld so far bisher insgesamt total year-to-date ytd paid out did on in
stand steht says say sagt written according shown angegeben aufgeführt with by dated there's here hier da dort
monatliche monatlichen jährlich annual yearly whole entire full ganze ganzen gesamte gesamten seit since start
beginning anfang overall gesamt summe betrag amount value wert höhe new neue neuen old alte have has had been
einbehalten abgeführt gezahlte deduction deductions abzüge transfer transferred überwiesen ausgezahlt out much
statement shown show contribution contributions beitrag beiträge einschließlich einschliesslich inklusive including
bis until up till laut gemäß steht stehen wird werden beim uns unser unsere our we us ihr sein seine their them
then dann denn schon already still noch only nur just bitte thanks danke kindly also again wieder insurance
versicherung kumuliert kumulierte cumulative accumulated""".split())


@dataclass
class Ask:
    kind: str
    fields: list[str]
    periods: list[tuple[int | None, int]]
    year: int | None
    ytd: bool
    leftovers: list[str]


def asked_periods(question: str) -> list[tuple[int | None, int]]:
    """Months a question names, with their year when given: "October 2026", "Okt.", "Sep and Oct 2026", "10/2026"."""
    q = question.lower()
    found: list[tuple[int | None, int, int]] = []  # (year, month, position)
    for m in re.finditer(rf"(?<![^\W\d_])({_MONTH_ALT})(\.?)(?![^\W\d_])", q):
        word = m.group(1)
        after = q[m.end():m.end() + 12]
        ym = re.match(rf"\.?,?\s*(?:of\s+)?({_YEAR})(?!\d)", after)
        year = int(ym.group(1)) if ym else None
        if word in _MONTH_ABBR and word not in _MONTH_FULL and not (m.group(2) or ym):
            continue  # "mar", "dec" alone: too easily something else
        if word == "may" and not ym and not re.search(r"(?:in|for|of|from|during|im|vom)\s+$", q[:m.start()]):
            continue  # "may I see ..." is not a month
        found.append((year, _MONTH_ALL[word], m.start()))
    for m in _NUM_MONTH_YEAR.finditer(q):
        found.append((int(m.group(2)), int(m.group(1)), m.start()))
    for m in _ISO_MONTH.finditer(q):
        found.append((int(m.group(1)), int(m.group(2)), m.start()))
    years = {int(y) for y in re.findall(rf"(?<!\d)({_YEAR})(?!\d)", q)}
    out: list[tuple[int | None, int]] = []
    for year, month, _ in sorted(found, key=lambda x: x[2]):
        if year is None and len(years) == 1:
            year = next(iter(years))
        if (year, month) not in out:
            out.append((year, month))
    return out


def _take_fields(q: str, rules: list[tuple[str, re.Pattern]]) -> tuple[list[str], str]:
    """Fields named in the question, in priority order; each match removes its whole word, so "Nettoauszahlung" is
    the payout and not also the net pay."""
    fields: list[str] = []
    for name, rx in rules:
        m = rx.search(q)
        if not m:
            continue
        fields.append(name)
        while m:
            s, e = m.start(), m.end()
            while s > 0 and (q[s - 1].isalnum() or q[s - 1] in "-"):
                s -= 1
            while e < len(q) and (q[e].isalnum() or q[e] in "-"):
                e += 1
            q = q[:s] + " " + q[e:]
            m = rx.search(q)
    return fields, q


def parse_question(question: str) -> Ask | None:
    q = " ".join((question or "").lower().split())
    if not q or len(q) > 300 or _Q_AMOUNT.search(q) or _Q_BLOCK.search(q) or _Q_RELATIVE.search(q):
        return None
    periods = asked_periods(q)
    years = sorted({int(y) for y in re.findall(rf"(?<!\d)({_YEAR})(?!\d)", q)})
    inv, pay = bool(_Q_INVOICE.search(q)), bool(_Q_PAYSLIP.search(q))
    if inv and pay:
        return None
    if inv:
        kind = "invoice"
        fields, rest = _take_fields(q, Q_INVOICE_FIELDS)
        if len(fields) > 1 and "total" in fields:  # "how much VAT" is the VAT, not the total
            fields.remove("total")
        if _Q_STRONG_YTD.search(q) or _Q_WEAK_YTD.search(q):
            return None  # a sum over invoices
    else:
        fields, rest = _take_fields(q, Q_PAYSLIP_FIELDS)
        if not fields:
            return None
        kind = "payslip"
    if not fields or len(fields) > 3:
        return None
    if kind == "payslip":
        strong, weak = bool(_Q_STRONG_YTD.search(q)), bool(_Q_WEAK_YTD.search(q))
        ytd = strong or (not periods and (weak or bool(years)))
        if ytd and len(years) > 1:
            return None
        if ytd and len(periods) > 1:
            return None
    else:
        ytd = False
    month_words = set(_MONTH_ALL)
    kind_rx = _Q_INVOICE if kind == "invoice" else _Q_PAYSLIP
    leftovers = []
    for w in _WORD.findall(rest):
        w = w.strip("'’-")
        if len(w) <= 2 or w in FILLER or w in month_words or w.rstrip(".") in month_words:
            continue
        if kind_rx.fullmatch(w) or re.fullmatch(r"(?:rechnung|invoice|payslip|abrechnung)\w{0,2}", w):
            continue
        leftovers.append(w)
    return Ask(kind, fields, periods, years[0] if len(years) == 1 else None, ytd, leftovers)


def question_kind(question: str) -> str | None:
    """payslip / invoice when the question is clearly about one of them (for the month focus of the normal chat)."""
    q = question.lower()
    inv, pay = bool(_Q_INVOICE.search(q)), bool(_Q_PAYSLIP.search(q))
    if inv != pay:
        return "invoice" if inv else "payslip"
    if not inv and any(rx.search(q) for name, rx in Q_PAYSLIP_FIELDS if name in _PAYSLIP_ONLY | {"net", "gross"}):
        return "payslip"
    return None


# ---- answers ---------------------------------------------------------------------------------------------------

FIELD_NAMES: dict[tuple[str, str], tuple[str, str]] = {
    ("payslip", "gross"): ("Gross pay", "Bruttoverdienst"),
    ("payslip", "net"): ("Net pay", "Nettoverdienst"),
    ("payslip", "payout"): ("Payout", "Auszahlungsbetrag"),
    ("payslip", "income_tax"): ("Income tax", "Lohnsteuer"),
    ("payslip", "solidarity"): ("Solidarity surcharge", "Solidaritätszuschlag"),
    ("payslip", "church_tax"): ("Church tax", "Kirchensteuer"),
    ("payslip", "health_ins"): ("Health insurance", "Krankenversicherung"),
    ("payslip", "pension_ins"): ("Pension insurance", "Rentenversicherung"),
    ("payslip", "unemployment_ins"): ("Unemployment insurance", "Arbeitslosenversicherung"),
    ("payslip", "care_ins"): ("Long-term care insurance", "Pflegeversicherung"),
    ("invoice", "total"): ("Total", "Gesamtbetrag"),
    ("invoice", "net"): ("Net amount", "Nettobetrag"),
    ("invoice", "vat"): ("VAT", "Mehrwertsteuer"),
    ("invoice", "number"): ("Invoice number", "Rechnungsnummer"),
    ("invoice", "date"): ("Invoice date", "Rechnungsdatum"),
}
_CURRENCY = re.compile(r"€|\bEUR\b|\bEuro\b|£|\$|\bUSD\b|\bCHF\b|\bGBP\b")


@dataclass
class ExactAnswer:
    text: str
    citations: list[dict[str, Any]]
    found: bool
    fields: list[str]


def _period_match(period: str | None, asked: tuple[int | None, int]) -> bool:
    if not period:
        return False
    y, m = int(period[:4]), int(period[5:7])
    return m == asked[1] and (asked[0] is None or asked[0] == y)


def _stem(word: str) -> str:
    return word[: max(4, len(word) - 2)] if len(word) > 5 else word


class FactService:
    def __init__(self, ctx: "AppContext"):
        self.ctx = ctx
        self.db = ctx.db
        self._lock = threading.Lock()
        self._backfilled = False

    # ---- storage --------------------------------------------------------------------------------------------
    @staticmethod
    def write(conn, file_id: int, facts: Facts) -> None:
        conn.execute("DELETE FROM doc_fields WHERE file_id = ?", (file_id,))
        conn.execute("INSERT OR REPLACE INTO doc_info (file_id, kind, period, version) VALUES (?, ?, ?, ?)",
                     (file_id, facts.kind, facts.period, FACTS_VERSION))
        conn.executemany(
            "INSERT INTO doc_fields (file_id, field, scope, period, value, label, page) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(file_id, f.field, f.scope, f.period, f.value, f.label, f.page) for f in facts.fields])

    def backfill(self) -> int:
        """Files indexed before SS-3 (or by an older FACTS_VERSION): read their facts from the stored passages, once
        per run. Returns the number of files done."""
        if self._backfilled:
            return 0
        with self._lock:
            if self._backfilled:
                return 0
            rows = self.db.query(
                "SELECT f.id, f.name FROM files f LEFT JOIN doc_info d ON d.file_id = f.id "
                "WHERE f.status = 'indexed' AND (d.file_id IS NULL OR d.version < ?)", (FACTS_VERSION,))
            for r in rows:
                pages = [(c["page_start"], c["text"]) for c in self.db.query(
                    "SELECT page_start, text FROM chunks WHERE file_id = ? AND source != 'summary' ORDER BY chunk_index",
                    (r["id"],))]
                facts = extract_facts(pages, r["name"])
                with self.db.write() as conn:
                    if conn.execute("SELECT 1 FROM files WHERE id = ? AND status = 'indexed'", (r["id"],)).fetchone():
                        self.write(conn, r["id"], facts)
            if rows:
                log.info("facts_backfilled", files=len(rows))
            self._backfilled = True
            return len(rows)

    def info(self, file_ids: Iterable[int]) -> dict[int, tuple[str, set[str]]]:
        """file_id -> (kind, months it is about) for payslips and invoices among file_ids."""
        ids = [int(i) for i in dict.fromkeys(file_ids)]
        if not ids:
            return {}
        qs = ",".join("?" * len(ids))
        out: dict[int, tuple[str, set[str]]] = {}
        for r in self.db.query(f"SELECT file_id, kind, period FROM doc_info WHERE kind != 'other' AND file_id IN ({qs})",
                               ids):
            out[r["file_id"]] = (r["kind"], {r["period"]} if r["period"] else set())
        for r in self.db.query(f"SELECT DISTINCT file_id, period FROM doc_fields WHERE period IS NOT NULL "
                               f"AND file_id IN ({qs})", ids):
            if r["file_id"] in out:
                out[r["file_id"]][1].add(r["period"])
        return out

    # ---- normal chat: month focus -----------------------------------------------------------------------------
    def focus(self, question: str, chunks: list[dict[str, Any]],
              allowed: list[int] | None) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """Passages for a question that names a month: drop payslips/invoices of other months and add the asked
        month's file when search ranked it too low. Files without a known month are kept as they are."""
        periods = asked_periods(question)
        if not periods:
            return chunks, {}
        info = self.info(c["file_id"] for c in chunks)
        wrong = {fid for fid, (_, ps) in info.items() if ps and not any(_period_match(p, a) for p in ps for a in periods)}
        kept = [c for c in chunks if c["file_id"] not in wrong]
        kind = question_kind(question)
        injected: list[dict[str, Any]] = []
        if kind is not None and allowed != []:
            have = {c["file_id"] for c in kept}
            rows = self.db.query(
                "SELECT DISTINCT d.file_id, COALESCE(df.period, d.period) AS period FROM doc_info d "
                "JOIN files f ON f.id = d.file_id AND f.status = 'indexed' "
                "LEFT JOIN doc_fields df ON df.file_id = d.file_id WHERE d.kind = ?", (kind,))
            match = sorted({r["file_id"]: r["period"] for r in rows
                            if any(_period_match(r["period"], a) for a in periods)}.items(),
                           key=lambda kv: kv[1], reverse=True)
            for fid, _ in match:
                if fid in have or (allowed is not None and fid not in allowed):
                    continue
                if len({c["file_id"] for c in injected}) >= INJECT_FILES:
                    break
                injected += self._passages(fid, INJECT_CHUNKS_PER_FILE)
        stats = {"dropped": len(chunks) - len(kept), "added": len(injected)}
        return injected + kept, stats

    def _passages(self, file_id: int, limit: int) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT c.id, c.file_id, c.page_start, c.page_end, c.text, c.source, f.name, f.rel_path FROM chunks c "
            "JOIN files f ON f.id = c.file_id WHERE c.file_id = ? AND c.source != 'summary' "
            "ORDER BY CASE WHEN c.text LIKE '% · %' THEN 0 ELSE 1 END, c.chunk_index LIMIT ?", (file_id, limit))
        return [{"chunk_id": r["id"], "file_id": r["file_id"], "name": r["name"], "rel_path": r["rel_path"],
                 "page": r["page_start"], "page_end": r["page_end"], "text": r["text"], "source": r["source"],
                 "score": 0.0} for r in rows]

    # ---- exact answers --------------------------------------------------------------------------------------
    def _rows(self, ask: Ask, allowed: list[int] | None) -> list[dict[str, Any]]:
        qs = ",".join("?" * len(ask.fields))
        sql = (f"SELECT df.*, f.name, f.rel_path FROM doc_fields df JOIN doc_info d ON d.file_id = df.file_id "
               f"JOIN files f ON f.id = df.file_id WHERE f.status = 'indexed' AND d.kind = ? AND df.field IN ({qs})")
        params: list[Any] = [ask.kind, *ask.fields]
        if allowed is not None:
            if not allowed:
                return []
            sql += f" AND df.file_id IN ({','.join(str(int(i)) for i in allowed)})"
        return [dict(r) for r in self.db.query(sql, params)]

    def _leftover_hits(self, file_ids: set[int], words: list[str]) -> dict[int, int]:
        hits: dict[int, int] = {}
        for fid in file_ids:
            texts = [r["text"] for r in self.db.query(
                "SELECT text FROM chunks WHERE file_id = ? AND source != 'summary'", (fid,))]
            name = self.db.scalar("SELECT name FROM files WHERE id = ?", (fid,)) or ""
            blob = (name + "\n" + "\n".join(texts)).lower()
            hits[fid] = sum(1 for w in words if _stem(w) in blob)
        return hits

    def _select(self, ask: Ask, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str] | None:
        """The rows that answer the question and how its period was read ('asked' | 'latest' | 'ytd')."""
        mode = "asked"
        if ask.kind == "payslip":
            if ask.ytd:
                mode = "ytd"
                items = [r for r in rows if r["scope"] == "ytd" and r["period"]]
                if ask.periods:
                    items = [r for r in items if any(_period_match(r["period"], a) for a in ask.periods)]
                else:
                    years = {r["period"][:4] for r in items}
                    year = str(ask.year) if ask.year else (max(years) if years else None)
                    items = [r for r in items if r["period"][:4] == year]
                    latest = max((r["period"] for r in items), default=None)
                    items = [r for r in items if r["period"] == latest]
            else:
                items = [r for r in rows if r["scope"] == "month" and r["period"]]
                if ask.periods:
                    items = [r for r in items if any(_period_match(r["period"], a) for a in ask.periods)]
                else:
                    mode = "latest"
                    latest = max((r["period"] for r in items), default=None)
                    items = [r for r in items if r["period"] == latest]
        else:
            items = [r for r in rows if r["scope"] == "doc"]
            if ask.periods:
                items = [r for r in items if any(_period_match(r["period"], a) for a in ask.periods)]
        if not items:
            return None
        files = {r["file_id"] for r in items}
        if ask.leftovers:
            hits = self._leftover_hits(files, ask.leftovers)
            top = max(hits.values())
            if top == 0:
                return None  # names a shop / employer / item none of these files mentions
            files = {fid for fid, n in hits.items() if n == top}
            items = [r for r in items if r["file_id"] in files]
        if ask.kind == "invoice" and len(files) > 1 and not ask.periods:
            return None  # which invoice?
        # every asked field must be there for every file and period the answer lists
        groups: dict[tuple[int, str | None], set[str]] = {}
        for r in items:
            groups.setdefault((r["file_id"], r["period"]), set()).add(r["field"])
        if any(set(ask.fields) - got for got in groups.values()):
            return None
        if ask.kind == "payslip" and ask.periods and not ask.ytd:
            for a in ask.periods:  # "September and October": both months must be there
                if not any(_period_match(r["period"], a) for r in items):
                    return None
        if len(items) > MAX_ITEMS:
            return None
        return items, mode

    def _missing_payslip(self, ask: Ask, allowed: list[int] | None) -> list[str] | None:
        """For "net pay in March 2026" with no March payslip: the months that do have one, when every payslip's
        month is known (so the answer "not found" cannot be wrong); None otherwise."""
        if ask.kind != "payslip" or not ask.periods or ask.leftovers:
            return None
        info = self.info(r["file_id"] for r in self.db.query(
            "SELECT d.file_id FROM doc_info d JOIN files f ON f.id = d.file_id "
            "WHERE f.status = 'indexed' AND d.kind = 'payslip'"))
        if allowed is not None:
            info = {fid: v for fid, v in info.items() if fid in allowed}
        if not info or any(not ps for _, ps in info.values()):
            return None
        months = sorted({p for _, ps in info.values() for p in ps})
        if any(_period_match(p, a) for p in months for a in ask.periods):
            return None  # the month is there, only the field is not: let the model look
        return months

    def _chunk_for(self, row: dict[str, Any]) -> tuple[int | None, int | None]:
        cands = self.db.query("SELECT id, page_start, text FROM chunks WHERE file_id = ? AND source != 'summary' "
                              "ORDER BY chunk_index", (row["file_id"],))
        line = f"{row['label']}: {row['value']}"
        for test in (lambda t: line in t, lambda t: row["value"] in t):
            for c in cands:
                if test(c["text"]) and (row["page"] is None or c["page_start"] in (None, row["page"])):
                    return c["id"], c["page_start"]
        for c in cands:
            if row["value"] in c["text"]:
                return c["id"], c["page_start"]
        return (cands[0]["id"], cands[0]["page_start"]) if cands else (None, row["page"])

    def _currency(self, row: dict[str, Any]) -> str:
        """The currency the file writes next to its amounts (€ / $ / £ / CHF), or "" when it writes none."""
        if row["field"] in ("number", "date"):
            return ""
        texts = [r["text"] for r in self.db.query(
            "SELECT text FROM chunks WHERE file_id = ? AND source != 'summary' ORDER BY chunk_index", (row["file_id"],))]
        found = [m.group(0) for t in texts for m in _CURRENCY.finditer(t)]
        if not found:
            return ""
        sym = {"EUR": "€", "Euro": "€", "USD": "$", "GBP": "£"}
        kinds = {sym.get(f, f) for f in found}
        return kinds.pop() if len(kinds) == 1 else ""

    def answer(self, question: str, lang: str, allowed: list[int] | None,
               scores: dict[int, float] | None = None) -> ExactAnswer | None:
        """An exact answer from stored fields, or None to let the model answer."""
        ask = parse_question(question)
        if ask is None:
            return None
        if lang not in ("en", "de"):
            lang = "en"
        rows = self._rows(ask, allowed)
        picked = self._select(ask, rows) if rows else None
        if picked is None:
            months = self._missing_payslip(ask, allowed)
            if months is None:
                return None
            asked = ", ".join(_asked_text(a, lang) for a in ask.periods)
            have = ", ".join(period_text(p, lang) for p in months[-6:])
            text = (f"Ich konnte keine Gehaltsabrechnung für {asked} in den indexierten Dateien finden. "
                    f"Abrechnungen gibt es für: {have}." if lang == "de" else
                    f"I could not find a payslip for {asked} in the indexed files. Payslips found for: {have}.")
            return ExactAnswer(text, [], False, ask.fields)
        items, mode = picked
        order = {f: i for i, f in enumerate(ask.fields)}
        # oldest month first, then the file search ranked higher, then the fields in the order asked
        items.sort(key=lambda r: (r["period"] or "", -(scores or {}).get(r["file_id"], 0.0), r["file_id"],
                                  order.get(r["field"], 9)))
        n_of: dict[int, int] = {}
        citations: list[dict[str, Any]] = []
        lines: list[tuple[dict[str, Any], int, str]] = []
        for r in items:
            chunk_id, page = self._chunk_for(r)
            if chunk_id is None:
                return None
            if r["file_id"] not in n_of:
                n_of[r["file_id"]] = len(n_of) + 1
                citations.append({"n": n_of[r["file_id"]], "file_id": r["file_id"], "chunk_id": chunk_id,
                                  "page": page, "name": r["name"], "rel_path": r["rel_path"],
                                  "score": round((scores or {}).get(r["file_id"], 0.0), 5)})
            cur = self._currency(r)
            value = (f"{r['value']} {cur}" if cur in ("€", "CHF") else f"{cur}{r['value']}") if cur else r["value"]
            lines.append((r, n_of[r["file_id"]], value))
        numbers: dict[int, str] = {}
        if ask.kind == "invoice":
            for fid in n_of:
                v = self.db.scalar("SELECT value FROM doc_fields WHERE file_id = ? AND field = 'number'", (fid,))
                if v:
                    numbers[fid] = v
        text = _render(ask, mode, lines, lang, numbers)
        return ExactAnswer(text, citations, True, ask.fields)


def _asked_text(a: tuple[int | None, int], lang: str) -> str:
    name = (MONTH_DE if lang == "de" else MONTH_EN)[a[1] - 1]
    return f"{name} {a[0]}" if a[0] else name


_PLAIN_COLUMN = re.compile(r"^(?:lfd\.? )?(?:monat|betrag|gesamt|preis|amount|this period|current|eur|summe|wert)$",
                           re.IGNORECASE)


def _label_note(r: dict[str, Any], kind: str, lang: str) -> str:
    """The file's own label for the value, when it says more than the field name: "Gesamtbrutto · Jahr", "KV-Beitrag".
    A plain amount column ("· Betrag", "· This period") is left out."""
    if r["field"] in ("number", "date"):
        return ""
    parts = [x.strip() for x in r["label"].split(" · ")]
    if len(parts) == 2 and _PLAIN_COLUMN.match(parts[1]):
        parts = parts[:1]
    label = " · ".join(parts)
    names = FIELD_NAMES[(kind, r["field"])]
    if norm_label(label) in (norm_label(names[0]), norm_label(names[1])):
        return ""
    return f" („{label}“)" if lang == "de" else f" (“{label}”)"


def _when(r: dict[str, Any], mode: str, lang: str) -> str:
    p = period_text(r["period"], lang)
    if mode == "ytd":
        y, m = r["period"][:4], int(r["period"][5:7])
        month = (MONTH_DE if lang == "de" else MONTH_EN)[m - 1]
        return f"{y} bis einschließlich {month} (Jahreswert)" if lang == "de" else f"{y} up to {month} (year to date)"
    if mode == "latest":
        return f"{p} (letzte Abrechnung)" if lang == "de" else f"{p} (latest payslip)"
    return p


def _render(ask: Ask, mode: str, lines: list[tuple[dict[str, Any], int, str]], lang: str,
            numbers: dict[int, str] | None = None) -> str:
    de = lang == "de"
    fname = lambda r: FIELD_NAMES[(ask.kind, r["field"])][1 if de else 0]  # noqa: E731
    if ask.kind == "payslip":
        def one(r, n, v, with_field=True, with_when=True, with_file=False):
            parts = []
            if with_field:
                parts.append(fname(r))
            if with_when:
                parts.append(("für " if de else "for ") + _when(r, mode, lang))
            head = " ".join(parts)
            if with_file:
                head = f"{head} – {r['name']}" if head else r["name"]
            return f"{head}: {v}{_label_note(r, ask.kind, lang)} [{n}]"
    else:
        def one(r, n, v, with_field=True, with_when=True, with_file=False):
            number = (numbers or {}).get(r["file_id"])
            if number and r["field"] != "number":
                ref = f"der Rechnung {number}" if de else f"of invoice {number}"
            else:
                ref = (f"in {r['name']}" if with_file else "")
            head = " ".join(x for x in (fname(r) if with_field else "", ref) if x)
            return f"{head}: {v}{_label_note(r, ask.kind, lang)} [{n}]"

    if len(lines) == 1:
        r, n, v = lines[0]
        return one(r, n, v, with_file=ask.kind == "invoice") + "."
    fields = {r["field"] for r, _, _ in lines}
    periods = {r["period"] for r, _, _ in lines}
    files = {r["file_id"] for r, _, _ in lines}
    if ask.kind == "payslip":
        head_parts = []
        if len(fields) == 1:
            head_parts.append(fname(lines[0][0]))
        if len(periods) == 1:
            head_parts.append(("für " if de else "for ") + _when(lines[0][0], mode, lang))
        head = " ".join(head_parts)
        if len(files) > 1 and len(periods) == 1:
            head += f" ({len(files)} Abrechnungen)" if de else f" ({len(files)} payslips)"
        head = (head[0].upper() + head[1:]) if head else ("Laut deinen Abrechnungen" if de else "From your payslips")
        body = [("- " + one(r, n, v, with_field=len(fields) > 1, with_when=len(periods) > 1, with_file=len(files) > 1
                            and len(periods) == 1)) for r, n, v in lines]
    else:
        head = "Laut Rechnung" if de else "From the invoice"
        if len(files) > 1:
            head = f"{len(files)} Rechnungen" if de else f"{len(files)} invoices"
        body = ["- " + one(r, n, v, with_field=True, with_when=False, with_file=len(files) > 1) for r, n, v in lines]
    return head + ":\n" + "\n".join(body)
