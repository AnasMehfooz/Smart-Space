"""PDF: PyMuPDF text per page, plus "row · column: value" lines for tables; pages with < 20 chars are rasterized
at 200 DPI and OCR'd."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.services.extractors import ExtractError, ExtractResult, Segment

if TYPE_CHECKING:
    from app.services.extractors.image_ocr import OcrEngine

MIN_PAGE_CHARS = 20
OCR_DPI = 200

# Some payroll software (seen: German "Abrechnung der Brutto/Netto-Bezüge") prints amounts in a monospace font and
# draws the decimal comma as a tiny line between two digits, so the text layer reads "11.95814" for 11.958,14 and
# the chat repeated the wrong amount. A mark is put back as a comma when it is the only one inside a number, sits on
# the baseline and has exactly two digits (the cents) after it. Date boxes with a tick between every pair of
# digits ("10|05|05") have more than one mark and are left alone.
MARK_MAX_WIDTH = 1.2
MARK_HEIGHT = (1.0, 4.0)
_HAS_NUMBER = re.compile(r"\d{3,}")


def _mark_after(marks: list[Any], ch: dict[str, Any]) -> bool:
    edge, base = ch["bbox"][2], ch["origin"][1]
    return any(abs(m.x0 - edge) <= 1.5 and base - 3 <= m.y0 <= base + 0.5 and m.y1 >= base + 0.8 for m in marks)


def drawn_comma_fixes(page: Any) -> dict[str, str]:
    """{"11.95814": "11.958,14", ...} for numbers on this page whose decimal comma is drawn, not written."""
    try:
        marks = [d["rect"] for d in page.get_drawings()
                 if d["rect"].width <= MARK_MAX_WIDTH and MARK_HEIGHT[0] <= d["rect"].height <= MARK_HEIGHT[1]]
    except Exception:  # pragma: no cover - a damaged drawing list must not stop the text
        return {}
    if not marks:
        return {}
    fixes: dict[str, str] = {}
    for block in page.get_text("rawdict")["blocks"]:
        for line in block.get("lines", []):
            for span in line["spans"]:
                chars = span["chars"]
                i = 0
                while i < len(chars):
                    if not chars[i]["c"].isdigit():
                        i += 1
                        continue
                    j = i
                    while j < len(chars) and (chars[j]["c"].isdigit() or chars[j]["c"] in ".,"):
                        j += 1
                    token = chars[i:j]
                    word = "".join(c["c"] for c in token)
                    i = j
                    if "," in word:
                        continue
                    cuts = [k for k in range(len(token) - 1)
                            if token[k]["c"].isdigit() and token[k + 1]["c"].isdigit() and _mark_after(marks, token[k])]
                    if len(cuts) == 1 and len(word) - cuts[0] - 1 == 2:
                        k = cuts[0]
                        fixes[word] = f"{word[:k + 1]},{word[k + 1:]}"
    return fixes


def restore_drawn_commas(page: Any, text: str, fixes: dict[str, str] | None = None) -> str:
    if not _HAS_NUMBER.search(text):
        return text
    for bad, good in (drawn_comma_fixes(page) if fixes is None else fixes).items():
        text = re.sub(rf"(?<![\d.,]){re.escape(bad)}(?![\d.,])", good, text)
    return text


# Forms such as payslips and invoices print a row of column labels and the amounts in rows below them, so the plain
# text has "... Gesamtkosten Auszahlungsbetrag" on one line and "... 104,12 982,90" on the next: a small model then
# cannot tell which amount is the payout (seen: it answered the net pay). Each amount without a label on its own
# line gets the nearest label above it in the same column, written right before it: "Auszahlungsbetrag 982,90".
# (Not as a list after the page: that became a passage of its own without the month, and the chat took another
# month's amounts.)
_AMOUNT = re.compile(r"^-?(?:\d{1,3}(?:[.,]\d{3})+|\d+)[.,]\d{2}-?$")  # 1.234,56 / 1234,56 / 12,34-
_HAS_AMOUNT = re.compile(r"\d[.,]\d{2}\b")
_LABEL = re.compile(r"[A-Za-zÄÖÜäöüß]{3,}")
LABEL_REACH = 60  # points: how far above an amount its column label may be, and how far left an inline label


Word = tuple[float, float, float, float, str]


def _word_rows(page: Any, fixes: dict[str, str]) -> list[tuple[float, list[Word]]]:
    """The page's words (drawn commas restored) in rows by their vertical centre, top to bottom."""
    words = [(w[0], w[1], w[2], w[3], fixes.get(w[4], w[4])) for w in page.get_text("words")]
    rows: list[tuple[float, list[Word]]] = []
    for w in sorted(words, key=lambda w: (w[1] + w[3]) / 2):
        centre = (w[1] + w[3]) / 2
        if rows and abs(rows[-1][0] - centre) <= 3:
            rows[-1][1].append(w)
        else:
            rows.append((centre, [w]))
    return rows


