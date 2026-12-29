"""Monthly Tax & VAT Summary Report service with exact Decimal totals,
vector A4 PDF export (via PyMuPDF Story), and styled multi-sheet Excel export."""
import html
import io
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import select

from app.models import Document, Invoice
from app.services.invoice_pdf import render_html_to_pdf

TWO_DP = Decimal("0.01")


def _d(v) -> Decimal:
    if v is None or v == "":
        return Decimal("0")
    if isinstance(v, Decimal):
        return v
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0")


def _fmt_plain(v: Decimal) -> str:
    return str(v.quantize(TWO_DP, rounding=ROUND_HALF_UP))


def _fmt_display(v: str | Decimal) -> str:
    return f"{_d(v).quantize(TWO_DP, rounding=ROUND_HALF_UP):,.2f}"


def _eff_rate(tax: Decimal, subtotal: Decimal) -> Decimal:
    if subtotal <= 0:
        return Decimal("0.00")
    return (tax / subtotal * Decimal("100")).quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _norm_currency(c: str | None) -> str:
    raw = (c or "").strip().upper()
    return raw if raw else "UNSPECIFIED"


def _row_amounts(inv: Invoice) -> tuple[Decimal, Decimal, Decimal]:
    """Derive exact (subtotal, tax, total) without double-counting."""
    tax = _d(inv.tax)
    total = _d(inv.total)
    if inv.subtotal is not None:
        subtotal = _d(inv.subtotal)
    elif total > 0:
        subtotal = total - tax if total >= tax else Decimal("0")
    else:
        subtotal = Decimal("0")
    if inv.total is None and (subtotal > 0 or tax > 0):
        total = subtotal + tax
    return subtotal, tax, total


