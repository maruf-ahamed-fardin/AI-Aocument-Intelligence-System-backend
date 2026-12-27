"""Vector A4 PDF invoice generator using PyMuPDF with exact Decimal totals,
sanitized custom HTML-to-PDF rendering, and optional vector watermarks."""
import io
import re
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

import pymupdf

from app.schemas import CreateInvoiceIn

PAGE_W = 595.0  # A4 width in pt
PAGE_H = 842.0  # A4 height in pt
MARGIN = 48.0
CONTENT_W = PAGE_W - 2 * MARGIN

INK = (0.11, 0.11, 0.11)
MUTED = (0.38, 0.38, 0.42)
LIGHT_LINE = (0.86, 0.86, 0.89)
ROW_ALT = (0.97, 0.97, 0.98)
ACCENT = (0.29, 0.22, 0.96)  # #4a38f5
HEADER_BG = (0.95, 0.95, 0.97)

TWO_DP = Decimal("0.01")
MAX_HTML_PDF_PAGES = 10

_DROP_BLOCK_RE = re.compile(
    r"<\s*(script|iframe|object|embed|applet|form)\b[^>]*>.*?<\s*/\s*\1\s*>",
    flags=re.IGNORECASE | re.DOTALL,
)
_DROP_SINGLE_RE = re.compile(
    r"<\s*/?\s*(script|iframe|object|embed|applet|link|meta|base|form)\b[^>]*>",
    flags=re.IGNORECASE,
)
_WM_BLOCK_RE = re.compile(
    r"<!--\s*WM_START\s*-->.*?<!--\s*WM_END\s*-->",
    flags=re.IGNORECASE | re.DOTALL,
)
_EVENT_ATTR_RE = re.compile(
    r"""\s+on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""",
    flags=re.IGNORECASE,
)
_BAD_ATTR_URL_RE = re.compile(
    r"""(\s+(?:src|href|action|xlink:href)\s*=\s*)(["'])\s*(?:javascript:|vbscript:|file:|https?:|data:(?!image/(?:png|jpeg|jpg|webp|gif);base64,))[^"']*\2""",
    flags=re.IGNORECASE,
)
_BAD_CSS_URL_RE = re.compile(
    r"""url\(\s*["']?\s*(?:javascript:|vbscript:|file:|https?:|data:(?!image/(?:png|jpeg|jpg|webp|gif);base64,))[^)]*\)""",
    flags=re.IGNORECASE,
)


def sanitize_invoice_html(raw_html: str) -> str:
    """Strip executable tags, event handlers, external URLs, and preview watermark markers."""
    cleaned = _WM_BLOCK_RE.sub("", raw_html)
    cleaned = _DROP_BLOCK_RE.sub("", cleaned)
    cleaned = _DROP_SINGLE_RE.sub("", cleaned)
    cleaned = _EVENT_ATTR_RE.sub("", cleaned)
    cleaned = _BAD_ATTR_URL_RE.sub(r'\1""', cleaned)
    cleaned = _BAD_CSS_URL_RE.sub("none", cleaned)
    return cleaned


