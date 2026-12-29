"""Spend analytics aggregation (exact Decimal, multi-currency safe) and CSV/Excel export."""
import csv
import io
from collections import Counter
from datetime import date, datetime, timezone
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.models import (
    Correction,
    CrossVerification,
    Document,
    Invoice,
    InvoiceStatus,
    SavedCatalogItem,
    SavedInvoiceTemplate,
    SavedParty,
    ThreeWayMatch,
)
from app.services.search import Filters, _invoice_query

ZERO = Decimal("0.00")
Q2 = Decimal("0.01")


def _d(val: Decimal | None) -> Decimal:
    return Decimal("0") if val is None else Decimal(str(val))


def _fmt(val: Decimal) -> str:
    return f"{val.quantize(Q2)}"


def _iso_utc(dt: datetime | None) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def compute_analytics(
    db: Session,
    date_from: str | None = None,
    date_to: str | None = None,
    currency: str | None = None,
) -> dict:
    # Distinct available currencies across all invoices (for the currency selector).
    raw_currencies = db.scalars(
        select(Invoice.currency).where(Invoice.currency.is_not(None)).distinct()
    ).all()
    available_currencies = sorted({c.upper() for c in raw_currencies if c})

    # Base query filtered by optional date range.
    stmt = select(Invoice, Document).join(Document, Document.id == Invoice.document_id)
    if date_from:
        stmt = stmt.where(Invoice.invoice_date >= date_from)
    if date_to:
        stmt = stmt.where(Invoice.invoice_date <= date_to)
    all_rows = db.execute(stmt.options(selectinload(Invoice.issues))).all()

    # Totals strictly grouped by currency so different currencies are never summed together.
    cur_totals: dict[str, dict[str, Decimal | int]] = {}
    for inv, _ in all_rows:
        cur = (inv.currency or "UNK").upper()
        bucket = cur_totals.setdefault(
            cur, {"total": Decimal("0"), "subtotal": Decimal("0"), "tax": Decimal("0"), "count": 0}
        )
        bucket["total"] = Decimal(bucket["total"]) + _d(inv.total)
        bucket["subtotal"] = Decimal(bucket["subtotal"]) + _d(inv.subtotal)
        bucket["tax"] = Decimal(bucket["tax"]) + _d(inv.tax)
        bucket["count"] = int(bucket["count"]) + 1

    totals_by_currency = [
        {
            "currency": cur,
            "total": _fmt(Decimal(vals["total"])),
            "subtotal": _fmt(Decimal(vals["subtotal"])),
            "tax": _fmt(Decimal(vals["tax"])),
            "invoice_count": int(vals["count"]),
        }
        for cur, vals in sorted(
            cur_totals.items(),
            key=lambda kv: (-int(kv[1]["count"]), -Decimal(kv[1]["total"]), kv[0]),
        )
    ]

    if currency and currency.strip():
        active_currency: str | None = currency.strip().upper()
    elif totals_by_currency:
        active_currency = totals_by_currency[0]["currency"]
    elif available_currencies:
        active_currency = available_currencies[0]
    else:
        active_currency = None

    # Scope detailed invoice metrics/status/issues to requested currency when explicitly passed.
    scoped_rows = (
        [(inv, doc) for inv, doc in all_rows if (inv.currency or "UNK").upper() == currency.strip().upper()]
        if currency and currency.strip()
        else all_rows
    )

    # Scoped chart series always stay single-currency so bars & shares are mathematically valid.
    chart_rows = (
        [(inv, doc) for inv, doc in all_rows if (inv.currency or "UNK").upper() == active_currency]
        if active_currency
        else []
    )

    # Document-level breakdowns (workspace wide)
    all_doc_status_rows = db.execute(select(Document.status, func.count()).group_by(Document.status)).all()
    documents_by_status = {str(k): int(v) for k, v in all_doc_status_rows if k}
    total_workspace_docs = sum(documents_by_status.values())

    all_doc_type_rows = db.execute(select(Document.file_type, func.count()).group_by(Document.file_type)).all()
    documents_by_type = [
        {
            "file_type": str(ft),
            "count": int(cnt),
            "share_pct": round((int(cnt) / total_workspace_docs) * 100, 1) if total_workspace_docs else 0.0,
        }
        for ft, cnt in sorted(all_doc_type_rows, key=lambda kv: (-int(kv[1]), str(kv[0])))
    ]

    all_doc_role_rows = db.execute(select(Document.doc_role, func.count()).group_by(Document.doc_role)).all()
    documents_by_role = {str(k or "invoice"): int(v) for k, v in all_doc_role_rows}

    doc_ids = {doc.id for _, doc in scoped_rows}
    document_count = len(doc_ids) if (date_from or date_to or currency) else total_workspace_docs

    status_counts: Counter[str] = Counter()
    extraction_counts: Counter[str] = Counter()
    issue_counts: Counter[tuple[str, str]] = Counter()
    for inv, _ in scoped_rows:
        status_counts[inv.status] += 1
        extraction_counts[inv.extraction_method or "llm"] += 1
        for iss in inv.issues:
            issue_counts[(iss.code, iss.severity)] += 1

    invoice_count = len(scoped_rows)
    ok_count = status_counts.get(InvoiceStatus.ok.value, 0)
    approved_count = status_counts.get(InvoiceStatus.approved.value, 0)
    needs_review_count = status_counts.get(InvoiceStatus.needs_review.value, 0)
    auto_pass_rate = round(((ok_count + approved_count) / invoice_count) * 100, 1) if invoice_count else 0.0

    proc_times = [doc.processing_ms for _, doc in scoped_rows if doc.processing_ms is not None]
    if not proc_times and not (date_from or date_to or currency):
        avg_ms = db.scalar(select(func.avg(Document.processing_ms)).where(Document.processing_ms.is_not(None)))
        avg_processing_ms = float(avg_ms) if avg_ms is not None else None
    else:
        avg_processing_ms = (sum(proc_times) / len(proc_times)) if proc_times else None

    # Monthly spend trend & leaderboards (single active currency).
    monthly_map: dict[str, dict[str, Decimal | int]] = {}
    supplier_map: dict[str, dict[str, Decimal | int]] = {}
    customer_map: dict[str, dict[str, Decimal | int]] = {}
    active_total_sum = Decimal("0")

    for inv, _ in chart_rows:
        amt = _d(inv.total)
        active_total_sum += amt
        month_key = inv.invoice_date[:7] if (inv.invoice_date and len(inv.invoice_date) >= 7) else "Undated"
        mb = monthly_map.setdefault(month_key, {"total": Decimal("0"), "count": 0})
        mb["total"] = Decimal(mb["total"]) + amt
        mb["count"] = int(mb["count"]) + 1

        sup = (inv.supplier_name or "Unknown supplier").strip()
        sb = supplier_map.setdefault(sup, {"total": Decimal("0"), "count": 0})
        sb["total"] = Decimal(sb["total"]) + amt
        sb["count"] = int(sb["count"]) + 1

        cust = (inv.customer_name or "Unknown customer").strip()
        cb = customer_map.setdefault(cust, {"total": Decimal("0"), "count": 0})
        cb["total"] = Decimal(cb["total"]) + amt
        cb["count"] = int(cb["count"]) + 1

    monthly_spend = [
        {
            "month": month,
            "currency": active_currency or "USD",
            "total": _fmt(Decimal(vals["total"])),
            "invoice_count": int(vals["count"]),
        }
        for month, vals in sorted(monthly_map.items(), key=lambda kv: (kv[0] == "Undated", kv[0]))
    ]

    top_suppliers = []
    for sup, vals in sorted(
        supplier_map.items(),
        key=lambda kv: (-Decimal(kv[1]["total"]), -int(kv[1]["count"]), kv[0].lower()),
    )[:10]:
        stotal = Decimal(vals["total"])
        share = round(float((stotal / active_total_sum) * 100), 1) if active_total_sum > 0 else 0.0
        top_suppliers.append({
            "supplier_name": sup,
            "currency": active_currency or "USD",
            "total": _fmt(stotal),
            "invoice_count": int(vals["count"]),
            "share_pct": share,
        })

    top_customers = []
    for cust, vals in sorted(
        customer_map.items(),
        key=lambda kv: (-Decimal(kv[1]["total"]), -int(kv[1]["count"]), kv[0].lower()),
    )[:8]:
        ctotal = Decimal(vals["total"])
        share = round(float((ctotal / active_total_sum) * 100), 1) if active_total_sum > 0 else 0.0
        top_customers.append({
            "customer_name": cust,
            "currency": active_currency or "USD",
            "total": _fmt(ctotal),
            "invoice_count": int(vals["count"]),
            "share_pct": share,
        })

    issues_by_code = [
        {"code": code, "severity": severity, "count": count}
        for (code, severity), count in sorted(issue_counts.items(), key=lambda kv: (-kv[1], kv[0][0]))
    ]

    # Verification stats (2-way cross-verify + 3-way AP match)
    cv_rows = db.execute(select(CrossVerification.status, func.count()).group_by(CrossVerification.status)).all()
    cv_map = {str(k): int(v) for k, v in cv_rows}
    tw_rows = db.execute(select(ThreeWayMatch.status, func.count()).group_by(ThreeWayMatch.status)).all()
    tw_map = {str(k): int(v) for k, v in tw_rows}
    verification_stats = {
        "two_way_total": sum(cv_map.values()),
        "two_way_matches": cv_map.get("match", 0),
        "two_way_mismatches": cv_map.get("mismatch", 0),
        "three_way_total": sum(tw_map.values()),
        "three_way_approved": tw_map.get("approved", 0),
        "three_way_variance": tw_map.get("variance", 0),
        "three_way_blocked": tw_map.get("blocked", 0),
    }

    # Directory & studio stats
    saved_templates = db.scalar(select(func.count()).select_from(SavedInvoiceTemplate)) or 0
    saved_suppliers = db.scalar(
        select(func.count()).select_from(SavedParty).where(SavedParty.role == "supplier")
    ) or 0
    saved_customers = db.scalar(
        select(func.count()).select_from(SavedParty).where(SavedParty.role == "customer")
    ) or 0
    catalog_items = db.scalar(select(func.count()).select_from(SavedCatalogItem)) or 0
    directory_stats = {
        "saved_templates": int(saved_templates),
        "saved_suppliers": int(saved_suppliers),
        "saved_customers": int(saved_customers),
        "catalog_items": int(catalog_items),
    }

    # Payment lifecycle stats (counts across scoped_rows; exact Decimal totals in active_currency)
    def _eff_pay(inv_obj: Invoice) -> str:
        st = (inv_obj.payment_status or "unpaid").lower()
        if st == "paid":
            return "paid"
        if inv_obj.due_date and inv_obj.due_date < date.today().isoformat():
            return "overdue"
        return st

    pay_counts: Counter[str] = Counter()
    for inv, _ in scoped_rows:
        pay_counts[_eff_pay(inv)] += 1

    collected_sum = Decimal("0")
    outstanding_sum = Decimal("0")
    overdue_sum = Decimal("0")
    for inv, _ in chart_rows:
        tot = _d(inv.total)
        paid = _d(inv.amount_paid)
        eff = _eff_pay(inv)
        if eff == "paid":
            collected_sum += tot if tot > Decimal("0") else paid
        else:
            collected_sum += paid
            bal = tot - paid
            if bal > Decimal("0"):
                outstanding_sum += bal
                if eff == "overdue":
                    overdue_sum += bal

    payment_stats = {
        "unpaid_count": pay_counts.get("unpaid", 0),
        "partial_count": pay_counts.get("partial", 0),
        "paid_count": pay_counts.get("paid", 0),
        "overdue_count": pay_counts.get("overdue", 0),
        "collected_total": _fmt(collected_sum),
        "outstanding_total": _fmt(outstanding_sum),
        "overdue_total": _fmt(overdue_sum),
    }

    # Recent invoices ledger (latest 10 scoped)
    recent_sorted = sorted(
        scoped_rows,
        key=lambda pair: (_iso_utc(pair[0].created_at), pair[0].invoice_date or ""),
        reverse=True,
    )[:10]
    recent_invoices = []
    for inv, doc in recent_sorted:
        paid = _d(inv.amount_paid)
        bal = (_d(inv.total) - paid) if inv.total is not None else None
        if bal is not None and bal < Decimal("0"):
            bal = Decimal("0")
        recent_invoices.append({
            "id": inv.id,
            "document_id": doc.id,
            "filename": doc.filename,
            "doc_role": doc.doc_role or "invoice",
            "invoice_number": inv.invoice_number,
            "invoice_date": inv.invoice_date,
            "due_date": inv.due_date,
            "supplier_name": inv.supplier_name,
            "customer_name": inv.customer_name,
            "subtotal": _fmt(_d(inv.subtotal)) if inv.subtotal is not None else None,
            "tax": _fmt(_d(inv.tax)) if inv.tax is not None else None,
            "total": _fmt(_d(inv.total)) if inv.total is not None else None,
            "currency": inv.currency,
            "status": inv.status,
            "payment_status": _eff_pay(inv),
            "amount_paid": _fmt(paid),
            "balance_due": _fmt(bal) if bal is not None else None,
            "issue_count": len(inv.issues),
            "extraction_method": inv.extraction_method or "llm",
        })

    # Unified recent activity feed (latest 10 events)
    activity_pool: list[tuple[str, dict]] = []
    for doc in db.scalars(select(Document).order_by(Document.created_at.desc()).limit(6)).all():
        ts = _iso_utc(doc.created_at)
        activity_pool.append((ts, {
            "kind": "upload",
            "title": f"Uploaded {doc.filename}",
            "subtitle": f"{doc.file_type.upper()} · {doc.doc_role.replace('_', ' ')}",
            "status": doc.status,
            "href": f"/documents/{doc.id}",
            "created_at": ts,
        }))
    for corr, inv in db.execute(
        select(Correction, Invoice)
        .join(Invoice, Invoice.id == Correction.invoice_id)
        .order_by(Correction.created_at.desc())
        .limit(5)
    ).all():
        ts = _iso_utc(corr.created_at)
        label = "Approved invoice" if corr.field == "status" and corr.new_value == "approved" else f"Edited {corr.field}"
        activity_pool.append((ts, {
            "kind": "approval" if corr.field == "status" and corr.new_value == "approved" else "correction",
            "title": f"{label} ({inv.invoice_number or 'Invoice'})",
            "subtitle": f"by {corr.reviewer}" if corr.reviewer else (f"{corr.old_value or '—'} → {corr.new_value or '—'}"),
            "status": "approved" if corr.new_value == "approved" else "info",
            "href": f"/documents/{inv.document_id}",
            "created_at": ts,
        }))
    for cv in db.scalars(select(CrossVerification).order_by(CrossVerification.created_at.desc()).limit(4)).all():
        ts = _iso_utc(cv.created_at)
        activity_pool.append((ts, {
            "kind": "two_way",
            "title": "2-Way comparison completed",
            "subtitle": f"{cv.summary.get('matches', 0)} agree · {cv.summary.get('mismatches', 0)} differ",
            "status": cv.status,
            "href": "/cross-verify",
            "created_at": ts,
        }))
    for tw in db.scalars(select(ThreeWayMatch).order_by(ThreeWayMatch.created_at.desc()).limit(4)).all():
        ts = _iso_utc(tw.created_at)
        activity_pool.append((ts, {
            "kind": "three_way",
            "title": "3-Way AP match completed",
            "subtitle": f"PO {tw.summary.get('po_total') or '—'} vs Inv {tw.summary.get('invoice_total') or '—'}",
            "status": tw.status,
            "href": "/cross-verify",
            "created_at": ts,
        }))
    activity_pool.sort(key=lambda pair: pair[0], reverse=True)
    recent_activity = [item for _, item in activity_pool[:10]]

    return {
        "available_currencies": available_currencies,
        "active_currency": active_currency,
        "totals_by_currency": totals_by_currency,
        "document_count": document_count,
        "invoice_count": invoice_count,
        "ok_count": ok_count,
        "approved_count": approved_count,
        "needs_review_count": needs_review_count,
        "auto_pass_rate": auto_pass_rate,
        "avg_processing_ms": round(avg_processing_ms, 1) if avg_processing_ms is not None else None,
        "monthly_spend": monthly_spend,
        "top_suppliers": top_suppliers,
        "top_customers": top_customers,
        "issues_by_code": issues_by_code,
        "status_breakdown": dict(status_counts),
        "documents_by_status": documents_by_status,
        "documents_by_type": documents_by_type,
        "documents_by_role": documents_by_role,
        "extraction_methods": dict(extraction_counts),
        "verification_stats": verification_stats,
        "directory_stats": directory_stats,
        "payment_stats": payment_stats,
        "recent_invoices": recent_invoices,
        "recent_activity": recent_activity,
    }


