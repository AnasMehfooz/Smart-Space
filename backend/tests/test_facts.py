"""SS-3 building blocks without the app: question reading (EN/DE), months, field reading from page text, and the
amount check of the chat."""

from __future__ import annotations

import pytest

from app.services.chat import asks_for_amount, question_language, ungrounded_amounts
from app.services.facts import (
    asked_periods,
    doc_kind,
    extract_facts,
    name_period,
    page_period,
    parse_question,
    question_kind,
)


@pytest.mark.parametrize("q,kind,fields,periods,ytd,leftovers", [
    ("Wie hoch war mein Nettoverdienst im Oktober 2026?", "payslip", ["net"], [(2026, 10)], False, []),
    ("What was my gross pay in September 2026?", "payslip", ["gross"], [(2026, 9)], False, []),
    ("Was war der Auszahlungsbetrag im September?", "payslip", ["payout"], [(None, 9)], False, []),
    ("Nettoauszahlung Okt. 2026", "payslip", ["payout"], [(2026, 10)], False, []),  # one word, one field
    ("How much did Rheinwerk pay out to me in October 2026?", "payslip", ["payout"], [(2026, 10)], False,
     ["rheinwerk"]),
    ("Wie hoch ist mein Gesamtbrutto im Jahr 2026 bisher?", "payslip", ["gross"], [], True, []),
    ("What is the year-to-date gross on my September payslip?", "payslip", ["gross"], [(None, 9)], True, []),
    ("Brutto und Netto im September und Oktober 2026", "payslip", ["net", "gross"], [(2026, 9), (2026, 10)], False,
     []),
    ("Lohnsteuer 10/2026", "payslip", ["income_tax"], [(2026, 10)], False, []),
    ("Wie hoch ist der Gesamtbetrag der Rechnung von Elektro Schmitz?", "invoice", ["total"], [], False,
     ["elektro", "schmitz"]),
    ("How much VAT was on the Elektro Schmitz invoice?", "invoice", ["vat"], [], False, ["elektro", "schmitz"]),
    ("What is the invoice number of the Cloudnest invoice?", "invoice", ["number"], [], False, ["cloudnest"]),
    ("Stromrechnung Juli 2026, wie viel?", "invoice", ["total"], [(2026, 7)], False, ["stromrechnung"]),
])
def test_parse_question(q, kind, fields, periods, ytd, leftovers):
    a = parse_question(q)
    assert a is not None, q
    assert (a.kind, a.fields, a.periods, a.ytd, a.leftovers) == (kind, fields, periods, ytd, leftovers)


@pytest.mark.parametrize("q", [
    "Why was my net pay lower in October than in September?",  # explanation
    "Vergleiche mein Netto im September und Oktober",  # comparison
    "What was my net pay last month?",  # relative to today: let the model see the dates
    "Wie hoch war mein Netto im Vormonat?",
    "Is 2.573,65 my net pay for October?",  # checks a number the user gives
    "What was my net pay (not the payout) in September 2026?",  # negation
    "May I see my payslip?",  # no field asked; "may" is no month
    "Wie hoch ist die Kaltmiete?",  # not a payslip or invoice field
    "What is the sum of all my invoices this year?",
    "When is the Elektro Schmitz invoice due?",  # due date is not the invoice date
    "Zeige alle Abrechnungen",
])
def test_questions_left_to_the_model(q):
    assert parse_question(q) is None


def test_asked_periods():
    assert asked_periods("net pay in may 2026") == [(2026, 5)]
    assert asked_periods("may I see the March invoice") == [(None, 3)]
    assert asked_periods("Netto September und Oktober 2026") == [(2026, 9), (2026, 10)]
    assert asked_periods("Oktober 2025 und Oktober 2026") == [(2025, 10), (2026, 10)]
    assert asked_periods("payslip 2026-02") == [(2026, 2)]
    assert asked_periods("dec") == []  # an abbreviation alone is too easily something else
    assert asked_periods("what is the mar total") == []


def test_question_kind():
    assert question_kind("Netto im Oktober") == "payslip"
    assert question_kind("Rechnung März") == "invoice"
    assert question_kind("Was steht im Mietvertrag zum März?") is None


def test_page_and_name_period():
    assert page_period("Abrechnung der Brutto/Netto-Bezüge für Oktober 2026\nEintritt 01.03.2026") == "2026-10"
    assert page_period("Abrechnungszeitraum 01.10.2026 - 31.10.2026") == "2026-10"
    assert page_period("Pay period: February 2026    Pay date: 27.02.2026") == "2026-02"
    assert page_period("Rechnungsdatum: 12.03.2026\nFällig am 26.04.2026") == "2026-03"
    assert page_period("Geburtsdatum 14.07.2001") is None  # an unlabelled date says nothing about the month
    assert page_period("März 2026 und April 2026") is None  # a tie: unclear
    assert name_period("Brutto-Netto-Abrechnung-Oktober-2026.pdf") == "2026-10"
    assert name_period("2026-10_Gehalt.pdf") == "2026-10"
    assert name_period("Lohn_10_2026.pdf") == "2026-10"
    assert name_period("Rechnung_Elektro.pdf") is None