def column_labels(page: Any, fixes: dict[str, str] | None = None) -> list[tuple[str | None, str]]:
    """(label, amount) for every amount in reading order; label None when it is labelled on its own line or no
    column label is found (those only keep label_amounts in step with the text)."""
    fixes = fixes or {}
    rows = _word_rows(page, fixes)
    pairs: list[tuple[str | None, str]] = []  # reading order: top to bottom, left to right
    for i, (centre, row) in enumerate(rows):
        for v in sorted(row, key=lambda w: w[0]):
            if not _AMOUNT.match(v[4]):
                continue
            label = None
            if not any(_LABEL.search(w[4]) and w[2] <= v[0] and v[0] - w[2] < LABEL_REACH for w in row):
                for above_centre, above in reversed(rows[:i]):
                    if centre - above_centre > LABEL_REACH:
                        break
                    hit = sorted((w for w in above
                                  if _LABEL.search(w[4]) and min(v[2], w[2]) - max(v[0], w[0]) > 0), key=lambda w: w[0])
                    if hit:
                        label = " ".join(w[4] for w in hit).rstrip(";:,.")
                        break
            pairs.append((label, v[4]))
    return pairs


def label_amounts(text: str, pairs: list[tuple[str | None, str]]) -> str:
    """Write each column label right before its amount ("Auszahlungsbetrag 982,90", like the labelled amounts on
    the rest of such a page), walking the text in reading order."""
    pos = 0
    for label, value in pairs:
        pattern = re.compile(rf"(?<![\d.,]){re.escape(value)}(?![\d.,])")
        m = pattern.search(text, pos) or (pattern.search(text) if label else None)
        if not m:
            continue
        if label is None:  # labelled on its own line: only move past it
            pos = m.end()
            continue
        note = f"{label} "
        text = text[: m.start()] + note + text[m.start():]
        pos = m.end() + len(note)
    return text


# Tables (SS-2). A payslip prints "Gesamtbrutto 3.200,00 38.400,00" under a header row "Monat Jahr" far above, and
# the plain text loses which amount is this month and which is the year so far. Each amount under a column header
# is written once more as "row label · column label: value" ("Gesamtbrutto · Monat: 3.200,00"), in a block right
# after the table's last row and in the same paragraph, so the chunker keeps it with the table and the page's month.
# The plain text stays as it is, so search does not change for it. Only PyMuPDF word positions are used: no ruling
# lines are needed (most payslips have none) and no new dependency.
CELL_GAP_CHARS = 1.5  # a gap wider than 1.5 average characters starts a new cell; one space does not
COLUMN_GAP = 30  # points: the largest vertical step between an amount and the next cell up in its column
MAX_LABEL_WORDS = 6
MAX_LABEL_CHARS = 48
_CURRENCY = {"€", "EUR", "Euro", "USD", "$", "£", "CHF"}


class _Cell:
    __slots__ = ("amount", "text", "tight", "x0", "x1")

    def __init__(self, words: list[Word]):
        self.x0, self.x1 = words[0][0], words[-1][2]
        self.text = " ".join(w[4] for w in words)
        self.amount = _AMOUNT.match(words[0][4]) is not None
        self.tight = False  # only one space from a neighbour: part of a sentence ("... beträgt 950,00 Euro ...")

    @property
    def is_label(self) -> bool:
        return (not self.amount and _LABEL.search(self.text) is not None
                and len(self.text.split()) <= MAX_LABEL_WORDS and len(self.text) <= MAX_LABEL_CHARS)


def _cells(row: list[Word]) -> list[_Cell]:
    """Split a row into cells at wide gaps; an amount is always a cell of its own (with a currency right after it)."""
    cells: list[list[Word]] = []
    tight: list[bool] = []  # tight[k]: cells k and k+1 are only one space apart
    for w in sorted(row, key=lambda w: w[0]):
        if cells:
            prev = cells[-1][-1]
            char_w = max((prev[2] - prev[0]) / max(len(prev[4]), 1), (w[2] - w[0]) / max(len(w[4]), 1))
            close = w[0] - prev[2] <= CELL_GAP_CHARS * char_w
            joined = close
            if _AMOUNT.match(prev[4]):
                joined = close and w[4] in _CURRENCY
            elif _AMOUNT.match(w[4]):
                joined = False
            if joined:
                cells[-1].append(w)
                continue
            tight.append(close)
        cells.append([w])
    out = [_Cell(c) for c in cells]
    for k, close in enumerate(tight):
        if close:
            out[k].tight = out[k + 1].tight = True
    return out


def _overlap(cell: _Cell, x0: float, x1: float) -> float:
    return min(cell.x1, x1) - max(cell.x0, x0)


def _clean_label(text: str) -> str:
    return text.strip().rstrip(";:,.").strip()