def _apply_pdf_watermark(pdf_bytes: bytes, text: str, opacity: float, style: str = "diagonal") -> bytes:
    """Stamp a crisp vector company watermark behind the content of every PDF page."""
    wm = _safe_text(text.strip()).upper()
    if not wm:
        return pdf_bytes
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    shade = max(0.70, min(0.95, 1.0 - float(opacity) * 1.55))
    color = (shade, shade, shade)
    for page in doc:
        rect = page.rect
        if style == "stamp":
            fontsize = max(14.0, min(26.0, 260.0 / max(len(wm), 4)))
            tw = pymupdf.get_text_length(wm, fontname="hebo", fontsize=fontsize)
            box_w = tw + 36.0
            box_h = fontsize + 22.0
            cx = rect.width * 0.5
            cy = rect.height * 0.5
            box = pymupdf.Rect(cx - box_w / 2, cy - box_h / 2, cx + box_w / 2, cy + box_h / 2)
            mat = pymupdf.Matrix(-12)
            pivot = pymupdf.Point(cx, cy)
            shape = page.new_shape()
            shape.draw_rect(box)
            shape.finish(color=color, width=2.4, morph=(pivot, mat))
            shape.insert_text(
                pymupdf.Point(cx - tw / 2, cy + fontsize * 0.34),
                wm,
                fontname="hebo",
                fontsize=fontsize,
                color=color,
                morph=(pivot, mat),
            )
            shape.commit(overlay=False)
        else:
            fontsize = max(24.0, min(58.0, 560.0 / max(len(wm), 6)))
            tw = pymupdf.get_text_length(wm, fontname="hebo", fontsize=fontsize)
            pivot = pymupdf.Point(rect.width * 0.5, rect.height * 0.5)
            mat = pymupdf.Matrix(-34)
            shape = page.new_shape()
            shape.insert_text(
                pymupdf.Point(pivot.x - tw / 2, pivot.y + fontsize * 0.32),
                wm,
                fontname="hebo",
                fontsize=fontsize,
                color=color,
                morph=(pivot, mat),
            )
            if len(wm) <= 18:
                sub_size = fontsize * 0.52
                stw = pymupdf.get_text_length(wm, fontname="hebo", fontsize=sub_size)
                sub_color = (min(0.97, shade + 0.04), min(0.97, shade + 0.04), min(0.97, shade + 0.04))
                for dy in (-230.0, 230.0):
                    p2 = pymupdf.Point(pivot.x, pivot.y + dy)
                    shape.insert_text(
                        pymupdf.Point(p2.x - stw / 2, p2.y + sub_size * 0.32),
                        wm,
                        fontname="hebo",
                        fontsize=sub_size,
                        color=sub_color,
                        morph=(p2, mat),
                    )
            shape.commit(overlay=False)
    out = doc.tobytes(garbage=3, deflate=True)
    doc.close()
    return out


def render_html_to_pdf(raw_html: str) -> bytes:
    """Render sanitized HTML/CSS into a vector A4 PDF via pymupdf.Story."""
    sanitized = sanitize_invoice_html(raw_html)
    buf = io.BytesIO()
    story = pymupdf.Story(html=sanitized)
    writer = pymupdf.DocumentWriter(buf)
    mediabox = pymupdf.paper_rect("a4")
    where = mediabox + (28, 28, -28, -28)
    more = 1
    pages = 0
    while more and pages < MAX_HTML_PDF_PAGES:
        dev = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(dev)
        writer.end_page()
        pages += 1
    writer.close()
    return buf.getvalue()


@dataclass(frozen=True)
class ComputedLine:
    description: str
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal


@dataclass(frozen=True)
class ComputedTotals:
    lines: list[ComputedLine]
    subtotal: Decimal
    tax_rate: Decimal
    tax: Decimal
    total: Decimal


def _money_str(value: Decimal) -> str:
    return f"{value.quantize(TWO_DP, rounding=ROUND_HALF_UP):,.2f}"


def _qty_str(value: Decimal) -> str:
    norm = value.normalize()
    return format(norm, "f")


def _safe_text(text: str | None) -> str:
    if not text:
        return ""
    return text.encode("latin-1", errors="replace").decode("latin-1")


def compute_invoice_totals(payload: CreateInvoiceIn) -> ComputedTotals:
    lines: list[ComputedLine] = []
    subtotal = Decimal("0.00")
    for item in payload.line_items:
        amount = (item.quantity * item.unit_price).quantize(TWO_DP, rounding=ROUND_HALF_UP)
        lines.append(
            ComputedLine(
                description=item.description.strip(),
                quantity=item.quantity,
                unit_price=item.unit_price.quantize(TWO_DP, rounding=ROUND_HALF_UP),
                amount=amount,
            )
        )
        subtotal += amount
    subtotal = subtotal.quantize(TWO_DP, rounding=ROUND_HALF_UP)
    tax_rate = payload.tax_rate.quantize(TWO_DP, rounding=ROUND_HALF_UP)
    tax = (subtotal * payload.tax_rate / Decimal("100")).quantize(TWO_DP, rounding=ROUND_HALF_UP)
    total = (subtotal + tax).quantize(TWO_DP, rounding=ROUND_HALF_UP)
    return ComputedTotals(lines=lines, subtotal=subtotal, tax_rate=tax_rate, tax=tax, total=total)