def compute_tax_summary(
    db,
    date_from: str | None = None,
    date_to: str | None = None,
    currency: str | None = None,
) -> dict:
    """Compute exact currency-isolated Tax & VAT totals grouped by supplier and month."""
    stmt = select(Invoice, Document).join(Document, Document.id == Invoice.document_id)
    if date_from:
        stmt = stmt.where(Invoice.invoice_date >= date_from)
    if date_to:
        stmt = stmt.where(Invoice.invoice_date <= date_to)
    rows = db.execute(stmt).all()

    cur_counts: Counter[str] = Counter()
    cur_buckets: dict[str, dict] = defaultdict(
        lambda: {"count": 0, "taxed": 0, "subtotal": Decimal("0"), "tax": Decimal("0"), "total": Decimal("0")}
    )

    for inv, _ in rows:
        cur = _norm_currency(inv.currency)
        cur_counts[cur] += 1
        sub, tax, tot = _row_amounts(inv)
        b = cur_buckets[cur]
        b["count"] += 1
        if tax > 0:
            b["taxed"] += 1
        b["subtotal"] += sub
        b["tax"] += tax
        b["total"] += tot

    available_currencies = [c for c, _ in cur_counts.most_common()]
    by_currency = [
        {
            "currency": cur,
            "invoice_count": int(b["count"]),
            "taxed_invoice_count": int(b["taxed"]),
            "subtotal": _fmt_plain(b["subtotal"]),
            "tax": _fmt_plain(b["tax"]),
            "total": _fmt_plain(b["total"]),
            "effective_tax_rate_pct": _fmt_plain(_eff_rate(b["tax"], b["subtotal"])),
        }
        for cur, b in sorted(cur_buckets.items(), key=lambda kv: (-int(kv[1]["count"]), kv[0]))
    ]

    if currency and currency.strip():
        active_currency = currency.strip().upper()
    elif available_currencies:
        active_currency = available_currencies[0]
    else:
        active_currency = "USD"

    scoped_rows = [(inv, doc) for inv, doc in rows if _norm_currency(inv.currency) == active_currency]

    tot_sub = Decimal("0")
    tot_tax = Decimal("0")
    tot_gross = Decimal("0")
    taxed_count = 0

    sup_map: dict[str, dict] = defaultdict(
        lambda: {"count": 0, "subtotal": Decimal("0"), "tax": Decimal("0"), "total": Decimal("0")}
    )
    month_map: dict[str, dict] = defaultdict(
        lambda: {"count": 0, "subtotal": Decimal("0"), "tax": Decimal("0"), "total": Decimal("0")}
    )
    invoices_out: list[dict] = []

    for inv, doc in scoped_rows:
        sub, tax, tot = _row_amounts(inv)
        tot_sub += sub
        tot_tax += tax
        tot_gross += tot
        if tax > 0:
            taxed_count += 1

        sup = (inv.supplier_name or "Unknown supplier").strip() or "Unknown supplier"
        sb = sup_map[sup]
        sb["count"] += 1
        sb["subtotal"] += sub
        sb["tax"] += tax
        sb["total"] += tot

        month_key = inv.invoice_date[:7] if inv.invoice_date and len(inv.invoice_date) >= 7 else "Undated"
        mb = month_map[month_key]
        mb["count"] += 1
        mb["subtotal"] += sub
        mb["tax"] += tax
        mb["total"] += tot

        invoices_out.append({
            "id": inv.id,
            "document_id": doc.id,
            "filename": doc.filename,
            "invoice_number": inv.invoice_number,
            "invoice_date": inv.invoice_date,
            "supplier_name": sup,
            "currency": active_currency,
            "subtotal": _fmt_plain(sub),
            "tax": _fmt_plain(tax),
            "total": _fmt_plain(tot),
            "effective_tax_rate_pct": _fmt_plain(_eff_rate(tax, sub)),
            "status": inv.status,
            "payment_status": inv.payment_status or "unpaid",
        })

    invoices_out.sort(key=lambda r: (r["invoice_date"] or "", r["invoice_number"] or "", r["id"]), reverse=True)

    by_supplier = [
        {
            "supplier_name": sup,
            "invoice_count": int(v["count"]),
            "subtotal": _fmt_plain(v["subtotal"]),
            "tax": _fmt_plain(v["tax"]),
            "total": _fmt_plain(v["total"]),
            "effective_tax_rate_pct": _fmt_plain(_eff_rate(v["tax"], v["subtotal"])),
        }
        for sup, v in sorted(
            sup_map.items(),
            key=lambda kv: (-kv[1]["tax"], -kv[1]["total"], kv[0].lower()),
        )
    ]

    by_month = [
        {
            "month": mk,
            "invoice_count": int(v["count"]),
            "subtotal": _fmt_plain(v["subtotal"]),
            "tax": _fmt_plain(v["tax"]),
            "total": _fmt_plain(v["total"]),
            "effective_tax_rate_pct": _fmt_plain(_eff_rate(v["tax"], v["subtotal"])),
        }
        for mk, v in sorted(month_map.items(), key=lambda kv: (kv[0] == "Undated", kv[0]))
    ]

    return {
        "date_from": date_from,
        "date_to": date_to,
        "available_currencies": available_currencies,
        "active_currency": active_currency,
        "invoice_count": len(scoped_rows),
        "taxed_invoice_count": taxed_count,
        "subtotal": _fmt_plain(tot_sub),
        "tax": _fmt_plain(tot_tax),
        "total": _fmt_plain(tot_gross),
        "effective_tax_rate_pct": _fmt_plain(_eff_rate(tot_tax, tot_sub)),
        "by_currency": by_currency,
        "by_supplier": by_supplier,
        "by_month": by_month,
        "invoices": invoices_out,
    }


