"""REST API routes."""
import hashlib
import re
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse, Response
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.db import get_db
from app.models import (
    CrossVerification, DocStatus, Document, Invoice, InvoiceStatus, Page,
    SavedCatalogItem, SavedInvoiceTemplate, SavedParty, ThreeWayMatch, ValidationIssue,
)
from app.pipeline.crossverify import cross_verify
from app.pipeline.detect import detect_file_kind
from app.pipeline.errors import PipelineError, QuotaExceededError, TransientError
from app.pipeline.threeway import three_way_match
from app.schemas import (
    AIDesignIn, AIDesignOut, AnalyticsOut, ChatRequestIn, ChatResponseOut, CreateInvoiceIn,
    CrossVerifyIn, CrossVerifyOut, DocumentDetail, DocumentList, DocumentOut, DocumentRolePatch,
    InvoiceCorrection, InvoiceOut, PageOut, ResultsOut, SavedCatalogItemIn, SavedCatalogItemOut,
    SavedPartyIn, SavedPartyOut, SavedTemplateIn, SavedTemplateOut, SavedTemplatePatch,
    SearchResponse, StatsOut, ThreeWayMatchIn, ThreeWayMatchOut, UploadResult,
)
from app.security import require_api_key
from app.services import processing
from app.services.analytics import compute_analytics, export_invoices
from app.services.copilot import ask_copilot
from app.services.invoice_designer import generate_ai_invoice_design
from app.services.invoice_pdf import render_invoice_pdf
from app.services.review import apply_correction
from app.services.search import Filters, search
from app.storage import LocalStorage, get_storage

router = APIRouter(prefix="/api", dependencies=[Depends(require_api_key)])
CHUNK = 1024 * 1024


def enqueue(doc_id: str, background: BackgroundTasks) -> None:
    if get_settings().celery_eager:
        background.add_task(processing.process_document_inline, doc_id)
    else:
        from app.worker import process_document_task

        process_document_task.delay(doc_id)


def _safe_name(name: str) -> str:
    name = Path(name or "upload").name
    return re.sub(r"[^\w.\- ()]", "_", name)[:255] or "upload"


def _doc_out(db: Session, doc: Document, detail: bool = False) -> DocumentOut:
    inv_count = db.scalar(select(func.count()).select_from(Invoice).where(Invoice.document_id == doc.id)) or 0
    issue_count = db.scalar(select(func.count()).select_from(ValidationIssue).join(Invoice)
                            .where(Invoice.document_id == doc.id)) or 0
    cls = DocumentDetail if detail else DocumentOut
    out = cls.model_validate(doc)
    out.invoice_count, out.issue_count = inv_count, issue_count
    return out


def _get_doc(db: Session, doc_id: str) -> Document:
    doc = db.get(Document, doc_id)
    if doc is None:
        raise HTTPException(404, "Document not found")
    return doc


# ---------------- documents ----------------
@router.post("/documents", response_model=list[UploadResult], status_code=status.HTTP_202_ACCEPTED,
             summary="Upload one or more documents for processing")
async def upload_documents(background: BackgroundTasks, files: list[UploadFile] = File(...),
                           db: Session = Depends(get_db)):
    s = get_settings()
    if len(files) > s.max_files_per_upload:
        raise HTTPException(413, f"At most {s.max_files_per_upload} files per upload")
    limit = s.max_upload_mb * 1024 * 1024
    results: list[UploadResult] = []
    queued: list[str] = []
    for f in files:
        name = _safe_name(f.filename or "upload")
        buf = bytearray()
        too_big = False
        while chunk := await f.read(CHUNK):
            buf.extend(chunk)
            if len(buf) > limit:
                too_big = True
                break
        if too_big:
            results.append(UploadResult(filename=name, accepted=False, error=f"File exceeds {s.max_upload_mb} MB"))
            continue
        data = bytes(buf)
        try:
            kind = detect_file_kind(data, name)
        except PipelineError as exc:
            results.append(UploadResult(filename=name, accepted=False, error=str(exc)))
            continue
        sha = hashlib.sha256(data).hexdigest()
        dup = db.scalar(select(Document.id).where(Document.sha256 == sha).order_by(Document.created_at).limit(1))
        doc = Document(filename=name, stored_path="", file_type=kind.file_type, mime_type=kind.mime_type,
                       size_bytes=len(data), sha256=sha, duplicate_of_id=dup)
        db.add(doc)
        db.flush()
        storage = get_storage()
        doc.stored_path = storage.save(f"{doc.id}{kind.extension}", data)
        processing.log_event(db, doc.id, "upload", "succeeded",
                             f"{kind.file_type}, {len(data)} bytes" + (f"; duplicate of {dup}" if dup else ""))
        results.append(UploadResult(filename=name, accepted=True, document_id=doc.id, file_type=kind.file_type,
                                    duplicate_of_id=dup))
        queued.append(doc.id)
    db.commit()
    for doc_id in queued:
        enqueue(doc_id, background)
    if not queued:
        raise HTTPException(400, detail=[r.model_dump() for r in results])
    return results