def table_values(page: Any, fixes: dict[str, str] | None = None) -> list[tuple[str, str | None, int]]:
    """(amount, "row · column: amount" or None, table number) for every amount in reading order. Only amounts with
    a column header above them get a line; amounts that follow each other within COLUMN_GAP share a table number."""
    rows = [(centre, _cells(row)) for centre, row in _word_rows(page, fixes or {})]
    out: list[tuple[str, str | None, int]] = []
    table, last_y = -1, None
    for i, (centre, cells) in enumerate(rows):
        for k, cell in enumerate(cells):
            if not cell.amount:
                continue
            value = cell.text.split()[0]
            row_label = next((c for c in reversed(cells[:k]) if not c.amount and _LABEL.search(c.text)), None)
            # The column header: walk up the amount's column past other amounts until the first label cell.
            # Numbers are right-aligned, so the column reaches half an amount's width further left.
            x0, x1 = cell.x0 - (cell.x1 - cell.x0) / 2, cell.x1 + 2
            header, y = None, centre
            for j in range(i - 1, -1, -1):
                above_y, above = rows[j]
                if y - above_y > COLUMN_GAP:
                    break
                hit = max((c for c in above if _overlap(c, x0, x1) > 0), key=lambda c: _overlap(c, x0, x1), default=None)
                if hit is None:
                    # A row with amounts only in other columns ("Overtime" has no year-to-date value) is still
                    # part of the table: the header is measured from it, not from the last amount in this column.
                    if any(c.amount for c in above):
                        y = above_y
                    continue
                if hit.amount:
                    y = above_y
                    continue
                if hit.is_label and not hit.tight and (row_label is None or hit.x0 >= row_label.x1):
                    header = [hit.text]
                    if j > 0 and above_y - rows[j - 1][0] <= 14:  # a header on two lines ("lfd." over "Monat")
                        top = next((c for c in rows[j - 1][1] if c.is_label and _overlap(c, hit.x0, hit.x1) > 0), None)
                        if top is not None:
                            header.insert(0, top.text)
                break
            line = None
            if header:
                col = _clean_label(" ".join(header))
                rl = _clean_label(" ".join(row_label.text.split()[-MAX_LABEL_WORDS:])) if row_label else ""
                line = f"{rl} · {col}: {value}" if rl and rl != col else f"{col}: {value}"
                if last_y is None or centre - last_y > COLUMN_GAP:
                    table += 1
                last_y = centre
            out.append((value, line, table))
    return out


def add_table_lines(text: str, values: list[tuple[str, str | None, int]]) -> str:
    """Put each table's labelled lines on new lines right after the line that holds the table's last amount."""
    tables: dict[int, list[tuple[str, str]]] = {}
    for value, line, t in values:
        if line is not None:
            tables.setdefault(t, []).append((value, line))
    cursor = 0
    inserts: list[tuple[int, str]] = []
    for t in sorted(tables):
        ends = []
        for value, _ in tables[t]:
            pattern = re.compile(rf"(?<![\d.,]){re.escape(value)}(?![\d.,])")
            m = pattern.search(text, cursor) or pattern.search(text)
            if m:
                ends.append(m.end())
        at = len(text)
        if ends:
            nl = text.find("\n", max(ends))
            at = len(text) if nl == -1 else nl
        block = "\n".join(dict.fromkeys(line for _, line in tables[t]))  # same line twice (a repeated table): once
        inserts.append((at, block))
        cursor = at
    for at, block in sorted(inserts, key=lambda x: x[0], reverse=True):
        text = f"{text[:at].rstrip()}\n{block}{text[at:]}"
    return text


def extract_pdf(path: Path, max_pages: int, ocr: "OcrEngine | None") -> ExtractResult:
    import pymupdf
    from PIL import Image

    try:
        doc = pymupdf.open(str(path))
    except Exception as e:
        raise ExtractError(f"Cannot open PDF ({e.__class__.__name__})") from None
    with doc:
        if doc.needs_pass:
            return ExtractResult(skip_reason="encrypted")
        page_count = doc.page_count
        segments: list[Segment] = []
        for i in range(min(page_count, max_pages)):
            page = doc.load_page(i)
            raw = page.get_text("text", sort=True) or ""
            fixes = drawn_comma_fixes(page) if _HAS_NUMBER.search(raw) else {}
            text = restore_drawn_commas(page, raw, fixes)
            if _HAS_AMOUNT.search(text):
                table = table_values(page, fixes)
                pairs = column_labels(page, fixes)
                if len(pairs) == len(table):  # same amounts in the same order: table lines replace inline labels
                    pairs = [(None if t[1] else label, value) for (label, value), t in zip(pairs, table)]
                text = add_table_lines(label_amounts(text, pairs), table)
            if len(text.strip()) < MIN_PAGE_CHARS and ocr is not None:
                pix = page.get_pixmap(dpi=OCR_DPI, alpha=False)
                img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                ocr_text = ocr.ocr(img)
                if len(ocr_text.strip()) > len(text.strip()):
                    segments.append(Segment(i + 1, ocr_text, "ocr"))
                    continue
            if text.strip():
                segments.append(Segment(i + 1, text, "text"))
        return ExtractResult(segments=segments, page_count=page_count)