def export_tax_summary_pdf(summary: dict) -> bytes:
    """Render a crisp vector A4 Tax & VAT Summary Report PDF via pymupdf.Story."""
    e = html.escape
    cur = e(summary["active_currency"])
    period = (
        f"{summary['date_from']} to {summary['date_to']}"
        if summary.get("date_from") and summary.get("date_to")
        else (f"From {summary['date_from']}" if summary.get("date_from")
              else (f"Up to {summary['date_to']}" if summary.get("date_to") else "All recorded dates"))
    )
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    month_rows = "".join(
        f"""<tr>
            <td style="padding:7px 8px;border-bottom:1px solid #e5e7eb;font-weight:bold;">{e(r['month'])}</td>
            <td style="padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;">{r['invoice_count']}</td>
            <td style="padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;">{_fmt_display(r['subtotal'])}</td>
            <td style="padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:#4a38f5;font-weight:bold;">{_fmt_display(r['tax'])}</td>
            <td style="padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:bold;">{_fmt_display(r['total'])}</td>
            <td style="padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;">{e(r['effective_tax_rate_pct'])}%</td>
        </tr>"""
        for r in summary["by_month"]
    ) or '<tr><td colspan="6" style="padding:10px;color:#6b7280;text-align:center;">No monthly records in this period.</td></tr>'

    sup_rows = "".join(
        f"""<tr>
            <td style="padding:7px 8px;border-bottom:1px solid #e5e7eb;">{e(r['supplier_name'])}</td>
            <td style="padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;">{r['invoice_count']}</td>
            <td style="padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;">{_fmt_display(r['subtotal'])}</td>
            <td style="padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;color:#4a38f5;font-weight:bold;">{_fmt_display(r['tax'])}</td>
            <td style="padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:bold;">{_fmt_display(r['total'])}</td>
            <td style="padding:7px 8px;border-bottom:1px solid #e5e7eb;text-align:right;">{e(r['effective_tax_rate_pct'])}%</td>
        </tr>"""
        for r in summary["by_supplier"]
    ) or '<tr><td colspan="6" style="padding:10px;color:#6b7280;text-align:center;">No supplier records in this period.</td></tr>'

    extra_cur_html = ""
    if len(summary.get("by_currency", [])) > 1:
        crows = "".join(
            f"""<tr>
                <td style="padding:6px 8px;border-bottom:1px solid #e5e7eb;font-weight:bold;">{e(c['currency'])}</td>
                <td style="padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;">{c['invoice_count']}</td>
                <td style="padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;">{_fmt_display(c['subtotal'])}</td>
                <td style="padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;">{_fmt_display(c['tax'])}</td>
                <td style="padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;">{_fmt_display(c['total'])}</td>
                <td style="padding:6px 8px;border-bottom:1px solid #e5e7eb;text-align:right;">{e(c['effective_tax_rate_pct'])}%</td>
            </tr>"""
            for c in summary["by_currency"]
        )
        extra_cur_html = f"""
        <div style="margin-top:18px;">
            <p style="font-size:10px;font-weight:bold;color:#6b7280;text-transform:uppercase;margin:0 0 6px 0;">All Currencies in Selected Period (Not Mixed)</p>
            <table style="width:100%;border-collapse:collapse;font-size:9px;">
                <thead>
                    <tr style="background:#f3f4f6;color:#374151;">
                        <th style="padding:6px 8px;text-align:left;border-bottom:1px solid #d1d5db;">Currency</th>
                        <th style="padding:6px 8px;text-align:right;border-bottom:1px solid #d1d5db;">Invoices</th>
                        <th style="padding:6px 8px;text-align:right;border-bottom:1px solid #d1d5db;">Subtotal</th>
                        <th style="padding:6px 8px;text-align:right;border-bottom:1px solid #d1d5db;">Tax / VAT</th>
                        <th style="padding:6px 8px;text-align:right;border-bottom:1px solid #d1d5db;">Gross Total</th>
                        <th style="padding:6px 8px;text-align:right;border-bottom:1px solid #d1d5db;">Eff. Rate</th>
                    </tr>
                </thead>
                <tbody>{crows}</tbody>
            </table>
        </div>
        """

    html_doc = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8" /></head>