@router.get("/documents", response_model=DocumentList, summary="List documents with filters")
def list_documents(status_: str | None = Query(None, alias="status"), file_type: str | None = None,
                   q: str | None = Query(None, description="filename contains"),
                   limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0),
                   db: Session = Depends(get_db)):
    stmt = select(Document)
    if status_:
        stmt = stmt.where(Document.status == status_)
    if file_type:
        stmt = stmt.where(Document.file_type == file_type)
    if q:
        stmt = stmt.where(Document.filename.ilike(f"%{q}%"))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    docs = db.scalars(stmt.order_by(Document.created_at.desc()).limit(limit).offset(offset)).all()
    return DocumentList(items=[_doc_out(db, d) for d in docs], total=total)


@router.get("/documents/{doc_id}", response_model=DocumentDetail, summary="Processing status and history")
def get_document(doc_id: str, db: Session = Depends(get_db)):
    return _doc_out(db, _get_doc(db, doc_id), detail=True)


@router.patch("/documents/{doc_id}/role", response_model=DocumentOut,
              summary="Tag a document role (invoice, purchase_order, or receipt)")
def set_document_role(doc_id: str, body: DocumentRolePatch, db: Session = Depends(get_db)):
    doc = _get_doc(db, doc_id)
    doc.doc_role = body.doc_role
    db.commit()
    db.refresh(doc)
    return _doc_out(db, doc)


@router.get("/documents/{doc_id}/results", response_model=ResultsOut, summary="Extracted invoices")
def get_results(doc_id: str, db: Session = Depends(get_db)):
    doc = _get_doc(db, doc_id)
    invoices = db.scalars(select(Invoice).where(Invoice.document_id == doc_id)
                          .options(selectinload(Invoice.line_items), selectinload(Invoice.issues),
                                   selectinload(Invoice.corrections))
                          .order_by(Invoice.invoice_index)).all()
    return ResultsOut(document=_doc_out(db, doc), invoices=[InvoiceOut.model_validate(i) for i in invoices])


@router.get("/documents/{doc_id}/pages", response_model=list[PageOut], summary="Extracted text per page/sheet")
def get_pages(doc_id: str, db: Session = Depends(get_db)):
    _get_doc(db, doc_id)
    return db.scalars(select(Page).where(Page.document_id == doc_id).order_by(Page.page_number)).all()


@router.get("/documents/{doc_id}/file", summary="Download the original file")
def get_file(doc_id: str, db: Session = Depends(get_db)):
    doc = _get_doc(db, doc_id)
    storage = get_storage()
    if not storage.exists(doc.stored_path):
        raise HTTPException(404, "File missing from storage")
    if isinstance(storage, LocalStorage):
        return FileResponse(
            Path(doc.stored_path),
            media_type=doc.mime_type,
            filename=doc.filename,
            content_disposition_type="inline",
        )
    data = storage.read_bytes(doc.stored_path)
    safe_filename = doc.filename.replace('"', "_")
    return Response(
        content=data,
        media_type=doc.mime_type,
        headers={"Content-Disposition": f'inline; filename="{safe_filename}"'},
    )


