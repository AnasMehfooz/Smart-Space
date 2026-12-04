import pytest

from app.services.extractors import ExtractError, extract, kind_for_ext
from app.services.extractors.image_ocr import OcrEngine
from tests.fixtures.make_fixtures import _docx, _pdf, _pptx, _scanned_pdf, _text_image, DOCX, PPTX


def test_kind_for_ext():
    assert kind_for_ext("PDF") == "document" and kind_for_ext("png") == "image"
    assert kind_for_ext("mp3") is None and kind_for_ext("exe") is None


def test_pdf_text_with_pages(tmp_path):
    p = tmp_path / "a.pdf"
    _pdf(p, "Seite eins: Mietvertrag über 950 Euro.\n\n" + "Absatz. " * 600)
    r = extract(p, "pdf", max_pdf_pages=500, ocr=None)
    assert r.page_count >= 2 and r.segments[0].page == 1
    assert "Mietvertrag über 950 Euro" in r.segments[0].text


def _payslip_pdf(path):
    """A payroll-style page: a Courier amount whose decimal comma is a drawn line, a date box with a tick between
    every pair of digits, and amounts printed under column labels on the line above."""
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    cw = 6.0  # Courier at 10 pt: every character is 6 pt wide

    def text(x, y, s, size=10):
        page.insert_text((x, y), s, fontname="cour", fontsize=size)

    def tick(x, y):
        page.draw_line((x, y - 0.6), (x, y + 1.6), width=0.24)

    text(48, 100, "Gesamt-Brutto 11.95814")
    tick(48 + cw * len("Gesamt-Brutto 11.958"), 100)  # the comma, drawn between "8" and "1"
    text(48, 130, "Datum 100505")
    tick(48 + cw * len("Datum 10"), 130)
    tick(48 + cw * len("Datum 1005"), 130)
    text(300, 160, "Gesamtkosten", size=7)
    text(420, 160, "Auszahlungsbetrag", size=7)
    text(300, 172, "104,12")
    text(420, 172, "982,90")
    doc.save(str(path))
    doc.close()


def test_pdf_drawn_commas_and_column_labels(tmp_path):
    p = tmp_path / "payslip.pdf"
    _payslip_pdf(p)
    t = extract(p, "pdf", max_pdf_pages=500, ocr=None).segments[0].text
    assert "11.958,14" in t and "11.95814" not in t  # the drawn comma is back
    assert "100505" in t  # a date box (a tick between every pair of digits) is left alone
    assert "Gesamtkosten: 104,12" in t and "Auszahlungsbetrag: 982,90" in t  # each amount gets its column label
    assert "Gesamt-Brutto 11.958,14" in t  # labelled on its own line: nothing added


def _right(page, x_right, y, s, size=9):
    """Right-aligned amount, like a payroll or invoice column."""
    import pymupdf

    page.insert_text((x_right - pymupdf.get_text_length(s, "helv", size), y), s, fontname="helv", fontsize=size)


def _table_payslip_pdf(path):
    """A payslip table with made-up numbers: a two-line "lfd. / Monat" and a "Jahr" header far above the rows, one
    monthly amount with a drawn decimal comma, and a closing sentence under the table."""
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()

    def text(x, y, s, size=9, font="helv"):
        page.insert_text((x, y), s, fontname=font, fontsize=size)

    text(48, 60, "Abrechnung der Brutto/Netto-Bezüge für Mai 2024", 11)
    text(48, 120, "Bezeichnung")
    text(330, 112, "lfd.")
    text(330, 120, "Monat")
    text(450, 120, "Jahr")
    rows = [("Gesamtbrutto", "3.200,00", "16.000,00"), ("Lohnsteuer", "412,50", "2.062,50"),
            ("Solidaritätszuschlag", "0,00", "0,00"), ("Auszahlungsbetrag", "2.006,33", "10.031,65")]
    y = 136
    for label, month, year in rows:
        text(48, y, label)
        _right(page, 370, y, month)
        _right(page, 490, y, year)
        y += 13
    # Nettobezug 2.106,33 in Courier with the comma drawn as a tick (reads "2.10633" without the fix)
    text(48, y, "Nettobezug")
    cw = 6.0
    text(370 - cw * 7, y, "2.10633", size=10, font="cour")
    page.draw_line((370 - cw * 2, y - 0.6), (370 - cw * 2, y + 1.6), width=0.24)
    _right(page, 490, y, "10.531,65")
    text(48, y + 40, "Bitte prüfen Sie die Angaben und melden Sie Fehler an die Personalabteilung.")
    doc.save(str(path))
    doc.close()


