"""Smart Fraud Guard: near-duplicate detection and historical price-spike alerts.

All money math uses exact ``Decimal`` arithmetic with ``ROUND_HALF_UP``; currencies are
never mixed when comparing totals or unit prices.
"""
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from rapidfuzz import fuzz
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.models import Document, Invoice
from app.pipeline.normalize import supplier_key

NEAR_DUP_AMOUNT_TOL = Decimal("0.02")
NEAR_DUP_DAYS = 5
LINE_DESC_FUZZY_MIN = 85
LINE_PRICE_SPIKE_RATIO = Decimal("1.25")  # +25% or more vs historical median
TOTAL_SPIKE_RATIO = Decimal("1.50")  # +50% or more vs historical median (>=2 priors)
TWO_DP = Decimal("0.01")
ONE_DP = Decimal("0.1")


def _d(v) -> Decimal | None:
    if v is None or v == "":
        return None
    if isinstance(v, Decimal):
        return v
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _fmt(v: Decimal) -> str:
    return f"{v.quantize(TWO_DP, rounding=ROUND_HALF_UP):,.2f}"


def _money_str(v: Decimal) -> str:
    return str(v.quantize(TWO_DP, rounding=ROUND_HALF_UP))


def _parse_date(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return date.fromisoformat(s.strip()[:10])
    except ValueError:
        return None


def _median_decimal(vals: list[Decimal]) -> Decimal:
    ordered = sorted(vals)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / Decimal("2")


def _cur(s: str | None) -> str:
    return (s or "").strip().upper()


def _same_currency(c1: str, c2: str) -> bool:
    if not c1 or not c2:
        return True
    return c1 == c2


def near_duplicate_issues(
    db,
    doc_id: str,
    supplier_name: str | None,
    total: Decimal | None,
    currency: str | None,
    invoice_date: str | None,
    invoice_number: str | None = None,
) -> list[dict]:
    """Emit POSSIBLE_DUPLICATE when another document shares supplier, currency, total (±0.02),
    and date (±5 days) even if the file hash or invoice number differs."""
    tot = _d(total)
    if not supplier_name or tot is None or tot <= 0:
        return []
    skey = supplier_key(supplier_name)
    if not skey:
        return []
    cur = _cur(currency)
    d_cur = _parse_date(invoice_date)
    num_clean = (invoice_number or "").strip()

    others = db.scalars(
        select(Invoice).where(Invoice.document_id != doc_id, Invoice.total.is_not(None))
    ).all()
    for other in others:
        if supplier_key(other.supplier_name) != skey:
            continue
        if not _same_currency(cur, _cur(other.currency)):
            continue
        other_num = (other.invoice_number or "").strip()
        if num_clean and other_num and num_clean == other_num:
            # Already caught by exact DUPLICATE_INVOICE rule
            continue
        other_tot = _d(other.total)
        if other_tot is None or abs(other_tot - tot) > NEAR_DUP_AMOUNT_TOL:
            continue
        d_other = _parse_date(other.invoice_date)
        if d_cur is not None and d_other is not None:
            if abs((d_cur - d_other).days) > NEAR_DUP_DAYS:
                continue
        prefix = f"{cur} " if cur else ""
        return [{
            "code": "POSSIBLE_DUPLICATE",
            "field": "total",
            "severity": "warning",
            "message": (
                f"Possible duplicate: same supplier and amount ({prefix}{_fmt(tot)}) "
                f"within {NEAR_DUP_DAYS} days as invoice {other.invoice_number or other.id} "
                f"(document {other.document_id})"
            ),
        }]
    return []


def price_spike_issues(
    db,
    doc_id: str,
    supplier_name: str | None,
    currency: str | None,
    line_items: list[dict],
    total: Decimal | None,
) -> list[dict]:
    """Emit PRICE_SPIKE when line-item unit prices jump >= +25% (fuzzy description match)
    or when the overall invoice total jumps >= +50% over >=2 prior invoices."""
    if not supplier_name:
        return []
    skey = supplier_key(supplier_name)
    if not skey:
        return []
    cur = _cur(currency)
    prefix = f"{cur} " if cur else ""

    all_others = db.scalars(
        select(Invoice)
        .options(selectinload(Invoice.line_items))
        .where(Invoice.document_id != doc_id)
    ).all()
    prior_invs = [
        o for o in all_others
        if supplier_key(o.supplier_name) == skey and _same_currency(cur, _cur(o.currency))
    ]
    if not prior_invs:
        return []

    prior_lines: list[tuple[str, Decimal]] = []
    for o in prior_invs:
        for li in o.line_items:
            p_desc = (li.description or "").strip()
            p_up = _d(li.unit_price)
            if p_desc and p_up is not None and p_up > 0:
                prior_lines.append((p_desc, p_up))

    issues: list[dict] = []
    for idx, li in enumerate(line_items, start=1):
        desc = (li.get("description") or "").strip()
        up = _d(li.get("unit_price"))
        if not desc or up is None or up <= 0:
            continue
        matched_prices = [
            p_up for p_desc, p_up in prior_lines
            if fuzz.token_set_ratio(desc.lower(), p_desc.lower()) >= LINE_DESC_FUZZY_MIN
        ]
        if not matched_prices:
            continue
        baseline = _median_decimal(matched_prices)
        if baseline > 0 and up >= baseline * LINE_PRICE_SPIKE_RATIO:
            pct = ((up - baseline) / baseline * Decimal("100")).quantize(ONE_DP, rounding=ROUND_HALF_UP)
            pos = li.get("position", idx)
            issues.append({
                "code": "PRICE_SPIKE",
                "field": f"line_items[{pos}]",
                "severity": "warning",
                "message": (
                    f"Price spike on '{desc[:60]}': {prefix}{_fmt(up)} is +{pct}% "
                    f"above historical median {prefix}{_fmt(baseline)}"
                ),
            })

    if not issues:
        tot = _d(total)
        if tot is not None and tot > 0:
            prior_totals = [
                _d(o.total) for o in prior_invs
                if _d(o.total) is not None and _d(o.total) > 0
            ]
            if len(prior_totals) >= 2:
                baseline = _median_decimal(prior_totals)  # type: ignore[arg-type]
                if baseline > 0 and tot >= baseline * TOTAL_SPIKE_RATIO:
                    pct = ((tot - baseline) / baseline * Decimal("100")).quantize(ONE_DP, rounding=ROUND_HALF_UP)
                    issues.append({
                        "code": "PRICE_SPIKE",
                        "field": "total",
                        "severity": "warning",
                        "message": (
                            f"Invoice total {prefix}{_fmt(tot)} is +{pct}% above this supplier's "
                            f"historical median ({prefix}{_fmt(baseline)})"
                        ),
                    })
    return issues


def scan_workspace_anomalies(
    db,
    currency: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict:
    """Scan the workspace for duplicate/near-duplicate invoices and historical price spikes."""
    rows = db.execute(
        select(Invoice, Document)
        .join(Document, Document.id == Invoice.document_id)
        .options(selectinload(Invoice.line_items))
        .order_by(Invoice.invoice_date.asc(), Invoice.created_at.asc())
    ).all()

    cur_filter = _cur(currency) if currency else ""

    def _in_scope(inv: Invoice) -> bool:
        if cur_filter and _cur(inv.currency) != cur_filter:
            return False
        if date_from and (not inv.invoice_date or inv.invoice_date < date_from):
            return False
        if date_to and (not inv.invoice_date or inv.invoice_date > date_to):
            return False
        return True

    items: list[dict] = []
    seen_pairs: set[tuple[str, str]] = set()
    near_dup_count = 0
    price_spike_count = 0

    # 1. Duplicate & near-duplicate pair scan across distinct documents
    n = len(rows)
    for i in range(n):
        inv_a, doc_a = rows[i]
        tot_a = _d(inv_a.total)
        skey_a = supplier_key(inv_a.supplier_name)
        if not skey_a or tot_a is None or tot_a <= 0:
            continue
        cur_a = _cur(inv_a.currency)
        da = _parse_date(inv_a.invoice_date)
        num_a = (inv_a.invoice_number or "").strip()

        for j in range(i + 1, n):
            inv_b, doc_b = rows[j]
            if doc_a.id == doc_b.id:
                continue
            pair = (min(inv_a.id, inv_b.id), max(inv_a.id, inv_b.id))
            if pair in seen_pairs:
                continue
            if not (_in_scope(inv_a) or _in_scope(inv_b)):
                continue
            if supplier_key(inv_b.supplier_name) != skey_a:
                continue
            cur_b = _cur(inv_b.currency)
            if not _same_currency(cur_a, cur_b):
                continue

            tot_b = _d(inv_b.total)
            num_b = (inv_b.invoice_number or "").strip()
            exact_num = bool(num_a and num_b and num_a == num_b)

            if exact_num:
                seen_pairs.add(pair)
                near_dup_count += 1
                target_inv, target_doc = (inv_b, doc_b) if _in_scope(inv_b) else (inv_a, doc_a)
                other_inv, other_doc = (inv_a, doc_a) if target_inv.id == inv_b.id else (inv_b, doc_b)
                disp_cur = _cur(target_inv.currency) or None
                items.append({
                    "id": f"dup-{pair[0]}-{pair[1]}",
                    "kind": "duplicate",
                    "severity": "error",
                    "document_id": target_doc.id,
                    "invoice_id": target_inv.id,
                    "filename": target_doc.filename,
                    "invoice_number": target_inv.invoice_number,
                    "invoice_date": target_inv.invoice_date,
                    "supplier_name": target_inv.supplier_name,
                    "currency": disp_cur,
                    "amount": _money_str(_d(target_inv.total) or Decimal("0")),
                    "baseline_amount": _money_str(_d(other_inv.total) or Decimal("0")),
                    "delta_pct": None,
                    "related_document_id": other_doc.id,
                    "related_invoice_number": other_inv.invoice_number,
                    "item_description": None,
                    "message": (
                        f"Duplicate invoice #{target_inv.invoice_number} from "
                        f"{target_inv.supplier_name or 'supplier'} appears in multiple documents."
                    ),
                })
                continue

            if tot_b is None or abs(tot_b - tot_a) > NEAR_DUP_AMOUNT_TOL:
                continue
            db_date = _parse_date(inv_b.invoice_date)
            day_gap: int | None = None
            if da is not None and db_date is not None:
                day_gap = abs((db_date - da).days)
                if day_gap > NEAR_DUP_DAYS:
                    continue

            seen_pairs.add(pair)
            near_dup_count += 1
            target_inv, target_doc = (inv_b, doc_b) if _in_scope(inv_b) else (inv_a, doc_a)
            other_inv, other_doc = (inv_a, doc_a) if target_inv.id == inv_b.id else (inv_b, doc_b)
            disp_cur = _cur(target_inv.currency) or None
            prefix = f"{disp_cur} " if disp_cur else ""
            gap_txt = f"{day_gap} day{'s' if day_gap != 1 else ''} apart" if day_gap is not None else "matching amount"
            items.append({
                "id": f"ndup-{pair[0]}-{pair[1]}",
                "kind": "near_duplicate",
                "severity": "warning",
                "document_id": target_doc.id,
                "invoice_id": target_inv.id,
                "filename": target_doc.filename,
                "invoice_number": target_inv.invoice_number,
                "invoice_date": target_inv.invoice_date,
                "supplier_name": target_inv.supplier_name,
                "currency": disp_cur,
                "amount": _money_str(_d(target_inv.total) or Decimal("0")),
                "baseline_amount": _money_str(_d(other_inv.total) or Decimal("0")),
                "delta_pct": None,
                "related_document_id": other_doc.id,
                "related_invoice_number": other_inv.invoice_number,
                "item_description": None,
                "message": (
                    f"Possible duplicate: {prefix}{_fmt(_d(target_inv.total) or Decimal('0'))} "
                    f"({gap_txt}) matches {other_inv.invoice_number or other_doc.filename}."
                ),
            })

    # 2. Historical price-spike scan (line-item >= +25% vs prior invoices, total >= +50% fallback)
    for idx, (inv, doc) in enumerate(rows):
        if not _in_scope(inv):
            continue
        skey = supplier_key(inv.supplier_name)
        if not skey:
            continue
        cur = _cur(inv.currency)
        prefix = f"{cur} " if cur else ""

        prior_invs = [
            other for other, other_doc in rows[:idx]
            if other_doc.id != doc.id
            and supplier_key(other.supplier_name) == skey
            and _same_currency(cur, _cur(other.currency))
        ]
        if not prior_invs:
            continue

        prior_lines: list[tuple[str, Decimal]] = []
        for o in prior_invs:
            for li in o.line_items:
                pd = (li.description or "").strip()
                pu = _d(li.unit_price)
                if pd and pu is not None and pu > 0:
                    prior_lines.append((pd, pu))

        inv_spiked = False
        for li in inv.line_items:
            desc = (li.description or "").strip()
            up = _d(li.unit_price)
            if not desc or up is None or up <= 0:
                continue
            matched = [
                pu for pd, pu in prior_lines
                if fuzz.token_set_ratio(desc.lower(), pd.lower()) >= LINE_DESC_FUZZY_MIN
            ]
            if not matched:
                continue
            baseline = _median_decimal(matched)
            if baseline > 0 and up >= baseline * LINE_PRICE_SPIKE_RATIO:
                pct = ((up - baseline) / baseline * Decimal("100")).quantize(ONE_DP, rounding=ROUND_HALF_UP)
                inv_spiked = True
                price_spike_count += 1
                items.append({
                    "id": f"spike-{inv.id}-li-{li.position}",
                    "kind": "price_spike",
                    "severity": "warning",
                    "document_id": doc.id,
                    "invoice_id": inv.id,
                    "filename": doc.filename,
                    "invoice_number": inv.invoice_number,
                    "invoice_date": inv.invoice_date,
                    "supplier_name": inv.supplier_name,
                    "currency": cur or None,
                    "amount": _money_str(up),
                    "baseline_amount": _money_str(baseline),
                    "delta_pct": float(pct),
                    "related_document_id": None,
                    "related_invoice_number": None,
                    "item_description": desc,
                    "message": (
                        f"'{desc[:50]}' unit price jumped +{pct}% "
                        f"({prefix}{_fmt(up)} vs median {prefix}{_fmt(baseline)})."
                    ),
                })

        if not inv_spiked:
            tot = _d(inv.total)
            if tot is not None and tot > 0:
                prior_totals = [
                    t for o in prior_invs
                    if (t := _d(o.total)) is not None and t > 0
                ]
                if len(prior_totals) >= 2:
                    baseline = _median_decimal(prior_totals)
                    if baseline > 0 and tot >= baseline * TOTAL_SPIKE_RATIO:
                        pct = ((tot - baseline) / baseline * Decimal("100")).quantize(ONE_DP, rounding=ROUND_HALF_UP)
                        price_spike_count += 1
                        items.append({
                            "id": f"spike-{inv.id}-total",
                            "kind": "price_spike",
                            "severity": "warning",
                            "document_id": doc.id,
                            "invoice_id": inv.id,
                            "filename": doc.filename,
                            "invoice_number": inv.invoice_number,
                            "invoice_date": inv.invoice_date,
                            "supplier_name": inv.supplier_name,
                            "currency": cur or None,
                            "amount": _money_str(tot),
                            "baseline_amount": _money_str(baseline),
                            "delta_pct": float(pct),
                            "related_document_id": None,
                            "related_invoice_number": None,
                            "item_description": None,
                            "message": (
                                f"Invoice total jumped +{pct}% "
                                f"({prefix}{_fmt(tot)} vs supplier median {prefix}{_fmt(baseline)})."
                            ),
                        })

    items.sort(key=lambda x: (0 if x["severity"] == "error" else 1, x["invoice_date"] or ""), reverse=False)
    return {
        "total_count": len(items),
        "near_duplicate_count": near_dup_count,
        "price_spike_count": price_spike_count,
        "items": items,
    }
