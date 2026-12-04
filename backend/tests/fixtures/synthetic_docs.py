"""A synthetic set of personal finance documents for the answer-quality eval (SS-1/SS-3). All names, addresses and
amounts are made up; nothing here comes from a real payslip.

What it covers, because each of these made the small model answer wrong on real payslips:
- German payslips (DATEV-like "Abrechnung der Brutto/Netto-Bezüge") for three months with "Monat" and "Jahr"
  columns, so every monthly value has a year-to-date value next to it, and net pay differs from the payout.
- A student-job payslip for the same month as one of them, with its column labels above the amounts.
- English payslips in English number format ("1,950.00") with "This period" / "Year to date" columns.
- Invoices in German and English: a line-item table under the totals, two VAT rates on one invoice, and the
  label-above layout ("Netto  MwSt 19%  Gesamt" over the amounts).
- Distractors with similar numbers: rental contract, bank statement with the salary payments, an annual tax
  certificate, an insurance letter with an old and a new premium.

Build the folder (from backend/):  uv run python -m tests.fixtures.synthetic_docs <folder>
Questions and expected answers: scripts/eval/synthetic.example.json (checked by tests/test_answer_quality.py).
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path


def de(v: float) -> str:
    """1234.5 -> '1.234,50'"""
    s = f"{v:,.2f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def en(v: float) -> str:
    """1234.5 -> '1,234.50'"""
    return f"{v:,.2f}"


def r2(v: float) -> float:
    return round(v + 1e-9, 2)


# ---- payslip numbers -------------------------------------------------------------------------------------------

@dataclass
class Month:
    year: int
    month: int
    salary: float
    extra_label: str | None = None
    extra: float = 0.0
    tax_rate: float = 0.133  # Lohnsteuer as a share of gross (made up, roughly class 1)

    @property
    def gross(self) -> float:
        return r2(self.salary + self.extra)


RATES = {"health_ins": 0.0815, "pension_ins": 0.093, "unemployment_ins": 0.013, "care_ins": 0.023}
CHURCH = 0.08  # of income tax


def deductions(m: Month, church: bool = True) -> dict[str, float]:
    d = {"income_tax": r2(m.gross * m.tax_rate)}
    d["solidarity"] = 0.0
    d["church_tax"] = r2(d["income_tax"] * CHURCH) if church else 0.0
    for k, rate in RATES.items():
        d[k] = r2(m.gross * rate)
    return d


def payslip_values(months: list[Month], before: list[Month], personal: float, church: bool = True) -> list[dict]:
    """Monthly and year-to-date values per month; `before` are earlier months of the same year (not printed)."""
    out = []
    ytd: dict[str, float] = {}
    for m in before + months:
        d = deductions(m, church)
        net = r2(m.gross - sum(d.values()))
        vals = {"gross": m.gross, **d, "net": net, "payout": r2(net - personal)}
        for k, v in vals.items():
            ytd[k] = r2(ytd.get(k, 0.0) + v)
        if m in months:
            out.append({"month": m, "values": vals, "ytd": dict(ytd)})
    return out


RHEINWERK_BEFORE = [Month(2026, mm, 3850.00) for mm in (3, 4, 5, 6, 7)]  # employed since 1 March 2026
RHEINWERK = [
    Month(2026, 8, 3850.00),
    Month(2026, 9, 3850.00, "Leistungsprämie", 500.00, tax_rate=0.1536),
    Month(2026, 10, 3850.00, "Überstunden (12 Std.)", 180.00, tax_rate=0.1397),
]
RHEINWERK_PERSONAL = [("VWL-Sparvertrag", 40.00), ("Jobrad-Leasing", 61.25)]

BLUEFIN = [Month(2026, 1, 1800.00, tax_rate=0.0545), Month(2026, 2, 1800.00, "Overtime (10 h)", 150.00, tax_rate=0.0612)]

CAFE_HOURS, CAFE_RATE, CAFE_MEALS = 40.0, 14.50, 12.00

MONTH_DE = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
            "November", "Dezember"]
MONTH_EN = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
            "November", "December"]


# ---- drawing helpers -------------------------------------------------------------------------------------------

class Page:
    def __init__(self, doc):
        self.page = doc.new_page()

    def text(self, x: float, y: float, s: str, size: float = 9, bold: bool = False) -> None:
        self.page.insert_text((x, y), s, fontname="hebo" if bold else "helv", fontsize=size)

    def right(self, x_right: float, y: float, s: str, size: float = 9, bold: bool = False) -> None:
        import pymupdf

        font = "hebo" if bold else "helv"
        self.page.insert_text((x_right - pymupdf.get_text_length(s, font, size), y), s, fontname=font, fontsize=size)

    def rule(self, y: float, x0: float = 48, x1: float = 548) -> None:
        self.page.draw_line((x0, y), (x1, y), width=0.4)


def _save(doc, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    doc.close()


def _rheinwerk_payslip(path: Path, item: dict) -> None:
    import pymupdf

    m: Month = item["month"]
    v, y_ = item["values"], item["ytd"]
    doc = pymupdf.open()
    p = Page(doc)
    p.text(48, 50, "Rheinwerk Logistik GmbH · Hafenstraße 12 · 53111 Bonn", 8)
    p.text(48, 78, f"Abrechnung der Brutto/Netto-Bezüge für {MONTH_DE[m.month - 1]} {m.year}", 12, bold=True)
    p.text(48, 100, "Herrn Max Beispiel · Musterweg 7 · 53115 Bonn", 9)
    p.text(48, 116, "Personal-Nr. 00417    Steuerklasse 1    Konfession rk    Eintritt 01.03.2026    "
                    "Geburtsdatum 14.07.2001", 8)
    p.rule(124)

    y = 144
    p.text(48, y, "Bezüge", bold=True)
    p.right(420, y, "Betrag", bold=True)
    y += 14
    rows = [("Gehalt", m.salary)] + ([(m.extra_label, m.extra)] if m.extra_label else [])
    for label, amount in rows:
        p.text(48, y, label)
        p.right(420, y, de(amount))
        y += 13
    p.text(48, y, "Gesamtbrutto", bold=True)
    p.right(420, y, de(v["gross"]), bold=True)
    y += 34

    p.text(48, y, "Steuer- und Sozialversicherungsabzüge", bold=True)
    p.right(420, y, "Monat", bold=True)
    p.right(520, y, "Jahr", bold=True)
    y += 14
    table = [("Gesamtbrutto", "gross"), ("Lohnsteuer", "income_tax"), ("Solidaritätszuschlag", "solidarity"),
             ("Kirchensteuer", "church_tax"), ("KV-Beitrag", "health_ins"), ("RV-Beitrag", "pension_ins"),
             ("AV-Beitrag", "unemployment_ins"), ("PV-Beitrag", "care_ins"), ("Nettoverdienst", "net")]
    for label, key in table:
        p.text(48, y, label, bold=key == "net")
        p.right(420, y, de(v[key]), bold=key == "net")
        p.right(520, y, de(y_[key]), bold=key == "net")
        y += 13
    y += 21

    p.text(48, y, "Persönliche Be-/Abzüge", bold=True)
    p.right(420, y, "Betrag", bold=True)
    y += 14
    for label, amount in RHEINWERK_PERSONAL:
        p.text(48, y, label)
        p.right(420, y, de(amount) + "-")
        y += 13
    p.text(48, y, "Auszahlungsbetrag", bold=True)
    p.right(420, y, de(v["payout"]), bold=True)
    y += 40
    p.rule(y - 12)
    p.text(48, y, f"Überweisung an DE12 3705 0198 0000 1234 56 (Sparkasse KölnBonn)    {de(v['payout'])} EUR", 8)
    p.text(48, y + 14, "Bitte prüfen Sie Ihre Abrechnung und melden Sie Fehler innerhalb von vier Wochen.", 8)
    _save(doc, path)


def _cafe_payslip(path: Path) -> dict:
    import pymupdf

    gross = r2(CAFE_HOURS * CAFE_RATE)
    pension = r2(gross * RATES["pension_ins"])
    net = r2(gross - pension)
    payout = r2(net - CAFE_MEALS)
    doc = pymupdf.open()
    p = Page(doc)
    p.text(48, 50, "Campus Café Poppelsdorf · Inh. Johanna Vogel · Meckenheimer Allee 40 · 53115 Bonn", 8)
    p.text(48, 78, "Verdienstabrechnung Werkstudent", 12, bold=True)
    p.text(48, 98, "Abrechnungszeitraum 01.10.2026 - 31.10.2026", 9)
    p.text(48, 112, "Arbeitnehmer: Max Beispiel    Pers.-Nr. 12    Werkstudent (nur RV-pflichtig)", 9)
    p.rule(122)
    # column labels above the amounts, no labels beside them (like the "Gesamtkosten  Auszahlungsbetrag" row)
    labels = ["Stunden", "Stundenlohn", "Brutto", "RV-Beitrag", "Netto", "Personalessen", "Auszahlungsbetrag"]
    xs = [108, 140, 220, 300, 370, 440, 548]
    for label, x in zip(labels, xs):
        p.right(x, 144, label, 8, bold=True)
    values = [de(CAFE_HOURS), de(CAFE_RATE), de(gross), de(pension), de(net), de(CAFE_MEALS), de(payout)]
    for val, x in zip(values, xs):
        p.right(x, 160, val, 9)
    p.text(48, 200, "Der Auszahlungsbetrag wird zum Monatsende auf Ihr Konto überwiesen.", 8)
    _save(doc, path)
    return {"gross": gross, "pension_ins": pension, "net": net, "payout": payout}


def _bluefin_payslip(path: Path, item: dict) -> None:
    import pymupdf

    m: Month = item["month"]
    v, y_ = item["values"], item["ytd"]
    doc = pymupdf.open()
    p = Page(doc)
    p.text(48, 50, "Bluefin Data Services GmbH · Rheinallee 3 · 53173 Bonn", 8)
    p.text(48, 78, "Payslip", 14, bold=True)
    last_day = {1: 30, 2: 27}[m.month]
    p.text(48, 98, f"Pay period: {MONTH_EN[m.month - 1]} {m.year}        Pay date: {last_day:02d}.{m.month:02d}.{m.year}", 9)
    p.text(48, 112, "Employee: Max Beispiel    Employee ID: BF-2291    Position: Data Engineering Intern", 9)
    p.rule(122)
    y = 142
    p.text(48, y, "Description", bold=True)
    p.right(420, y, "This period", bold=True)
    p.right(520, y, "Year to date", bold=True)
    y += 14
    rows = [("Base salary", m.salary, None)] + ([(m.extra_label, m.extra, None)] if m.extra_label else [])
    rows += [("Gross pay", v["gross"], y_["gross"]), ("Income tax", v["income_tax"], y_["income_tax"]),
             ("Church tax", v["church_tax"], y_["church_tax"]),
             ("Health insurance", v["health_ins"], y_["health_ins"]),
             ("Pension insurance", v["pension_ins"], y_["pension_ins"]),
             ("Unemployment insurance", v["unemployment_ins"], y_["unemployment_ins"]),
             ("Long-term care insurance", v["care_ins"], y_["care_ins"]), ("Net pay", v["net"], y_["net"])]
    for label, month_v, ytd_v in rows:
        p.text(48, y, label, bold=label == "Net pay")
        p.right(420, y, en(month_v), bold=label == "Net pay")
        if ytd_v is not None:
            p.right(520, y, en(ytd_v), bold=label == "Net pay")
        y += 13
    y += 30
    p.text(48, y, f"Amount paid to bank account DE44 3804 0007 0123 4567 89:   EUR {en(v['payout'])}", 9)
    _save(doc, path)


def _invoice_elektro(path: Path) -> dict:
    import pymupdf

    items = [("1", "Steckdosen erneuert (Küche)", 4, 35.00), ("2", "Arbeitszeit Elektriker (Std.)", 6, 85.00),
             ("3", "Fehlerstromschutzschalter", 1, 190.00)]
    net = r2(sum(q * u for _, _, q, u in items))
    vat = r2(net * 0.19)
    total = r2(net + vat)
    doc = pymupdf.open()
    p = Page(doc)
    p.text(48, 50, "Elektro Schmitz GmbH · Kölnstraße 88 · 53111 Bonn · USt-IdNr. DE298765432", 8)
    p.text(48, 70, "Herrn Max Beispiel · Musterweg 7 · 53115 Bonn", 9)
    p.text(48, 100, "Rechnung", 16, bold=True)
    p.text(48, 120, "Rechnungs-Nr.: RE-2026-0412", 9)
    p.text(48, 133, "Rechnungsdatum: 12.03.2026", 9)
    p.text(48, 146, "Leistungsdatum: 10.03.2026", 9)
    y = 176
    for x, h in ((48, "Pos."), (80, "Beschreibung")):
        p.text(x, y, h, bold=True)
    p.right(360, y, "Menge", bold=True)
    p.right(440, y, "Einzelpreis", bold=True)
    p.right(530, y, "Gesamt", bold=True)
    y += 14
    for pos, desc, qty, unit in items:
        p.text(48, y, pos)
        p.text(80, y, desc)
        p.right(360, y, str(qty))
        p.right(440, y, de(unit))
        p.right(530, y, de(qty * unit))
        y += 13
    y += 6
    for label, amount, bold in (("Nettobetrag", net, False), ("zzgl. 19 % MwSt.", vat, False),
                                ("Gesamtbetrag", total, True)):
        p.text(380, y, label, bold=bold)
        p.right(530, y, de(amount), bold=bold)
        y += 13
    p.text(48, y + 30, "Bitte überweisen Sie den Betrag bis zum 26.03.2026 auf DE91 3705 0198 0045 6789 01.", 8)
    p.text(48, y + 44, "Vielen Dank für Ihren Auftrag!", 8)
    _save(doc, path)
    return {"net": net, "vat": vat, "total": total, "number": "RE-2026-0412", "date": "12.03.2026"}


def _invoice_hosting(path: Path) -> dict:
    import pymupdf

    items = [("Managed VPS M (May 2026)", 1, 99.00), ("Backup storage 100 GB", 1, 21.00)]
    net = r2(sum(q * u for _, q, u in items))
    vat = r2(net * 0.19)
    total = r2(net + vat)
    doc = pymupdf.open()
    p = Page(doc)
    p.text(48, 50, "Cloudnest Hosting GmbH · Am Hof 5 · 50667 Köln · VAT ID DE312345678", 8)
    p.text(48, 84, "INVOICE INV-77381", 16, bold=True)
    p.text(48, 104, "Invoice date: 5 May 2026", 9)
    p.text(48, 117, "Due date: 19 May 2026", 9)
    p.text(48, 130, "Customer: Max Beispiel, Musterweg 7, 53115 Bonn", 9)
    y = 160
    p.text(48, y, "Description", bold=True)
    p.right(360, y, "Qty", bold=True)
    p.right(440, y, "Unit price", bold=True)
    p.right(530, y, "Amount", bold=True)
    y += 14
    for desc, qty, unit in items:
        p.text(48, y, desc)
        p.right(360, y, str(qty))
        p.right(440, y, en(unit))
        p.right(530, y, en(qty * unit))
        y += 13
    y += 6
    for label, amount in (("Subtotal", net), ("VAT 19%", vat), ("Total due (EUR)", total)):
        p.text(380, y, label, bold=label.startswith("Total"))
        p.right(530, y, en(amount), bold=label.startswith("Total"))
        y += 13
    p.text(48, y + 30, "Paid by SEPA direct debit. Thank you for hosting with Cloudnest.", 8)
    _save(doc, path)
    return {"net": net, "vat": vat, "total": total, "number": "INV-77381", "date": "5 May 2026"}


def _invoice_books(path: Path) -> dict:
    import pymupdf

    items = [("Fachbuch: Designing Data-Intensive Applications", 1, 45.00, 7),
             ("USB-Stick 32 GB", 1, 12.90, 19), ("Notizbuch A5 kariert", 2, 6.50, 19)]
    total = r2(sum(q * u for _, q, u, _ in items))
    vat7 = r2(sum(q * u for _, q, u, r in items if r == 7) * 7 / 107)
    vat19 = r2(sum(q * u for _, q, u, r in items if r == 19) * 19 / 119)
    vat = r2(vat7 + vat19)
    net = r2(total - vat)
    doc = pymupdf.open()
    p = Page(doc)
    p.text(48, 50, "Buchhandlung Lesezeichen · Bonngasse 21 · 53111 Bonn", 8)
    p.text(48, 84, "Rechnung", 16, bold=True)
    p.text(48, 104, "Rechnung Nr. 2026-1187", 9)
    p.text(48, 117, "Datum: 18.06.2026", 9)
    y = 150
    p.text(48, y, "Artikel", bold=True)
    p.right(360, y, "Menge", bold=True)
    p.right(420, y, "MwSt.", bold=True)
    p.right(530, y, "Preis", bold=True)
    y += 14
    for desc, qty, unit, rate in items:
        p.text(48, y, desc)
        p.right(360, y, str(qty))
        p.right(420, y, f"{rate} %")
        p.right(530, y, de(qty * unit))
        y += 13
    y += 6
    for label, amount in (("Nettobetrag", net), ("MwSt. 7 %", vat7), ("MwSt. 19 %", vat19),
                          ("MwSt. gesamt", vat), ("Gesamtbetrag", total)):
        p.text(380, y, label, bold=label == "Gesamtbetrag")
        p.right(530, y, de(amount), bold=label == "Gesamtbetrag")
        y += 13
    p.text(48, y + 30, "Bezahlt mit EC-Karte. Alle Preise inkl. gesetzlicher MwSt.", 8)
    _save(doc, path)
    return {"net": net, "vat": vat, "vat7": vat7, "vat19": vat19, "total": total, "number": "2026-1187",
            "date": "18.06.2026"}


def _invoice_bike(path: Path) -> dict:
    import pymupdf

    total = 125.00
    net = r2(total / 1.19)
    vat = r2(total - net)
    doc = pymupdf.open()
    p = Page(doc)
    p.text(48, 50, "Fahrradwerkstatt Speiche · Endenicher Straße 9 · 53115 Bonn", 8)
    p.text(48, 84, "Rechnung", 16, bold=True)
    p.text(48, 104, "Nr. FS-0931        Datum 02.09.2026", 9)
    p.text(48, 120, "Leistung: Inspektion, neue Bremsbeläge vorne und hinten, Schlauch 28 Zoll", 9)
    for x, h in ((300, "Netto"), (400, "MwSt 19%"), (520, "Gesamt")):
        p.right(x, 150, h, 9, bold=True)
    for x, v in ((300, net), (400, vat), (520, total)):
        p.right(x, 164, de(v), 10)
    p.text(48, 200, "Betrag dankend in bar erhalten.", 8)
    _save(doc, path)
    return {"net": net, "vat": vat, "total": total, "number": "FS-0931", "date": "02.09.2026"}


def _prose_pdf(path: Path, paras: list[str]) -> None:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    y = 56
    for para in paras:
        h = 16 + 13 * (len(para) // 88 + 1)
        page.insert_textbox(pymupdf.Rect(56, y, 540, y + h), para, fontsize=10, fontname="helv")
        y += h
    _save(doc, path)


LEASE = [
    "Mietvertrag für Wohnraum",
    "Zwischen Familie Albers (Vermieter) und Max Beispiel (Mieter) wird folgender Mietvertrag über die Wohnung "
    "Musterweg 7, 2. OG links, 53115 Bonn-Poppelsdorf geschlossen.",
    "§ 1 Mietbeginn: Das Mietverhältnis beginnt am 01.03.2026 und läuft auf unbestimmte Zeit.",
    "§ 3 Miete: Die monatliche Kaltmiete beträgt 690,00 Euro. Für Betriebskosten ist eine monatliche Vorauszahlung "
    "von 145,00 Euro zu leisten. Die Miete ist bis zum dritten Werktag eines Monats zu zahlen.",
    "§ 5 Mietsicherheit: Der Mieter leistet eine Kaution in Höhe von 2.070,00 Euro (drei Kaltmieten).",
    "Bonn, 10.02.2026",
]
INSURANCE = [
    "Rheinland Haftpflicht VVaG · Postfach 1100 · 50000 Köln",
    "Beitragsanpassung Ihrer Privathaftpflichtversicherung, Vertrag PH-4471-0938",
    "Sehr geehrter Herr Beispiel, aufgrund gestiegener Schadenaufwendungen passen wir den Beitrag an. Ihr "
    "Jahresbeitrag ändert sich ab dem 01.01.2027 von 64,80 € auf 71,40 €. Die Deckungssumme von 10 Mio. € bleibt "
    "unverändert.",
    "Köln, 14.11.2026",
]
TAX_CERT = [
    "Ausdruck der elektronischen Lohnsteuerbescheinigung für 2025",
    "Arbeitgeber: Bluefin Data Services GmbH, Bonn. Arbeitnehmer: Max Beispiel, Steuer-ID 12 345 678 901.",
    "Dauer des Dienstverhältnisses: 01.01.2025 - 31.12.2025",
    "3. Bruttoarbeitslohn: 24.600,00 EUR",
    "4. Einbehaltene Lohnsteuer: 2.950,20 EUR",
    "6. Einbehaltene Kirchensteuer des Arbeitnehmers: 236,01 EUR",
]


def _bank_statement(path: Path, payouts: dict[str, float]) -> None:
    import pymupdf

    doc = pymupdf.open()
    p = Page(doc)
    p.text(48, 50, "Sparkasse KölnBonn", 10, bold=True)
    p.text(48, 70, "Kontoauszug Nr. 10/2026 · Girokonto DE12 3705 0198 0000 1234 56 · Max Beispiel", 9)
    y = 100
    p.text(48, y, "Datum", bold=True)
    p.text(110, y, "Buchungstext", bold=True)
    p.right(530, y, "Betrag EUR", bold=True)
    y += 14
    rows = [("01.10.2026", "Dauerauftrag Familie Albers Miete Oktober", "-835,00"),
            ("02.10.2026", "Lastschrift Cloudnest Hosting GmbH", "-142,80"),
            ("15.10.2026", "Kartenzahlung REWE Bonn", "-63,47"),
            ("30.10.2026", "Gutschrift Rheinwerk Logistik GmbH Gehalt 10/2026", de(payouts["rheinwerk"])),
            ("31.10.2026", "Gutschrift Campus Café Poppelsdorf Lohn 10/2026", de(payouts["cafe"]))]
    for d, t, a in rows:
        p.text(48, y, d)
        p.text(110, y, t)
        p.right(530, y, a)
        y += 13
    _save(doc, path)


def build_synthetic_folder(dest: Path) -> dict:
    """Writes the documents under dest and returns the values they hold (for tests and the eval cases)."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    personal = sum(a for _, a in RHEINWERK_PERSONAL)
    rheinwerk = payslip_values(RHEINWERK, RHEINWERK_BEFORE, personal)
    for item in rheinwerk:
        m = item["month"]
        _rheinwerk_payslip(dest / "Gehalt" / f"Brutto-Netto-Abrechnung_{m.year}-{m.month:02d}.pdf", item)
    bluefin = payslip_values(BLUEFIN, [], 0.0)
    for item in bluefin:
        m = item["month"]
        _bluefin_payslip(dest / "Gehalt" / "Bluefin" / f"Payslip_{MONTH_EN[m.month - 1]}_{m.year}.pdf", item)
    cafe = _cafe_payslip(dest / "Gehalt" / "Campus_Cafe_Abrechnung_Okt_2026.pdf")
    invoices = {
        "elektro": _invoice_elektro(dest / "Rechnungen" / "Rechnung_Elektro_Schmitz.pdf"),
        "hosting": _invoice_hosting(dest / "Rechnungen" / "Cloudnest_Invoice_INV-77381.pdf"),
        "books": _invoice_books(dest / "Rechnungen" / "Rechnung_Buchhandlung_Lesezeichen.pdf"),
        "bike": _invoice_bike(dest / "Rechnungen" / "Fahrradwerkstatt_Rechnung.pdf"),
    }
    _prose_pdf(dest / "Wohnung" / "Mietvertrag_Musterweg_7.pdf", LEASE)
    _prose_pdf(dest / "Versicherung" / "Haftpflicht_Beitragsanpassung_2027.pdf", INSURANCE)
    _prose_pdf(dest / "Steuer" / "Lohnsteuerbescheinigung_2025.pdf", TAX_CERT)
    oct_rw = next(i for i in rheinwerk if i["month"].month == 10)
    _bank_statement(dest / "Bank" / "Kontoauszug_2026-10.pdf",
                    {"rheinwerk": oct_rw["values"]["payout"], "cafe": cafe["payout"]})
    return {"rheinwerk": rheinwerk, "bluefin": bluefin, "cafe": cafe, "invoices": invoices}


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m tests.fixtures.synthetic_docs <folder>")
        return 2
    values = build_synthetic_folder(Path(argv[0]))
    for item in values["rheinwerk"] + values["bluefin"]:
        m = item["month"]
        print(f"{m.year}-{m.month:02d}", {k: de(v) for k, v in item["values"].items()})
        print("   ytd", {k: de(v) for k, v in item["ytd"].items()})
    print("cafe", {k: de(v) for k, v in values["cafe"].items()})
    for k, inv in values["invoices"].items():
        print(k, {a: (de(b) if isinstance(b, float) else b) for a, b in inv.items()})
    print(f"Wrote synthetic documents to {argv[0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