def test_pdf_payslip_table_month_and_year(tmp_path):
    from app.services.chunker import chunk_segments

    p = tmp_path / "payslip_table.pdf"
    _table_payslip_pdf(p)
    seg = extract(p, "pdf", max_pdf_pages=5, ocr=None).segments[0]
    t = seg.text
    assert "Gesamtbrutto · lfd. Monat: 3.200,00" in t and "Gesamtbrutto · Jahr: 16.000,00" in t
    assert "Lohnsteuer · lfd. Monat: 412,50" in t and "Lohnsteuer · Jahr: 2.062,50" in t
    assert "Solidaritätszuschlag · lfd. Monat: 0,00" in t and "Solidaritätszuschlag · Jahr: 0,00" in t
    assert "Auszahlungsbetrag · lfd. Monat: 2.006,33" in t and "Auszahlungsbetrag · Jahr: 10.031,65" in t
    assert "Nettobezug · lfd. Monat: 2.106,33" in t  # drawn comma restored inside the table too
    assert "Nettobezug · Jahr: 10.531,65" in t
    # the plain text is kept, and the labelled lines follow the table's last row, before the closing sentence
    plain = [line.split() for line in t.splitlines()]
    assert ["Gesamtbrutto", "3.200,00", "16.000,00"] in plain
    assert t.index("Nettobezug") < t.index("Gesamtbrutto · lfd. Monat") < t.index("Bitte prüfen")
    # one chunk holds the page heading (the month) and the labelled lines together
    chunks = chunk_segments([seg])
    assert any("Mai 2024" in c.text and "Auszahlungsbetrag · lfd. Monat: 2.006,33" in c.text for c in chunks)


def _table_invoice_pdf(path):
    """An invoice with made-up numbers: item rows under "Unit price" / "Amount" and totals in the Amount column."""
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()

    def text(x, y, s, size=9):
        page.insert_text((x, y), s, fontname="helv", fontsize=size)

    text(48, 60, "INVOICE INV-30981", 14)
    text(48, 80, "Invoice date: 3 June 2024")
    for x, h in ((48, "Pos"), (80, "Description"), (300, "Qty"), (380, "Unit price"), (480, "Amount")):
        text(x, 120, h)
    items = [("1", "USB-C dock", "2", "89.90", "179.80"), ("2", "Monitor arm", "1", "1,049.00", "1,049.00")]
    y = 136
    for pos, desc, qty, unit, amount in items:
        text(48, y, pos)
        text(80, y, desc)
        text(300, y, qty)
        _right(page, 420, y, unit)
        _right(page, 520, y, amount)
        y += 13
    for label, amount in (("Subtotal", "1,228.80"), ("VAT 19%", "233.47"), ("Total due", "1,462.27")):
        text(380, y + 6, label)
        _right(page, 520, y + 6, amount)
        y += 13
    text(48, y + 40, "Payment within 14 days. Thank you for your order.")
    doc.save(str(path))
    doc.close()


def test_pdf_invoice_table(tmp_path):
    p = tmp_path / "invoice.pdf"
    _table_invoice_pdf(p)
    t = extract(p, "pdf", max_pdf_pages=5, ocr=None).segments[0].text
    assert "USB-C dock · Unit price: 89.90" in t and "USB-C dock · Amount: 179.80" in t
    assert "Monitor arm · Unit price: 1,049.00" in t and "Monitor arm · Amount: 1,049.00" in t
    assert "Subtotal · Amount: 1,228.80" in t and "VAT 19% · Amount: 233.47" in t
    assert "Total due · Amount: 1,462.27" in t