def _draw_text_right(page: pymupdf.Page, x_right: float, y: float, text: str, fontsize: float,
                     fontname: str = "helv", color=INK) -> None:
    width = pymupdf.get_text_length(text, fontname=fontname, fontsize=fontsize)
    page.insert_text((x_right - width, y), text, fontname=fontname, fontsize=fontsize, color=color)


def _draw_table_header(page: pymupdf.Page, y: float) -> float:
    h = 26.0
    page.draw_rect(pymupdf.Rect(MARGIN, y, PAGE_W - MARGIN, y + h), color=None, fill=HEADER_BG)
    page.draw_line((MARGIN, y + h), (PAGE_W - MARGIN, y + h), color=LIGHT_LINE, width=0.8)
    ty = y + 17.0
    page.insert_text((MARGIN + 10, ty), "DESCRIPTION", fontname="hebo", fontsize=8.5, color=MUTED)
    _draw_text_right(page, MARGIN + CONTENT_W - 185, ty, "QTY", 8.5, "hebo", MUTED)
    _draw_text_right(page, MARGIN + CONTENT_W - 95, ty, "UNIT PRICE", 8.5, "hebo", MUTED)
    _draw_text_right(page, PAGE_W - MARGIN - 10, ty, "AMOUNT", 8.5, "hebo", MUTED)
    return y + h


def _wrap_text(text: str, max_width: float, fontsize: float, fontname: str = "helv") -> list[str]:
    words = _safe_text(text).split()
    if not words:
        return [""]
    lines: list[str] = []
    current = words[0]
    for w in words[1:]:
        candidate = f"{current} {w}"
        if pymupdf.get_text_length(candidate, fontname=fontname, fontsize=fontsize) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = w
    lines.append(current)
    return lines