<body style="font-family:Helvetica,Arial,sans-serif;color:#1c1c1c;margin:0;padding:0;font-size:10px;">
  <table style="width:100%;border-collapse:collapse;border-bottom:2px solid #1c1c1c;padding-bottom:10px;margin-bottom:16px;">
    <tr>
      <td style="vertical-align:top;">
        <p style="margin:0;font-size:10px;font-weight:bold;color:#4a38f5;letter-spacing:1px;">DOCDESK WORKSPACE REPORT</p>
        <h1 style="margin:4px 0 4px 0;font-size:20px;color:#1c1c1c;">Tax &amp; VAT Summary Report</h1>
        <p style="margin:0;font-size:9.5px;color:#6b7280;">Period: {e(period)} &nbsp;|&nbsp; Currency: <b>{cur}</b></p>
      </td>
      <td style="vertical-align:top;text-align:right;color:#6b7280;font-size:9px;">
        <p style="margin:0;">Generated: {e(generated)}</p>
        <p style="margin:4px 0 0 0;">Invoices: <b>{summary['invoice_count']}</b> ({summary['taxed_invoice_count']} taxed)</p>
      </td>
    </tr>
  </table>

  <table style="width:100%;border-collapse:collapse;margin-bottom:18px;">
    <tr>
      <td style="width:25%;padding:10px;border:1px solid #e5e7eb;background:#f9fafb;">
        <p style="margin:0;font-size:8.5px;color:#6b7280;text-transform:uppercase;">Invoices</p>
        <p style="margin:4px 0 0 0;font-size:15px;font-weight:bold;color:#1c1c1c;">{summary['invoice_count']}</p>
      </td>
      <td style="width:25%;padding:10px;border:1px solid #e5e7eb;background:#f9fafb;">
        <p style="margin:0;font-size:8.5px;color:#6b7280;text-transform:uppercase;">Taxable Subtotal</p>
        <p style="margin:4px 0 0 0;font-size:14px;font-weight:bold;color:#1c1c1c;">{cur} {_fmt_display(summary['subtotal'])}</p>
      </td>
      <td style="width:25%;padding:10px;border:1px solid #c7d2fe;background:#eef2ff;">
        <p style="margin:0;font-size:8.5px;color:#4a38f5;text-transform:uppercase;font-weight:bold;">Total Tax / VAT</p>
        <p style="margin:4px 0 0 0;font-size:14px;font-weight:bold;color:#4a38f5;">{cur} {_fmt_display(summary['tax'])}</p>
      </td>
      <td style="width:25%;padding:10px;border:1px solid #e5e7eb;background:#f9fafb;">
        <p style="margin:0;font-size:8.5px;color:#6b7280;text-transform:uppercase;">Gross Total ({e(summary['effective_tax_rate_pct'])}%)</p>
        <p style="margin:4px 0 0 0;font-size:14px;font-weight:bold;color:#1c1c1c;">{cur} {_fmt_display(summary['total'])}</p>
      </td>
    </tr>
  </table>

  <p style="font-size:10px;font-weight:bold;color:#1c1c1c;text-transform:uppercase;margin:0 0 6px 0;">Monthly Tax / VAT Breakdown ({cur})</p>
  <table style="width:100%;border-collapse:collapse;font-size:9.5px;margin-bottom:18px;">
    <thead>
      <tr style="background:#1c1c1c;color:#ffffff;">
        <th style="padding:7px 8px;text-align:left;">Month</th>
        <th style="padding:7px 8px;text-align:right;">Invoices</th>
        <th style="padding:7px 8px;text-align:right;">Subtotal</th>
        <th style="padding:7px 8px;text-align:right;">Tax / VAT</th>
        <th style="padding:7px 8px;text-align:right;">Gross Total</th>
        <th style="padding:7px 8px;text-align:right;">Eff. Rate</th>
      </tr>
    </thead>
    <tbody>
      {month_rows}
      <tr style="background:#f3f4f6;font-weight:bold;">
        <td style="padding:7px 8px;">TOTAL</td>
        <td style="padding:7px 8px;text-align:right;">{summary['invoice_count']}</td>
        <td style="padding:7px 8px;text-align:right;">{_fmt_display(summary['subtotal'])}</td>
        <td style="padding:7px 8px;text-align:right;color:#4a38f5;">{_fmt_display(summary['tax'])}</td>
        <td style="padding:7px 8px;text-align:right;">{_fmt_display(summary['total'])}</td>
        <td style="padding:7px 8px;text-align:right;">{e(summary['effective_tax_rate_pct'])}%</td>
      </tr>
    </tbody>
  </table>

  <p style="font-size:10px;font-weight:bold;color:#1c1c1c;text-transform:uppercase;margin:0 0 6px 0;">Supplier-Wise Tax / VAT Breakdown ({cur})</p>
  <table style="width:100%;border-collapse:collapse;font-size:9.5px;">
    <thead>
      <tr style="background:#1c1c1c;color:#ffffff;">
        <th style="padding:7px 8px;text-align:left;">Supplier</th>
        <th style="padding:7px 8px;text-align:right;">Invoices</th>
        <th style="padding:7px 8px;text-align:right;">Subtotal</th>
        <th style="padding:7px 8px;text-align:right;">Tax / VAT</th>
        <th style="padding:7px 8px;text-align:right;">Gross Total</th>
        <th style="padding:7px 8px;text-align:right;">Eff. Rate</th>
      </tr>
    </thead>
    <tbody>
      {sup_rows}
    </tbody>
  </table>

  {extra_cur_html}

  <p style="margin-top:20px;font-size:8.5px;color:#9ca3af;text-align:center;">
    Generated by DocDesk with exact Decimal arithmetic. Multi-currency figures are isolated per currency.
  </p>
