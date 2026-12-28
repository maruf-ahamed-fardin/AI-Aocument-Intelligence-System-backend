"""Ask DocDesk AI Financial Copilot: hybrid SQL exact aggregates + vector/keyword RAG with grounded citations."""
import logging
import re
from decimal import Decimal

from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.models import Document, Invoice, LineItem
from app.pipeline import llm as llm_mod
from app.services.analytics import compute_analytics
from app.services.search import Filters, search

log = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You are Ask DocDesk, a precise financial Accounts Payable assistant. "
    "Answer the user's question strictly using ONLY the provided [EXACT SQL SUMMARY], "
    "[MATCHED INVOICES], and [DOCUMENT EXCERPTS]. "
    "Never invent numbers, invoice IDs, or suppliers, and never sum amounts across different currencies. "
    "Use exact pre-computed totals from [EXACT SQL SUMMARY] whenever possible. "
    "Keep the answer concise, direct, and easy to scan (short paragraphs or bullet points). "
    "In `cited_document_ids`, include ONLY document_id values that actually appear in the provided context "
    "and support your answer. "
    "If the uploaded documents do not contain the requested info, say so plainly. "
    "Provide 2-3 short, useful `follow_up_questions` relevant to the workspace."
)

STARTER_FOLLOW_UPS = [
    "Summarize invoices needing review",
    "Who are my top suppliers by spend?",
    "Are there any validation mismatches?",
]


class _CopilotLLMResponse(BaseModel):
    answer: str
    cited_document_ids: list[str]
    follow_up_questions: list[str]


def _tokens(question: str) -> list[str]:
    stop = {"the", "and", "for", "with", "from", "what", "how", "many", "much", "total", "show", "list",
            "all", "any", "are", "was", "were", "have", "has", "about", "invoices", "invoice", "spend"}
    return [t for t in re.findall(r"[a-zA-Z0-9\-]+", question.lower()) if len(t) >= 3 and t not in stop][:8]


def _fmt_money(v: Decimal | None, cur: str | None) -> str:
    if v is None:
        return "—"
    return f"{cur + ' ' if cur else ''}{Decimal(str(v)).quantize(Decimal('0.01'))}"


def _build_fallback_answer(question: str, analytics: dict, matched_invoices: list[tuple[Invoice, Document]]) -> str:
    lines: list[str] = []
    totals = analytics["totals_by_currency"]
    if totals:
        summary_str = ", ".join(
            f"{t['currency']} {t['total']} ({t['invoice_count']} invoice{'s' if t['invoice_count'] != 1 else ''})"
            for t in totals
        )
        lines.append(f"**Workspace totals (exact SQL):** {summary_str}.")
    else:
        lines.append(f"Your workspace has {analytics['document_count']} document(s), with no extracted invoice totals yet.")

    lines.append(
        f"**Status breakdown:** {analytics['ok_count']} checks passed, "
        f"{analytics['approved_count']} approved, "
        f"{analytics['needs_review_count']} waiting for review "
        f"(auto-pass rate {analytics['auto_pass_rate']}%)."
    )

    q_low = question.lower()
    if any(k in q_low for k in ("supplier", "vendor", "top", "who")) and analytics["top_suppliers"]:
        top_lines = [
            f"- **{s['supplier_name']}**: {s['currency']} {s['total']} ({s['invoice_count']} inv, {s['share_pct']}%)"
            for s in analytics["top_suppliers"][:5]
        ]
        lines.append("**Top suppliers:**\n" + "\n".join(top_lines))
    elif any(k in q_low for k in ("issue", "error", "mismatch", "review", "problem", "flag")) and analytics["issues_by_code"]:
        iss_lines = [
            f"- `{i['code']}` ({i['severity']}): {i['count']}"
            for i in analytics["issues_by_code"][:5]
        ]
        lines.append("**Validation issues found:**\n" + "\n".join(iss_lines))

    if matched_invoices:
        inv_lines = [
            f"- **{inv.invoice_number or doc.filename}** — {inv.supplier_name or 'Unknown'} · "
            f"{_fmt_money(inv.total, inv.currency)} ({inv.status})"
            for inv, doc in matched_invoices[:6]
        ]
        lines.append("**Matching documents:**\n" + "\n".join(inv_lines))

    lines.append("_Tip: Click any source citation below to inspect the original document._")
    return "\n\n".join(lines)


