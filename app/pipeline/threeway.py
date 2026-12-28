"""Enterprise 3-Way Matching: Purchase Order (PO) vs Delivery Receipt (GRN) vs Vendor Invoice."""
from decimal import Decimal

from rapidfuzz import fuzz

from app.config import get_settings
from app.pipeline.normalize import supplier_key

Q2 = Decimal("0.01")


def _d(val) -> Decimal | None:
    if val is None or val == "":
        return None
    return Decimal(str(val))


def _s(val: Decimal | None) -> str | None:
    return None if val is None else f"{val.quantize(Q2)}"


def _sq(val: Decimal | None) -> str | None:
    if val is None:
        return None
    return f"{val.normalize():f}"


def _primary_header(invoices: list[dict]) -> dict:
    if not invoices:
        return {"invoice_number": None, "invoice_date": None, "supplier_name": None, "currency": None, "total": None}
    total_vals = [_d(i.get("total")) for i in invoices if _d(i.get("total")) is not None]
    total = sum(total_vals, Decimal("0")) if total_vals else None
    first = invoices[0]
    return {
        "invoice_number": first.get("invoice_number"),
        "invoice_date": first.get("invoice_date"),
        "supplier_name": first.get("supplier_name"),
        "currency": (first.get("currency") or "").upper() or None,
        "total": total,
    }


def _collect_lines(invoices: list[dict]) -> list[dict]:
    out = []
    for inv in invoices:
        for li in inv.get("line_items") or []:
            out.append({
                "description": (li.get("description") or "").strip(),
                "quantity": _d(li.get("quantity")),
                "unit_price": _d(li.get("unit_price")),
                "amount": _d(li.get("amount")),
            })
    return out


def _best_match(desc: str, candidates: list[dict], used: set[int]) -> int | None:
    target = desc.lower().strip()
    if not target:
        return None
    best_idx, best_score = None, 0
    for idx, cand in enumerate(candidates):
        if idx in used:
            continue
        score = fuzz.token_set_ratio(target, (cand.get("description") or "").lower().strip())
        if score > best_score:
            best_idx, best_score = idx, score
    return best_idx if best_idx is not None and best_score >= 70 else None


