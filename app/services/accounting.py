"""Accounting sync exports (QuickBooks Online & Xero Bills CSV) and bulk selected-document exports."""
import csv
import io
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.models import Document, Invoice

TWO_DP = Decimal("0.01")


def _d(v) -> Decimal | None:
    if v is None or v == "":
        return None
    if isinstance(v, Decimal):
        return v
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _money_str(v) -> str:
    d = _d(v)
    if d is None:
        return "0.00"
    return str(d.quantize(TWO_DP, rounding=ROUND_HALF_UP))


def _money_cell(v) -> float | None:
    d = _d(v)
    return float(d.quantize(TWO_DP, rounding=ROUND_HALF_UP)) if d is not None else None


def _qty_str(v) -> str:
    d = _d(v)
    if d is None:
        return "1"
    return format(d.normalize(), "f")


def _query_invoice_rows(
    db,
    document_ids: list[str] | None = None,
    currency: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
):
    stmt = (
        select(Invoice, Document)
        .join(Document, Document.id == Invoice.document_id)
        .options(selectinload(Invoice.line_items), selectinload(Invoice.issues))
    )
    if document_ids is not None:
        if not document_ids:
            return []
        stmt = stmt.where(Document.id.in_(document_ids))
    if currency:
        stmt = stmt.where(Invoice.currency == currency.strip().upper())
    if date_from:
        stmt = stmt.where(Invoice.invoice_date >= date_from)
    if date_to:
        stmt = stmt.where(Invoice.invoice_date <= date_to)
    stmt = stmt.order_by(Invoice.invoice_date.desc(), Invoice.created_at.desc())
    return db.execute(stmt).all()