def ask_copilot(
    db: Session,
    question: str,
    history: list[dict] | None = None,
    currency: str | None = None,
) -> dict:
    total_docs = db.scalar(select(func.count()).select_from(Document)) or 0
    if total_docs == 0:
        return {
            "answer": (
                "Your DocDesk workspace doesn't have any documents yet. Upload PDFs, scans, or spreadsheets "
                "from the Documents page (or create one in Invoice Studio), then ask me about totals, "
                "suppliers, line items, or validation issues."
            ),
            "mode": "fallback",
            "citations": [],
            "summary_metrics": [{"label": "Documents", "value": "0"}],
            "follow_ups": STARTER_FOLLOW_UPS,
        }

    # Layer 1: Exact SQL aggregates
    analytics = compute_analytics(db, currency=currency)
    toks = _tokens(question)
    inv_stmt = (
        select(Invoice, Document)
        .join(Document, Document.id == Invoice.document_id)
        .options(selectinload(Invoice.line_items), selectinload(Invoice.issues))
    )
    if currency and currency.strip():
        inv_stmt = inv_stmt.where(Invoice.currency == currency.strip().upper())

    matched_rows: list[tuple[Invoice, Document]] = []
    if toks:
        clauses = []
        for t in toks:
            like = f"%{t}%"
            clauses.extend([
                Invoice.invoice_number.ilike(like),
                Invoice.supplier_name.ilike(like),
                Invoice.customer_name.ilike(like),
                Document.filename.ilike(like),
            ])
        matched_rows = list(
            db.execute(inv_stmt.where(or_(*clauses)).order_by(Invoice.invoice_date.desc()).limit(15)).all()
        )
        # Also match line item descriptions if fewer than 10 header matches.
        if len(matched_rows) < 10:
            seen_inv = {i.id for i, _ in matched_rows}
            li_clauses = [LineItem.description.ilike(f"%{t}%") for t in toks]
            li_inv_ids = list(db.scalars(select(LineItem.invoice_id).where(or_(*li_clauses)).distinct().limit(10)).all())
            extra_ids = [iid for iid in li_inv_ids if iid not in seen_inv]
            if extra_ids:
                extra_rows = db.execute(
                    inv_stmt.where(Invoice.id.in_(extra_ids)).order_by(Invoice.invoice_date.desc())
                ).all()
                matched_rows.extend(extra_rows)

    # Ensure recent/needs-review context is included even for broad questions like "summarize everything".
    seen_ids = {i.id for i, _ in matched_rows}
    if len(matched_rows) < 20:
        recent_rows = db.execute(
            inv_stmt.order_by(Invoice.invoice_date.desc(), Invoice.created_at.desc()).limit(25)
        ).all()
        for inv, doc in recent_rows:
            if inv.id not in seen_ids:
                matched_rows.append((inv, doc))
                seen_ids.add(inv.id)
            if len(matched_rows) >= 25:
                break

    # Layer 2: Hybrid vector + keyword chunk retrieval
    rag_hits, _, _ = search(db, question, "hybrid", Filters(currency=currency), limit=8, offset=0)

    # Build grounded citation pool keyed by document_id
    citation_pool: dict[str, dict] = {}
    for hit in rag_hits:
        doc_id = hit["document_id"]
        if doc_id not in citation_pool:
            citation_pool[doc_id] = {
                "document_id": doc_id,
                "filename": hit["filename"],
                "invoice_id": hit["invoice_id"],
                "invoice_number": hit["invoice_number"],
                "supplier_name": hit["supplier_name"],
                "total": hit["total"],
                "currency": hit["currency"],
                "page_number": hit["page_number"],
                "snippet": hit["snippet"],
            }
    for inv, doc in matched_rows:
        if doc.id not in citation_pool:
            citation_pool[doc.id] = {
                "document_id": doc.id,
                "filename": doc.filename,
                "invoice_id": inv.id,
                "invoice_number": inv.invoice_number,
                "supplier_name": inv.supplier_name,
                "total": f"{inv.total.quantize(Decimal('0.01'))}" if inv.total is not None else None,
                "currency": inv.currency,
                "page_number": inv.page_start,
                "snippet": f"{inv.supplier_name or 'Unknown'} · {inv.invoice_date or 'No date'} · {inv.status}",
            }

    # Build concise summary metric pills
    summary_metrics = [
        {"label": "Invoices", "value": str(analytics["invoice_count"])},
        {"label": "Needs review", "value": str(analytics["needs_review_count"])},
    ]
    for cur_t in analytics["totals_by_currency"][:2]:
        summary_metrics.append({"label": f"Total ({cur_t['currency']})", "value": f"{cur_t['currency']} {cur_t['total']}"})

    # Layer 3: Gemini synthesis with strict citation filtering + deterministic fallback
    llm_client = llm_mod.get_llm()
    if llm_client is not None:
        sql_lines = [
            f"Documents: {analytics['document_count']}, Invoices: {analytics['invoice_count']}, "
            f"OK: {analytics['ok_count']}, Approved: {analytics['approved_count']}, "
            f"Needs review: {analytics['needs_review_count']}, Auto-pass rate: {analytics['auto_pass_rate']}%",
            "Totals by currency: " + (
                "; ".join(f"{t['currency']} {t['total']} (subtotal {t['subtotal']}, tax {t['tax']}, {t['invoice_count']} inv)"
                          for t in analytics["totals_by_currency"]) or "None"
            ),
            "Top suppliers: " + (
                "; ".join(f"{s['supplier_name']}={s['currency']} {s['total']} ({s['invoice_count']} inv)"
                          for s in analytics["top_suppliers"][:8]) or "None"
            ),
            "Issues by code: " + (
                "; ".join(f"{i['code']}({i['severity']})={i['count']}" for i in analytics["issues_by_code"][:10]) or "None"
            ),
        ]
        inv_context = []
        for inv, doc in matched_rows[:20]:
            items_txt = ", ".join(
                f"{li.description or 'item'} (qty={li.quantity}, price={li.unit_price}, amt={li.amount})"
                for li in inv.line_items[:5]
            )
            iss_txt = ", ".join(f"{iss.code}: {iss.message}" for iss in inv.issues[:3])
            inv_context.append(
                f"- doc_id={doc.id} | file={doc.filename} | role={doc.doc_role} | "
                f"inv#={inv.invoice_number} | date={inv.invoice_date} | supplier={inv.supplier_name} | "
                f"customer={inv.customer_name} | total={_fmt_money(inv.total, inv.currency)} | status={inv.status}"
                + (f" | items=[{items_txt}]" if items_txt else "")
                + (f" | issues=[{iss_txt}]" if iss_txt else "")
            )
        excerpt_context = [
            f"- doc_id={h['document_id']} | file={h['filename']} | p.{h['page_number']}: {(h['snippet'] or '').replace('<mark>', '').replace('</mark>', '')}"
            for h in rag_hits if h.get("snippet")
        ]
        hist_text = ""
        if history:
            recent_hist = history[-6:]
            hist_text = "\n".join(f"{t.get('role', 'user').upper()}: {t.get('content', '')[:500]}" for t in recent_hist)

        prompt_body = (
            "[EXACT SQL SUMMARY]\n" + "\n".join(sql_lines) + "\n\n"
            "[MATCHED INVOICES]\n" + ("\n".join(inv_context) or "None") + "\n\n"
            "[DOCUMENT EXCERPTS]\n" + ("\n".join(excerpt_context) or "None") + "\n\n"
            + (f"[CONVERSATION HISTORY]\n{hist_text}\n\n" if hist_text else "")
            + f"[USER QUESTION]\n{question}"
        )
        try:
            raw = llm_client.generate_json(SYSTEM_PROMPT, prompt_body, _CopilotLLMResponse, use_cache=False)
            answer = str(raw.get("answer") or "").strip()
            cited_ids = [
                str(did) for did in (raw.get("cited_document_ids") or [])
                if str(did) in citation_pool
            ]
            # Preserve uniqueness while keeping order.
            seen_c: set[str] = set()
            citations = []
            for did in cited_ids:
                if did not in seen_c:
                    citations.append(citation_pool[did])
                    seen_c.add(did)
            if not citations and matched_rows:
                for inv, doc in matched_rows[:3]:
                    if doc.id in citation_pool and doc.id not in seen_c:
                        citations.append(citation_pool[doc.id])
                        seen_c.add(doc.id)
            follow_ups = [str(q).strip() for q in (raw.get("follow_up_questions") or []) if str(q).strip()][:3]
            if answer:
                return {
                    "answer": answer,
                    "mode": "gemini",
                    "citations": citations[:6],
                    "summary_metrics": summary_metrics,
                    "follow_ups": follow_ups or STARTER_FOLLOW_UPS,
                }
        except Exception as exc:
            log.warning("Copilot Gemini call failed, using deterministic SQL fallback: %s", exc)

    # Deterministic SQL + RAG fallback (no hallucinations, always accurate)
    fallback_citations = list(citation_pool.values())[:5]
    return {
        "answer": _build_fallback_answer(question, analytics, matched_rows),
        "mode": "fallback",
        "citations": fallback_citations,
        "summary_metrics": summary_metrics,
        "follow_ups": STARTER_FOLLOW_UPS,
    }