def _supplier_matches(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return True  # cannot prove mismatch if missing
    ka, kb = supplier_key(a), supplier_key(b)
    return ka == kb or fuzz.token_set_ratio(ka, kb) >= 88


def three_way_match(po_invoices: list[dict], receipt_invoices: list[dict], vendor_invoices: list[dict]) -> dict:
    tol = get_settings().amount_tolerance
    po_h = _primary_header(po_invoices)
    rec_h = _primary_header(receipt_invoices)
    inv_h = _primary_header(vendor_invoices)

    po_lines = _collect_lines(po_invoices)
    rec_lines = _collect_lines(receipt_invoices)
    inv_lines = _collect_lines(vendor_invoices)

    header_checks: list[dict] = []
    findings: list[dict] = []
    has_block = False
    has_variance = False

    # Header currency check
    currencies = [c for c in (po_h["currency"], rec_h["currency"], inv_h["currency"]) if c]
    currency = inv_h["currency"] or po_h["currency"] or rec_h["currency"]
    if len(set(currencies)) > 1:
        has_block = True
        msg = f"Currency mismatch: PO={po_h['currency'] or '—'}, Receipt={rec_h['currency'] or '—'}, Invoice={inv_h['currency'] or '—'}"
        header_checks.append({"field": "currency", "status": "blocked", "po": po_h["currency"], "receipt": rec_h["currency"], "invoice": inv_h["currency"]})
        findings.append({"severity": "blocked", "code": "CURRENCY_MISMATCH", "message": msg})
    elif currencies:
        header_checks.append({"field": "currency", "status": "match", "po": po_h["currency"], "receipt": rec_h["currency"], "invoice": inv_h["currency"]})

    # Header supplier check
    sup_ok = _supplier_matches(po_h["supplier_name"], inv_h["supplier_name"]) and _supplier_matches(po_h["supplier_name"], rec_h["supplier_name"])
    if not sup_ok:
        has_variance = True
        msg = f"Supplier name differs across documents: PO='{po_h['supplier_name'] or '—'}', Receipt='{rec_h['supplier_name'] or '—'}', Invoice='{inv_h['supplier_name'] or '—'}'"
        header_checks.append({"field": "supplier_name", "status": "variance", "po": po_h["supplier_name"], "receipt": rec_h["supplier_name"], "invoice": inv_h["supplier_name"]})
        findings.append({"severity": "variance", "code": "SUPPLIER_MISMATCH", "message": msg})
    elif any((po_h["supplier_name"], rec_h["supplier_name"], inv_h["supplier_name"])):
        header_checks.append({"field": "supplier_name", "status": "match", "po": po_h["supplier_name"], "receipt": rec_h["supplier_name"], "invoice": inv_h["supplier_name"]})

    # Header total check
    po_tot = po_h["total"]
    rec_tot = rec_h["total"]
    inv_tot = inv_h["total"]
    overbill_amt: Decimal | None = None
    if po_tot is not None and inv_tot is not None:
        diff = inv_tot - po_tot
        if diff > tol:
            has_block = True
            overbill_amt = diff
            findings.append({
                "severity": "blocked",
                "code": "TOTAL_OVERBILL",
                "message": f"Vendor invoice total ({_s(inv_tot)}) exceeds PO total ({_s(po_tot)}) by {_s(diff)}.",
            })
            header_checks.append({"field": "total", "status": "blocked", "po": _s(po_tot), "receipt": _s(rec_tot), "invoice": _s(inv_tot)})
        elif diff < -tol:
            has_variance = True
            overbill_amt = diff
            findings.append({
                "severity": "variance",
                "code": "TOTAL_UNDERBILL",
                "message": f"Vendor invoice total ({_s(inv_tot)}) is below PO total ({_s(po_tot)}) by {_s(abs(diff))}.",
            })
            header_checks.append({"field": "total", "status": "variance", "po": _s(po_tot), "receipt": _s(rec_tot), "invoice": _s(inv_tot)})
        else:
            overbill_amt = Decimal("0.00")
            header_checks.append({"field": "total", "status": "match", "po": _s(po_tot), "receipt": _s(rec_tot), "invoice": _s(inv_tot)})

    # Align line items starting from PO lines
    used_rec: set[int] = set()
    used_inv: set[int] = set()
    aligned: list[dict] = []

    def evaluate_row(po_li: dict | None, rec_li: dict | None, inv_li: dict | None) -> dict:
        nonlocal has_block, has_variance
        desc = (
            (po_li or {}).get("description")
            or (inv_li or {}).get("description")
            or (rec_li or {}).get("description")
            or "(no description)"
        )
        o_qty = po_li["quantity"] if po_li else None
        d_qty = rec_li["quantity"] if rec_li else None
        b_qty = inv_li["quantity"] if inv_li else None
        po_price = po_li["unit_price"] if po_li else None
        inv_price = inv_li["unit_price"] if inv_li else None
        po_amt = po_li["amount"] if po_li else None
        inv_amt = inv_li["amount"] if inv_li else None

        flags: list[str] = []
        row_status = "match"

        if po_li is None and inv_li is not None:
            flags.append("UNORDERED_ITEM")
            row_status = "blocked"
            has_block = True
            findings.append({"severity": "blocked", "code": "UNORDERED_ITEM", "message": f"Billed item '{desc}' does not appear on the PO."})
        elif po_li is not None and rec_li is None and inv_li is not None:
            flags.append("UNDELIVERED_ITEM")
            row_status = "blocked"
            has_block = True
            findings.append({"severity": "blocked", "code": "UNDELIVERED_ITEM", "message": f"Billed item '{desc}' is missing from the delivery receipt."})
        elif po_li is not None and rec_li is None and inv_li is None:
            flags.append("MISSING_LINE")
            row_status = "variance"
            has_variance = True

        # Quantity checks
        qty_var: Decimal | None = None
        if d_qty is not None and b_qty is not None:
            qty_var = b_qty - d_qty
            if b_qty > d_qty + tol:
                flags.append("OVERBILLED_QTY")
                row_status = "blocked"
                has_block = True
                findings.append({
                    "severity": "blocked",
                    "code": "OVERBILLED_QTY",
                    "message": f"'{desc}': billed qty ({_sq(b_qty)}) exceeds delivered qty ({_sq(d_qty)}).",
                })
        elif o_qty is not None and b_qty is not None:
            qty_var = b_qty - o_qty
            if b_qty > o_qty + tol:
                flags.append("OVERBILLED_QTY")
                row_status = "blocked"
                has_block = True
                findings.append({
                    "severity": "blocked",
                    "code": "OVERBILLED_QTY",
                    "message": f"'{desc}': billed qty ({_sq(b_qty)}) exceeds PO ordered qty ({_sq(o_qty)}).",
                })

        if o_qty is not None and d_qty is not None and d_qty < o_qty - tol:
            flags.append("SHORT_DELIVERY")
            if row_status == "match":
                row_status = "variance"
            has_variance = True
            findings.append({
                "severity": "variance",
                "code": "SHORT_DELIVERY",
                "message": f"'{desc}': only {_sq(d_qty)} delivered out of {_sq(o_qty)} ordered.",
            })

        # Unit price check
        price_var: Decimal | None = None
        if po_price is not None and inv_price is not None:
            price_var = inv_price - po_price
            if inv_price > po_price + tol:
                flags.append("PRICE_VARIANCE")
                row_status = "blocked"
                has_block = True
                findings.append({
                    "severity": "blocked",
                    "code": "PRICE_VARIANCE",
                    "message": f"'{desc}': billed unit price ({_s(inv_price)}) is higher than PO price ({_s(po_price)}).",
                })
            elif inv_price < po_price - tol:
                flags.append("PRICE_VARIANCE")
                if row_status == "match":
                    row_status = "variance"
                has_variance = True

        return {
            "description": desc,
            "ordered_qty": _sq(o_qty),
            "delivered_qty": _sq(d_qty),
            "billed_qty": _sq(b_qty),
            "po_unit_price": _s(po_price),
            "billed_unit_price": _s(inv_price),
            "po_amount": _s(po_amt),
            "billed_amount": _s(inv_amt),
            "qty_variance": _sq(qty_var),
            "price_variance": _s(price_var),
            "status": row_status,
            "flags": flags,
        }

    for po_li in po_lines:
        ri_idx = _best_match(po_li["description"], rec_lines, used_rec)
        if ri_idx is not None:
            used_rec.add(ri_idx)
        ii_idx = _best_match(po_li["description"], inv_lines, used_inv)
        if ii_idx is not None:
            used_inv.add(ii_idx)
        aligned.append(evaluate_row(po_li, rec_lines[ri_idx] if ri_idx is not None else None, inv_lines[ii_idx] if ii_idx is not None else None))

    # Remaining invoice items not on PO
    for i_idx, inv_li in enumerate(inv_lines):
        if i_idx in used_inv:
            continue
        ri_idx = _best_match(inv_li["description"], rec_lines, used_rec)
        if ri_idx is not None:
            used_rec.add(ri_idx)
        aligned.append(evaluate_row(None, rec_lines[ri_idx] if ri_idx is not None else None, inv_li))

    # Remaining receipt items not on PO or invoice
    for r_idx, rec_li in enumerate(rec_lines):
        if r_idx in used_rec:
            continue
        aligned.append(evaluate_row(None, rec_li, None))

    if has_block:
        status = "blocked"
        verdict = "Payment blocked — discrepancy or overbilling detected."
    elif has_variance:
        status = "variance"
        verdict = "Review variance — minor differences or short delivery found."
    else:
        status = "approved"
        verdict = "Approved to pay — PO, delivery receipt, and invoice all agree."

    matched_lines = sum(1 for r in aligned if r["status"] == "match")
    blocked_lines = sum(1 for r in aligned if r["status"] == "blocked")
    variance_lines = sum(1 for r in aligned if r["status"] == "variance")

    summary = {
        "po_total": _s(po_tot),
        "receipt_total": _s(rec_tot),
        "invoice_total": _s(inv_tot),
        "overbill_amount": _s(overbill_amt),
        "currency": currency,
        "matched_lines": matched_lines,
        "blocked_lines": blocked_lines,
        "variance_lines": variance_lines,
        "total_lines": len(aligned),
    }

    return {
        "status": status,
        "verdict_message": verdict,
        "summary": summary,
        "header_checks": header_checks,
        "findings": findings,
        "line_items": aligned,
    }