def test_doc_kind():
    assert doc_kind("Abrechnung der Brutto/Netto-Bezüge für Mai 2024", "x.pdf") == "payslip"
    assert doc_kind("INVOICE INV-1\nTotal due 12.00", "x.pdf") == "invoice"
    assert doc_kind("Nebenkostenabrechnung 2025", "x.pdf") == "other"  # an "Abrechnung" is no invoice
    assert doc_kind("Mietvertrag", "Rechnung_2026.pdf") == "invoice"


PAYSLIP_TEXT = """Abrechnung der Brutto/Netto-Bezüge für Mai 2024
Bezeichnung lfd. Monat Jahr
Gesamtbrutto 3.200,00 16.000,00
Lohnsteuer 412,50 2.062,50
Nettobezug 2.106,33 10.531,65
Gesamtbrutto · lfd. Monat: 3.200,00
Gesamtbrutto · Jahr: 16.000,00
Lohnsteuer · lfd. Monat: 412,50
Lohnsteuer · Jahr: 2.062,50
Nettobezug · lfd. Monat: 2.106,33
Nettobezug · Jahr: 10.531,65
Steuer-Brutto 3.150,00
Auszahlungsbetrag 2.006,33
"""


def test_extract_payslip_fields():
    f = extract_facts([(1, PAYSLIP_TEXT)], "Abrechnung.pdf")
    got = {(x.field, x.scope): x.value for x in f.fields}
    assert f.kind == "payslip" and f.period == "2024-05"
    assert got[("gross", "month")] == "3.200,00" and got[("gross", "ytd")] == "16.000,00"  # not the Steuer-Brutto
    assert got[("income_tax", "month")] == "412,50" and got[("income_tax", "ytd")] == "2.062,50"
    assert got[("net", "month")] == "2.106,33" and got[("net", "ytd")] == "10.531,65"
    assert got[("payout", "month")] == "2.006,33"
    assert ("gross", "month") in got and ("payout", "ytd") not in got


def test_disagreeing_lines_give_no_value():
    text = PAYSLIP_TEXT + "Auszahlungsbetrag 1.999,00\n"  # two payouts on one page: better none than a guess
    got = {(x.field, x.scope) for x in extract_facts([(1, text)], "a.pdf").fields}
    assert ("payout", "month") not in got and ("net", "month") in got


def test_multi_month_pdf_keeps_each_page_month():
    p1 = "Gehaltsabrechnung Januar 2026\nNettoverdienst 2.000,00\n"
    p2 = "Gehaltsabrechnung Februar 2026\nNettoverdienst 2.100,00\n"
    f = extract_facts([(1, p1), (2, p2)], "Abrechnungen_2026.pdf")
    assert f.period is None
    assert {(x.period, x.value) for x in f.fields if x.field == "net"} == {("2026-01", "2.000,00"),
                                                                            ("2026-02", "2.100,00")}


def test_invoice_fields_and_line_items():
    text = """INVOICE INV-30981
Invoice date: 3 June 2024
USB-C dock · Amount: 179.80
Monitor arm · Amount: 1,049.00
Subtotal · Amount: 1,228.80
VAT 19% · Amount: 233.47
Total due · Amount: 1,462.27
Payment within 14 days."""
    f = extract_facts([(1, text)], "inv.pdf")
    got = {x.field: x.value for x in f.fields}
    assert f.kind == "invoice" and f.period == "2024-06"
    assert got == {"net": "1,228.80", "vat": "233.47", "total": "1,462.27", "number": "INV-30981",
                   "date": "3 June 2024"}


def test_two_vat_rates_give_no_vat():
    text = "Rechnung Nr. 1\nDatum: 18.06.2026\nMwSt. 7 % 2,94\nMwSt. 19 % 4,14\nGesamtbetrag 70,90\n"
    got = {x.field for x in extract_facts([(1, text)], "r.pdf").fields}
    assert "vat" not in got and "total" in got


def test_ungrounded_amounts():
    src = ["Kaltmiete 950,00 Euro, Nebenkosten 180,00 Euro, Kaution 2.850,00 Euro"]
    assert ungrounded_amounts("Die Kaltmiete beträgt 950,00 € [1].", src) == []
    assert ungrounded_amounts("Rent is 950.00 EUR.", src) == []  # same value, other spelling
    assert ungrounded_amounts("Zusammen 1.130,00 € (950,00 + 180,00).", src) == []  # a sum of two source amounts
    assert ungrounded_amounts("Die Miete beträgt 905,00 €.", src) == ["905,00"]  # digits swapped
    assert ungrounded_amounts("Seit 01.03.2026, 3 Zimmer.", src) == []  # dates and counts are not amounts
    assert ungrounded_amounts("Du hast 1.234,56 genannt.", src, "Ist 1.234,56 richtig?") == []  # from the question


def test_amount_questions_and_language():
    assert asks_for_amount("Wie hoch ist die Kaltmiete?") and asks_for_amount("What was my net pay?")
    assert not asks_for_amount("Where is my rental contract?")
    assert question_language("Netto Oktober?") == "de"
    assert question_language("net pay october?") == "en"