def test_pdf_prose_gets_no_table_lines(tmp_path):
    """Amounts inside sentences (wrapped lines above them) must not become table cells."""
    from tests.fixtures.make_fixtures import DOCS

    for name, body in DOCS.items():
        p = tmp_path / "doc.pdf"
        _pdf(p, body)
        t = "\n".join(s.text for s in extract(p, "pdf", max_pdf_pages=5, ocr=None).segments)
        assert " · " not in t, name


def test_pdf_page_limit(tmp_path):
    p = tmp_path / "a.pdf"
    _pdf(p, "\n\n".join("Absatz " * 100 for _ in range(20)))
    r = extract(p, "pdf", max_pdf_pages=1, ocr=None)
    assert len(r.segments) == 1 and r.page_count > 1


def test_encrypted_pdf_is_skipped(tmp_path):
    import pymupdf

    p = tmp_path / "secret.pdf"
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "top secret")
    doc.save(str(p), encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="pw", owner_pw="owner")
    doc.close()
    assert extract(p, "pdf", max_pdf_pages=10, ocr=None).skip_reason == "encrypted"


def test_corrupt_pdf_raises(tmp_path):
    p = tmp_path / "broken.pdf"
    p.write_bytes(b"%PDF-1.4 this is not really a pdf")
    with pytest.raises(ExtractError):
        extract(p, "pdf", max_pdf_pages=10, ocr=None)


def test_docx_paragraphs_and_table_rows(tmp_path):
    p = tmp_path / "m.docx"
    _docx(p, DOCX["Work/Meeting_Notes_Kickoff.docx"])
    text = extract(p, "docx", max_pdf_pages=10, ocr=None).segments[0].text
    assert "Kickoff Meeting Notes" in text
    assert "Implement the search API | Developer B | Week 4" in text


def test_pptx_slides_are_pages_and_notes_included(tmp_path):
    p = tmp_path / "s.pptx"
    _pptx(p, PPTX["University/Machine_Learning_Intro.pptx"])
    r = extract(p, "pptx", max_pdf_pages=10, ocr=None)
    assert r.page_count == 3 and [s.page for s in r.segments] == [1, 2, 3]
    assert "bias-variance" in r.segments[2].text  # speaker notes


def test_text_encodings(tmp_path):
    p = tmp_path / "latin1.txt"
    p.write_bytes("Größe: 58 m² – Kündigung".encode("cp1252"))
    assert "Größe" in extract(p, "txt", max_pdf_pages=1, ocr=None).segments[0].text
    e = tmp_path / "empty.md"
    e.write_bytes(b"  \n ")
    assert extract(e, "md", max_pdf_pages=1, ocr=None).skip_reason == "empty"


@pytest.fixture(scope="module")
def ocr():
    return OcrEngine()


def test_image_ocr_and_no_text(tmp_path, ocr):
    img = tmp_path / "receipt.png"
    _text_image(["COFFEE CORNER", "TOTAL 7.90 EUR"]).save(img)
    r = extract(img, "png", max_pdf_pages=1, ocr=ocr)
    assert r.segments[0].source == "ocr" and "COFFEE" in r.segments[0].text
    blank = tmp_path / "blank.png"
    _text_image([]).save(blank)
    assert extract(blank, "png", max_pdf_pages=1, ocr=ocr).skip_reason == "no_text"


def test_scanned_pdf_uses_ocr(tmp_path, ocr):
    p = tmp_path / "scan.pdf"
    _scanned_pdf(p, ["Haftpflichtversicherung", "Versicherungsnummer 4711-2024"])
    r = extract(p, "pdf", max_pdf_pages=5, ocr=ocr)
    assert r.segments[0].source == "ocr" and "4711-2024" in r.segments[0].text