</body>
</html>"""
    return render_html_to_pdf(html_doc)


def export_tax_summary_xlsx(summary: dict) -> bytes:
    """Build a styled 3-sheet Excel Tax & VAT Summary workbook via openpyxl."""
    wb = Workbook()
    cur = summary["active_currency"]
    header_fill = PatternFill(start_color="1C1C1C", end_color="1C1C1C", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=10)
    header_align = Alignment(vertical="center", horizontal="left")
    total_fill = PatternFill(start_color="F3F4F6", end_color="F3F4F6", fill_type="solid")
    total_font = Font(bold=True, size=10)
    money_fmt = "#,##0.00"
    pct_fmt = '0.00"%"'

    def style_header(ws, headers: list[str], widths: list[int]) -> None:
        ws.append(headers)
        for idx, width in enumerate(widths, start=1):
            cell = ws.cell(row=1, column=idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = header_align
            ws.column_dimensions[get_column_letter(idx)].width = width
        ws.freeze_panes = "A2"

    # Sheet 1: Summary by Supplier
    ws_sup = wb.active
    ws_sup.title = "Summary by Supplier"
    style_header(
        ws_sup,
        ["Supplier", "Currency", "Invoices", "Subtotal", "Tax / VAT", "Gross Total", "Effective Tax %"],
        [34, 11, 10, 16, 16, 16, 16],
    )
    for row in summary["by_supplier"]:
        ws_sup.append([
            row["supplier_name"],
            cur,
            row["invoice_count"],
            float(_d(row["subtotal"])),
            float(_d(row["tax"])),
            float(_d(row["total"])),
            float(_d(row["effective_tax_rate_pct"])),
        ])
        r = ws_sup.max_row
        for c in (4, 5, 6):
            ws_sup.cell(row=r, column=c).number_format = money_fmt
        ws_sup.cell(row=r, column=7).number_format = pct_fmt

    ws_sup.append([
        "TOTAL",
        cur,
        summary["invoice_count"],
        float(_d(summary["subtotal"])),
        float(_d(summary["tax"])),
        float(_d(summary["total"])),
        float(_d(summary["effective_tax_rate_pct"])),
    ])
    tr = ws_sup.max_row
    for c in range(1, 8):
        cell = ws_sup.cell(row=tr, column=c)
        cell.fill = total_fill
        cell.font = total_font
    for c in (4, 5, 6):
        ws_sup.cell(row=tr, column=c).number_format = money_fmt
    ws_sup.cell(row=tr, column=7).number_format = pct_fmt

    # Sheet 2: Monthly Tax
    ws_mon = wb.create_sheet("Monthly Tax")
    style_header(
        ws_mon,
        ["Month", "Currency", "Invoices", "Subtotal", "Tax / VAT", "Gross Total", "Effective Tax %"],
        [14, 11, 10, 16, 16, 16, 16],
    )
    for row in summary["by_month"]:
        ws_mon.append([
            row["month"],
            cur,
            row["invoice_count"],
            float(_d(row["subtotal"])),
            float(_d(row["tax"])),
            float(_d(row["total"])),
            float(_d(row["effective_tax_rate_pct"])),
        ])
        r = ws_mon.max_row
        for c in (4, 5, 6):
            ws_mon.cell(row=r, column=c).number_format = money_fmt
        ws_mon.cell(row=r, column=7).number_format = pct_fmt

    ws_mon.append([
        "TOTAL",
        cur,
        summary["invoice_count"],
        float(_d(summary["subtotal"])),
        float(_d(summary["tax"])),
        float(_d(summary["total"])),
        float(_d(summary["effective_tax_rate_pct"])),
    ])
    mtr = ws_mon.max_row
    for c in range(1, 8):
        cell = ws_mon.cell(row=mtr, column=c)
        cell.fill = total_fill
        cell.font = total_font
    for c in (4, 5, 6):
        ws_mon.cell(row=mtr, column=c).number_format = money_fmt
    ws_mon.cell(row=mtr, column=7).number_format = pct_fmt

    # Sheet 3: Tax Invoice Ledger
    ws_inv = wb.create_sheet("Tax Invoice Ledger")
    style_header(
        ws_inv,
        ["Date", "Invoice #", "Supplier", "Currency", "Subtotal", "Tax / VAT", "Gross Total", "Eff. Rate %", "Status", "Payment"],
        [13, 18, 30, 11, 15, 15, 15, 13, 14, 12],
    )
    for row in summary["invoices"]:
        ws_inv.append([
            row["invoice_date"] or "",
            row["invoice_number"] or "",
            row["supplier_name"],
            row["currency"],
            float(_d(row["subtotal"])),
            float(_d(row["tax"])),
            float(_d(row["total"])),
            float(_d(row["effective_tax_rate_pct"])),
            row["status"],
            row["payment_status"],
        ])
        r = ws_inv.max_row
        for c in (5, 6, 7):
            ws_inv.cell(row=r, column=c).number_format = money_fmt
        ws_inv.cell(row=r, column=8).number_format = pct_fmt

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