def _render_structured_pdf(payload: CreateInvoiceIn) -> bytes:
    totals = compute_invoice_totals(payload)
    currency = payload.currency.upper()
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)

    page.draw_rect(pymupdf.Rect(0, 0, PAGE_W, 5), color=None, fill=ACCENT)

    y = MARGIN + 16
    page.insert_text((MARGIN, y), _safe_text(payload.supplier_name), fontname="hebo", fontsize=17, color=INK)
    sy = y + 18
    for line in (payload.supplier_details or "").splitlines():
        clean = line.strip()
        if clean:
            page.insert_text((MARGIN, sy), _safe_text(clean), fontname="helv", fontsize=9.5, color=MUTED)
            sy += 13

    _draw_text_right(page, PAGE_W - MARGIN, y, "INVOICE", 22, "hebo", ACCENT)
    my = y + 20
    meta_rows = [
        ("Invoice Number:", _safe_text(payload.invoice_number)),
        ("Invoice Date:", payload.invoice_date),
    ]
    if payload.due_date:
        meta_rows.append(("Due Date:", payload.due_date))
    meta_rows.append(("Currency:", currency))
    for label, value in meta_rows:
        _draw_text_right(page, PAGE_W - MARGIN - 115, my, label, 9.0, "helv", MUTED)
        _draw_text_right(page, PAGE_W - MARGIN, my, value, 9.5, "hebo", INK)
        my += 14

    y = max(sy, my) + 18
    page.draw_line((MARGIN, y), (PAGE_W - MARGIN, y), color=LIGHT_LINE, width=1.0)
    y += 22

    page.insert_text((MARGIN, y), "BILL TO", fontname="hebo", fontsize=8.5, color=MUTED)
    y += 16
    page.insert_text((MARGIN, y), _safe_text(payload.customer_name), fontname="hebo", fontsize=12.5, color=INK)
    y += 15
    for line in (payload.customer_details or "").splitlines():
        clean = line.strip()
        if clean:
            page.insert_text((MARGIN, y), _safe_text(clean), fontname="helv", fontsize=9.5, color=MUTED)
            y += 13

    y += 22
    y = _draw_table_header(page, y)

    desc_max_w = CONTENT_W - 235
    for idx, line in enumerate(totals.lines):
        desc_lines = _wrap_text(line.description, desc_max_w, 9.5, "helv")
        row_h = max(26.0, 12.0 + len(desc_lines) * 13.0)
        if y + row_h > PAGE_H - 150:
            page = doc.new_page(width=PAGE_W, height=PAGE_H)
            page.draw_rect(pymupdf.Rect(0, 0, PAGE_W, 5), color=None, fill=ACCENT)
            y = MARGIN + 10
            y = _draw_table_header(page, y)

        if idx % 2 == 1:
            page.draw_rect(pymupdf.Rect(MARGIN, y, PAGE_W - MARGIN, y + row_h), color=None, fill=ROW_ALT)
        page.draw_line((MARGIN, y + row_h), (PAGE_W - MARGIN, y + row_h), color=LIGHT_LINE, width=0.5)

        ly = y + 16.5
        for dl in desc_lines:
            page.insert_text((MARGIN + 10, ly), dl, fontname="helv", fontsize=9.5, color=INK)
            ly += 13.0
        _draw_text_right(page, MARGIN + CONTENT_W - 185, y + 16.5, _qty_str(line.quantity), 9.5, "helv", INK)
        _draw_text_right(page, MARGIN + CONTENT_W - 95, y + 16.5, _money_str(line.unit_price), 9.5, "helv", INK)
        _draw_text_right(page, PAGE_W - MARGIN - 10, y + 16.5, _money_str(line.amount), 9.5, "hebo", INK)
        y += row_h

    y += 22
    if y > PAGE_H - 140:
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        y = MARGIN + 20

    label_x = PAGE_W - MARGIN - 115
    val_x = PAGE_W - MARGIN - 10
    _draw_text_right(page, label_x, y, "Subtotal:", 10.0, "helv", MUTED)
    _draw_text_right(page, val_x, y, f"{currency} {_money_str(totals.subtotal)}", 10.0, "helv", INK)
    y += 18

    if totals.tax_rate > 0:
        _draw_text_right(page, label_x, y, f"Tax ({_qty_str(totals.tax_rate)}%):", 10.0, "helv", MUTED)
        _draw_text_right(page, val_x, y, f"{currency} {_money_str(totals.tax)}", 10.0, "helv", INK)
        y += 18
    else:
        _draw_text_right(page, label_x, y, "Tax:", 10.0, "helv", MUTED)
        _draw_text_right(page, val_x, y, f"{currency} 0.00", 10.0, "helv", INK)
        y += 18

    page.draw_line((PAGE_W - MARGIN - 220, y - 6), (PAGE_W - MARGIN, y - 6), color=INK, width=1.0)
    y += 12
    page.draw_rect(
        pymupdf.Rect(PAGE_W - MARGIN - 220, y - 16, PAGE_W - MARGIN, y + 10),
        color=None,
        fill=HEADER_BG,
    )
    _draw_text_right(page, label_x, y, "TOTAL:", 12.0, "hebo", INK)
    _draw_text_right(page, val_x, y, f"{currency} {_money_str(totals.total)}", 12.0, "hebo", ACCENT)

    if payload.notes and payload.notes.strip():
        ny = max(y + 42, PAGE_H - 120)
        if ny > PAGE_H - 60:
            page = doc.new_page(width=PAGE_W, height=PAGE_H)
            ny = MARGIN + 20
        page.draw_line((MARGIN, ny - 14), (PAGE_W - MARGIN, ny - 14), color=LIGHT_LINE, width=0.6)
        page.insert_text((MARGIN, ny), "NOTES & PAYMENT TERMS", fontname="hebo", fontsize=8.5, color=MUTED)
        ny += 14
        for raw_line in payload.notes.strip().splitlines():
            for wl in _wrap_text(raw_line, CONTENT_W, 9.0, "helv"):
                page.insert_text((MARGIN, ny), wl, fontname="helv", fontsize=9.0, color=MUTED)
                ny += 12.5

    pdf_bytes = doc.tobytes(garbage=3, deflate=True)
    doc.close()
    return pdf_bytes


def render_invoice_pdf(payload: CreateInvoiceIn) -> bytes:
    """Render an invoice payload to A4 PDF (custom sanitized HTML when provided, else default)."""
    if payload.rendered_html and payload.rendered_html.strip():
        pdf_bytes = render_html_to_pdf(payload.rendered_html)
    else:
        pdf_bytes = _render_structured_pdf(payload)
    if payload.watermark_enabled:
        wm_text = (payload.watermark_text or payload.supplier_name or "").strip()
        if wm_text:
            pdf_bytes = _apply_pdf_watermark(
                pdf_bytes,
                wm_text,
                payload.watermark_opacity,
                payload.watermark_style,
            )
    return pdf_bytes