@router.post("/documents/{doc_id}/reprocess", response_model=DocumentOut, status_code=202,
             summary="Re-run processing (e.g. after a failure)")
def reprocess(doc_id: str, background: BackgroundTasks, db: Session = Depends(get_db)):
    doc = _get_doc(db, doc_id)
    if doc.status in (DocStatus.queued.value, DocStatus.processing.value) and doc.progress < 100:
        raise HTTPException(409, "Document is already being processed")
    processing.reset_document(db, doc)
    processing.log_event(db, doc.id, "reprocess", "info", "Reprocessing requested")
    db.commit()
    enqueue(doc.id, background)
    return _doc_out(db, doc)


@router.post("/jobs/reprocess-failed", response_model=list[str], status_code=202,
             summary="Re-queue every failed document")
def reprocess_failed(background: BackgroundTasks, db: Session = Depends(get_db)):
    docs = db.scalars(select(Document).where(Document.status == DocStatus.failed.value)).all()
    for doc in docs:
        processing.reset_document(db, doc)
        processing.log_event(db, doc.id, "reprocess", "info", "Bulk reprocess of failed jobs")
    db.commit()
    for doc in docs:
        enqueue(doc.id, background)
    return [d.id for d in docs]


# ---------------- invoices ----------------
@router.post("/invoices/generate", summary="Generate a PDF invoice (download or save to documents)")
def generate_invoice(body: CreateInvoiceIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    pdf_bytes = render_invoice_pdf(body)
    base = _safe_name(body.invoice_number)
    filename = base if base.lower().endswith(".pdf") else f"{base}.pdf"
    if not body.save_to_documents:
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    sha = hashlib.sha256(pdf_bytes).hexdigest()
    dup = db.scalar(select(Document.id).where(Document.sha256 == sha).order_by(Document.created_at).limit(1))
    doc = Document(
        filename=filename,
        stored_path="",
        file_type="pdf",
        mime_type="application/pdf",
        size_bytes=len(pdf_bytes),
        sha256=sha,
        duplicate_of_id=dup,
    )
    db.add(doc)
    db.flush()
    doc.stored_path = get_storage().save(f"{doc.id}.pdf", pdf_bytes)
    processing.log_event(
        db,
        doc.id,
        "upload",
        "succeeded",
        f"generated pdf, {len(pdf_bytes)} bytes" + (f"; duplicate of {dup}" if dup else ""),
    )
    db.commit()
    enqueue(doc.id, background)
    return UploadResult(
        filename=filename,
        accepted=True,
        document_id=doc.id,
        file_type="pdf",
        duplicate_of_id=dup,
    )


@router.get("/invoice-templates", response_model=list[SavedTemplateOut], summary="List saved custom invoice designs")
def list_saved_templates(db: Session = Depends(get_db)):
    rows = db.scalars(
        select(SavedInvoiceTemplate).order_by(
            SavedInvoiceTemplate.is_default.desc(),
            SavedInvoiceTemplate.updated_at.desc(),
        )
    ).all()
    return [SavedTemplateOut.model_validate(r) for r in rows]


@router.post("/invoice-templates", response_model=SavedTemplateOut, status_code=201,
             summary="Save a custom invoice design")
def create_saved_template(body: SavedTemplateIn, db: Session = Depends(get_db)):
    if body.is_default:
        db.execute(update(SavedInvoiceTemplate).values(is_default=False))
    tpl = SavedInvoiceTemplate(
        name=body.name.strip(),
        mode=body.mode,
        design_config=body.design_config,
        custom_html=body.custom_html,
        is_default=body.is_default,
    )
    db.add(tpl)
    db.commit()
    db.refresh(tpl)
    return SavedTemplateOut.model_validate(tpl)


@router.patch("/invoice-templates/{template_id}", response_model=SavedTemplateOut,
              summary="Update or set default for a saved custom invoice design")
def update_saved_template(template_id: str, body: SavedTemplatePatch, db: Session = Depends(get_db)):
    tpl = db.get(SavedInvoiceTemplate, template_id)
    if tpl is None:
        raise HTTPException(404, "Saved template not found")
    if body.is_default is True:
        db.execute(
            update(SavedInvoiceTemplate)
            .where(SavedInvoiceTemplate.id != template_id)
            .values(is_default=False)
        )
    if body.name is not None:
        tpl.name = body.name.strip()
    if body.mode is not None:
        tpl.mode = body.mode
    if body.design_config is not None:
        tpl.design_config = body.design_config
    if body.custom_html is not None:
        tpl.custom_html = body.custom_html
    if body.is_default is not None:
        tpl.is_default = body.is_default
    db.commit()
    db.refresh(tpl)
    return SavedTemplateOut.model_validate(tpl)


@router.delete("/invoice-templates/{template_id}", summary="Delete a saved custom invoice design")
def delete_saved_template(template_id: str, db: Session = Depends(get_db)):
    tpl = db.get(SavedInvoiceTemplate, template_id)
    if tpl is None:
        raise HTTPException(404, "Saved template not found")
    db.delete(tpl)
    db.commit()
    return {"deleted": template_id}


@router.get("/invoices/export", summary="Export filtered invoices as CSV or styled multi-sheet Excel (.xlsx)")
def export_invoices_route(
    format_: str = Query("xlsx", alias="format", pattern="^(csv|xlsx)$"),
    supplier: str | None = None,
    customer: str | None = None,
    status_: str | None = Query(None, alias="status"),
    currency: str | None = None,
    file_type: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    min_total: Decimal | None = None,
    max_total: Decimal | None = None,
    db: Session = Depends(get_db),
):
    filters = Filters(
        supplier=supplier, customer=customer, status=status_, currency=currency,
        file_type=file_type, date_from=date_from, date_to=date_to,
        min_total=min_total, max_total=max_total,
    )
    payload, media_type, filename = export_invoices(db, format_, filters)
    return Response(
        content=payload,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/invoices/{invoice_id}", response_model=InvoiceOut)
def get_invoice(invoice_id: str, db: Session = Depends(get_db)):
    inv = db.get(Invoice, invoice_id)
    if inv is None:
        raise HTTPException(404, "Invoice not found")
    return inv


@router.patch("/invoices/{invoice_id}", response_model=InvoiceOut, summary="Manual correction / approval")
def correct_invoice(invoice_id: str, body: InvoiceCorrection, db: Session = Depends(get_db)):
    inv = db.get(Invoice, invoice_id)
    if inv is None:
        raise HTTPException(404, "Invoice not found")
    apply_correction(db, inv, body)
    db.commit()
    db.refresh(inv)
    return inv


# ---------------- search ----------------
@router.get("/search", response_model=SearchResponse, summary="Keyword, semantic or hybrid search")
def search_documents(q: str | None = None, mode: str = Query("hybrid", pattern="^(keyword|semantic|hybrid)$"),
                     supplier: str | None = None, customer: str | None = None, status_: str | None = Query(
                         None, alias="status"), currency: str | None = None, file_type: str | None = None,
                     date_from: str | None = None, date_to: str | None = None,
                     min_total: Decimal | None = None, max_total: Decimal | None = None,
                     limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
                     db: Session = Depends(get_db)):
    filters = Filters(supplier=supplier, customer=customer, status=status_, currency=currency, file_type=file_type,
                      date_from=date_from, date_to=date_to, min_total=min_total, max_total=max_total)
    hits, total, model = search(db, q, mode, filters, limit, offset)
    return SearchResponse(query=q, mode=mode, embedding_model=model, total=total, items=hits)


# ---------------- cross verification ----------------
def _invoice_dicts(db: Session, doc_id: str) -> list[dict]:
    invs = db.scalars(select(Invoice).where(Invoice.document_id == doc_id)
                      .options(selectinload(Invoice.line_items))).all()
    return [{"id": i.id, "invoice_number": i.invoice_number, "invoice_date": i.invoice_date,
             "supplier_name": i.supplier_name, "customer_name": i.customer_name, "subtotal": i.subtotal,
             "tax": i.tax, "total": i.total, "currency": i.currency,
             "line_items": [{"description": li.description, "quantity": li.quantity, "unit_price": li.unit_price,
                             "amount": li.amount} for li in i.line_items]} for i in invs]


@router.post("/cross-verify", response_model=CrossVerifyOut, summary="Compare two processed documents")
def cross_verify_documents(body: CrossVerifyIn, db: Session = Depends(get_db)):
    left, right = _get_doc(db, body.left_document_id), _get_doc(db, body.right_document_id)
    for d in (left, right):
        if d.status not in (DocStatus.completed.value, DocStatus.needs_review.value):
            raise HTTPException(409, f"Document {d.filename} is not processed yet (status {d.status})")
    result = cross_verify(_invoice_dicts(db, left.id), _invoice_dicts(db, right.id))
    cv = CrossVerification(left_document_id=left.id, right_document_id=right.id, status=result["status"],
                           summary=result["summary"], result=result)
    db.add(cv)
    db.commit()
    return CrossVerifyOut.model_validate(cv, from_attributes=True)


@router.get("/cross-verify", response_model=list[CrossVerifyOut], summary="Previous cross-verifications")
def list_cross_verifications(limit: int = Query(20, ge=1, le=100), db: Session = Depends(get_db)):
    rows = db.scalars(select(CrossVerification).order_by(CrossVerification.created_at.desc()).limit(limit)).all()
    return [CrossVerifyOut.model_validate(r, from_attributes=True) for r in rows]


# ---------------- stats ----------------
@router.get("/stats", response_model=StatsOut)
def stats(db: Session = Depends(get_db)):
    by_status = dict(db.execute(select(Document.status, func.count()).group_by(Document.status)).all())
    by_type = dict(db.execute(select(Document.file_type, func.count()).group_by(Document.file_type)).all())
    return StatsOut(
        documents=sum(by_status.values()), by_status=by_status, by_type=by_type,
        invoices=db.scalar(select(func.count()).select_from(Invoice)) or 0,
        invoices_needing_review=db.scalar(select(func.count()).select_from(Invoice)
                                          .where(Invoice.status == InvoiceStatus.needs_review.value)) or 0,
        open_issues=db.scalar(select(func.count()).select_from(ValidationIssue).join(Invoice)
                              .where(Invoice.status == InvoiceStatus.needs_review.value)) or 0,
        avg_processing_ms=db.scalar(select(func.avg(Document.processing_ms))
                                    .where(Document.processing_ms.is_not(None))),
    )


# ---------------- analytics ----------------
@router.get("/analytics", response_model=AnalyticsOut, summary="Spend analytics and validation health metrics")
def get_analytics(
    date_from: str | None = None,
    date_to: str | None = None,
    currency: str | None = None,
    db: Session = Depends(get_db),
):
    return AnalyticsOut.model_validate(compute_analytics(db, date_from=date_from, date_to=date_to, currency=currency))


# ---------------- ask docdesk copilot ----------------
@router.post("/chat", response_model=ChatResponseOut, summary="Ask DocDesk AI financial copilot with citations")
def chat_copilot(body: ChatRequestIn, db: Session = Depends(get_db)):
    history = [{"role": t.role, "content": t.content} for t in body.history]
    result = ask_copilot(db, body.question, history=history, currency=body.currency)
    return ChatResponseOut.model_validate(result)


# ---------------- 3-way matching ----------------
@router.post("/three-way-match", response_model=ThreeWayMatchOut,
             summary="Run 3-way AP match: Purchase Order vs Delivery Receipt vs Vendor Invoice")
def run_three_way_match(body: ThreeWayMatchIn, db: Session = Depends(get_db)):
    po_doc = _get_doc(db, body.po_document_id)
    rec_doc = _get_doc(db, body.receipt_document_id)
    inv_doc = _get_doc(db, body.invoice_document_id)
    for d in (po_doc, rec_doc, inv_doc):
        if d.status not in (DocStatus.completed.value, DocStatus.needs_review.value):
            raise HTTPException(409, f"Document {d.filename} is not processed yet (status {d.status})")
    result = three_way_match(
        _invoice_dicts(db, po_doc.id),
        _invoice_dicts(db, rec_doc.id),
        _invoice_dicts(db, inv_doc.id),
    )
    twm = ThreeWayMatch(
        po_document_id=po_doc.id,
        receipt_document_id=rec_doc.id,
        invoice_document_id=inv_doc.id,
        status=result["status"],
        summary=result["summary"],
        result=result,
    )
    db.add(twm)
    db.commit()
    db.refresh(twm)
    return ThreeWayMatchOut.model_validate(twm, from_attributes=True)


@router.get("/three-way-match", response_model=list[ThreeWayMatchOut], summary="Previous 3-way matches")
def list_three_way_matches(limit: int = Query(20, ge=1, le=100), db: Session = Depends(get_db)):
    rows = db.scalars(select(ThreeWayMatch).order_by(ThreeWayMatch.created_at.desc()).limit(limit)).all()
    return [ThreeWayMatchOut.model_validate(r, from_attributes=True) for r in rows]


# ---------------- saved parties (suppliers & customers) ----------------
@router.get("/parties", response_model=list[SavedPartyOut], summary="List saved suppliers or customers")
def list_parties(role: str | None = Query(None, pattern="^(supplier|customer)$"), db: Session = Depends(get_db)):
    stmt = select(SavedParty)
    if role:
        stmt = stmt.where(SavedParty.role == role)
    rows = db.scalars(stmt.order_by(SavedParty.name.asc())).all()
    return [SavedPartyOut.model_validate(r) for r in rows]


@router.post("/parties", response_model=SavedPartyOut, status_code=201, summary="Save a supplier or customer profile")
def create_party(body: SavedPartyIn, db: Session = Depends(get_db)):
    party = SavedParty(
        role=body.role,
        name=body.name.strip(),
        details=body.details.strip() if body.details else None,
        default_currency=body.default_currency.upper() if body.default_currency else None,
    )
    db.add(party)
    db.commit()
    db.refresh(party)
    return SavedPartyOut.model_validate(party)


@router.delete("/parties/{party_id}", summary="Delete a saved supplier or customer profile")
def delete_party(party_id: str, db: Session = Depends(get_db)):
    party = db.get(SavedParty, party_id)
    if party is None:
        raise HTTPException(404, "Saved party not found")
    db.delete(party)
    db.commit()
    return {"deleted": party_id}


# ---------------- saved catalog items ----------------
@router.get("/catalog-items", response_model=list[SavedCatalogItemOut], summary="List saved catalog line items")
def list_catalog_items(db: Session = Depends(get_db)):
    rows = db.scalars(select(SavedCatalogItem).order_by(SavedCatalogItem.description.asc())).all()
    return [SavedCatalogItemOut.model_validate(r) for r in rows]


@router.post("/catalog-items", response_model=SavedCatalogItemOut, status_code=201, summary="Save a reusable line item")
def create_catalog_item(body: SavedCatalogItemIn, db: Session = Depends(get_db)):
    item = SavedCatalogItem(
        description=body.description.strip(),
        default_quantity=body.default_quantity,
        unit_price=body.unit_price,
        currency=body.currency.upper() if body.currency else None,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return SavedCatalogItemOut.model_validate(item)


@router.delete("/catalog-items/{item_id}", summary="Delete a saved catalog line item")
def delete_catalog_item(item_id: str, db: Session = Depends(get_db)):
    item = db.get(SavedCatalogItem, item_id)
    if item is None:
        raise HTTPException(404, "Saved catalog item not found")
    db.delete(item)
    db.commit()
    return {"deleted": item_id}


# ---------------- ai invoice designer ----------------
@router.post("/invoice-templates/ai-design", response_model=AIDesignOut,
             summary="Generate or refine an A4 invoice HTML template using the backend Gemini API")
def ai_design_invoice_template(body: AIDesignIn):
    try:
        result = generate_ai_invoice_design(
            prompt=body.prompt,
            style=body.style,
            accent_color=body.accent_color,
            company_name=body.company_name,
            current_html=body.current_html,
        )
    except RuntimeError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except QuotaExceededError as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(exc)) from exc
    except TransientError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    return AIDesignOut.model_validate(result)