def export_accounting_csv(
    db,
    fmt: str,
    document_ids: list[str] | None = None,
    currency: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> tuple[bytes, str, str]:
    """Export invoices as QuickBooks Online or Xero Bills-compatible CSV (UTF-8-BOM)."""
    rows = _query_invoice_rows(db, document_ids=document_ids, currency=currency, date_from=date_from, date_to=date_to)
    buf = io.StringIO()
    writer = csv.writer(buf)

    if fmt == "xero_csv":
        writer.writerow([
            "*ContactName",
            "*InvoiceNumber",
            "*InvoiceDate",
            "*DueDate",
            "Currency",
            "*Description",
            "*Quantity",
            "*UnitAmount",
            "TaxAmount",
            "Total",
            "Status",
        ])
        for inv, doc in rows:
            supplier = (inv.supplier_name or "Unknown Supplier").strip()
            inv_no = (inv.invoice_number or doc.filename).strip()
            inv_date = inv.invoice_date or ""
            due_date = inv.due_date or inv_date
            cur = (inv.currency or "").upper()
            tax_str = _money_str(inv.tax)
            total_str = _money_str(inv.total)
            pay_status = (inv.payment_status or "unpaid").upper()
            if inv.line_items:
                for idx, li in enumerate(inv.line_items):
                    qty = _qty_str(li.quantity)
                    unit_amt = _money_str(li.unit_price if li.unit_price is not None else li.amount)
                    writer.writerow([
                        supplier,
                        inv_no,
                        inv_date,
                        due_date,
                        cur,
                        (li.description or f"Line {li.position}").strip(),
                        qty,
                        unit_amt,
                        tax_str if idx == 0 else "0.00",
                        total_str if idx == 0 else "",
                        pay_status,
                    ])
            else:
                writer.writerow([
                    supplier,
                    inv_no,
                    inv_date,
                    due_date,
                    cur,
                    f"Invoice {inv_no}",
                    "1",
                    _money_str(inv.subtotal if inv.subtotal is not None else inv.total),
                    tax_str,
                    total_str,
                    pay_status,
                ])
        return buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8", "docdesk-xero-bills.csv"

    # Default: quickbooks_csv
    writer.writerow([
        "*BillNo",
        "*Supplier",
        "*BillDate",
        "DueDate",
        "Currency",
        "LineDescription",
        "LineAmount",
        "TaxAmount",
        "TotalAmount",
        "PaymentStatus",
    ])
    for inv, doc in rows:
        bill_no = (inv.invoice_number or doc.filename).strip()
        supplier = (inv.supplier_name or "Unknown Supplier").strip()
        bill_date = inv.invoice_date or ""
        due_date = inv.due_date or bill_date
        cur = (inv.currency or "").upper()
        tax_str = _money_str(inv.tax)
        total_str = _money_str(inv.total)
        pay_status = (inv.payment_status or "unpaid").upper()
        if inv.line_items:
            for idx, li in enumerate(inv.line_items):
                line_amt = li.amount
                if line_amt is None and li.quantity is not None and li.unit_price is not None:
                    line_amt = _d(li.quantity) * _d(li.unit_price)  # type: ignore[operator]
                writer.writerow([
                    bill_no,
                    supplier,
                    bill_date,
                    due_date,
                    cur,
                    (li.description or f"Line {li.position}").strip(),
                    _money_str(line_amt),
                    tax_str if idx == 0 else "0.00",
                    total_str if idx == 0 else "",
                    pay_status,
                ])
        else:
            writer.writerow([
                bill_no,
                supplier,
                bill_date,
                due_date,
                cur,
                f"Bill {bill_no}",
                _money_str(inv.subtotal if inv.subtotal is not None else inv.total),
                tax_str,
                total_str,
                pay_status,
            ])
    return buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8", "docdesk-quickbooks-bills.csv"


def export_selected_documents(db, document_ids: list[str], fmt: str) -> tuple[bytes, str, str]:
    """Export strictly the selected documents as xlsx, csv, quickbooks_csv, or xero_csv."""
    if fmt in ("quickbooks_csv", "xero_csv"):
        return export_accounting_csv(db, fmt, document_ids=document_ids)

    rows = _query_invoice_rows(db, document_ids=document_ids)
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "filename", "doc_role", "invoice_number", "invoice_date", "due_date",
            "supplier_name", "customer_name", "currency", "subtotal", "tax", "total",
            "status", "payment_status", "issue_count", "line_item_count",
        ])
        for inv, doc in rows:
            writer.writerow([
                doc.filename,
                doc.doc_role,
                inv.invoice_number or "",
                inv.invoice_date or "",
                inv.due_date or "",
                inv.supplier_name or "",
                inv.customer_name or "",
                inv.currency or "",
                _money_str(inv.subtotal) if inv.subtotal is not None else "",
                _money_str(inv.tax) if inv.tax is not None else "",
                _money_str(inv.total) if inv.total is not None else "",
                inv.status,
                inv.payment_status or "unpaid",
                len(inv.issues),
                len(inv.line_items),
            ])
        return buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8", "docdesk-selected-invoices.csv"

    # Styled 3-sheet Excel workbook
    wb = Workbook()
    header_fill = PatternFill(start_color="1C1C1C", end_color="1C1C1C", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=10)
    header_align = Alignment(vertical="center", horizontal="left")
    money_fmt = "#,##0.00"

    def style_header(ws, headers: list[str], widths: list[int]) -> None:
        ws.append(headers)
        for idx, width in enumerate(widths, start=1):
            cell = ws.cell(row=1, column=idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = header_align
            ws.column_dimensions[get_column_letter(idx)].width = width
        ws.freeze_panes = "A2"

    ws_inv = wb.active
    ws_inv.title = "Invoices"
    style_header(
        ws_inv,
        [
            "Filename", "Doc Role", "Invoice #", "Date", "Due Date", "Supplier", "Customer",
            "Currency", "Subtotal", "Tax", "Total", "Status", "Payment", "Issues", "Line Items",
        ],
        [28, 15, 18, 13, 13, 28, 28, 10, 14, 14, 14, 14, 11, 9, 11],
    )
    ws_lines = wb.create_sheet("Line Items")
    style_header(
        ws_lines,
        ["Filename", "Invoice #", "Pos", "Description", "Quantity", "Unit Price", "Amount", "Currency"],
        [26, 18, 6, 44, 11, 14, 14, 10],
    )
    ws_issues = wb.create_sheet("Validation Issues")
    style_header(
        ws_issues,
        ["Filename", "Invoice #", "Severity", "Code", "Field", "Message"],
        [26, 18, 12, 24, 16, 56],
    )

    for inv, doc in rows:
        ws_inv.append([
            doc.filename,
            doc.doc_role,
            inv.invoice_number or "",
            inv.invoice_date or "",
            inv.due_date or "",
            inv.supplier_name or "",
            inv.customer_name or "",
            inv.currency or "",
            _money_cell(inv.subtotal),
            _money_cell(inv.tax),
            _money_cell(inv.total),
            inv.status,
            inv.payment_status or "unpaid",
            len(inv.issues),
            len(inv.line_items),
        ])
        r = ws_inv.max_row
        for col in (9, 10, 11):
            ws_inv.cell(row=r, column=col).number_format = money_fmt

        for li in inv.line_items:
            ws_lines.append([
                doc.filename,
                inv.invoice_number or "",
                li.position,
                li.description or "",
                float(_d(li.quantity)) if _d(li.quantity) is not None else None,  # type: ignore[arg-type]
                _money_cell(li.unit_price),
                _money_cell(li.amount),
                inv.currency or "",
            ])
            lr = ws_lines.max_row
            ws_lines.cell(row=lr, column=6).number_format = money_fmt
            ws_lines.cell(row=lr, column=7).number_format = money_fmt

        for iss in inv.issues:
            ws_issues.append([
                doc.filename,
                inv.invoice_number or "",
                iss.severity,
                iss.code,
                iss.field or "",
                iss.message,
            ])

    out = io.BytesIO()
    wb.save(out)
    return (
        out.getvalue(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "docdesk-selected-invoices.xlsx",
    )