def _money_cell(v: Decimal | None) -> float | None:
    # openpyxl writes numeric Excel cells; quantize with Decimal first for exact 2-decimal precision.
    return None if v is None else float(Decimal(str(v)).quantize(Q2))


def export_invoices(db: Session, fmt: str, filters: Filters) -> tuple[bytes, str, str]:
    stmt = (
        _invoice_query(filters)
        .options(selectinload(Invoice.line_items), selectinload(Invoice.issues))
        .order_by(Invoice.invoice_date.desc(), Invoice.created_at.desc())
    )
    rows = db.execute(stmt).all()

    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "filename",
            "doc_role",
            "invoice_number",
            "invoice_date",
            "supplier_name",
            "customer_name",
            "currency",
            "subtotal",
            "tax",
            "total",
            "status",
            "issue_count",
            "line_item_count",
        ])
        for inv, doc in rows:
            writer.writerow([
                doc.filename,
                doc.doc_role,
                inv.invoice_number or "",
                inv.invoice_date or "",
                inv.supplier_name or "",
                inv.customer_name or "",
                inv.currency or "",
                _fmt(_d(inv.subtotal)) if inv.subtotal is not None else "",
                _fmt(_d(inv.tax)) if inv.tax is not None else "",
                _fmt(_d(inv.total)) if inv.total is not None else "",
                inv.status,
                len(inv.issues),
                len(inv.line_items),
            ])
        return buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8", "docdesk-invoices.csv"

    # Styled 3-sheet Excel workbook via openpyxl
    wb = Workbook()
    header_fill = PatternFill(start_color="1C1C1C", end_color="1C1C1C", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True, size=10)
    header_align = Alignment(vertical="center", horizontal="left")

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
            "Filename", "Doc Role", "Invoice #", "Date", "Supplier", "Customer",
            "Currency", "Subtotal", "Tax", "Total", "Status", "Issues", "Line Items",
        ],
        [28, 16, 18, 13, 28, 28, 10, 14, 14, 14, 15, 9, 11],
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

    money_fmt = "#,##0.00"
    for inv, doc in rows:
        ws_inv.append([
            doc.filename,
            doc.doc_role,
            inv.invoice_number or "",
            inv.invoice_date or "",
            inv.supplier_name or "",
            inv.customer_name or "",
            inv.currency or "",
            _money_cell(inv.subtotal),
            _money_cell(inv.tax),
            _money_cell(inv.total),
            inv.status,
            len(inv.issues),
            len(inv.line_items),
        ])
        r = ws_inv.max_row
        for col in (8, 9, 10):
            ws_inv.cell(row=r, column=col).number_format = money_fmt

        for li in inv.line_items:
            ws_lines.append([
                doc.filename,
                inv.invoice_number or "",
                li.position,
                li.description or "",
                float(Decimal(str(li.quantity))) if li.quantity is not None else None,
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
        "docdesk-invoices.xlsx",
    )
