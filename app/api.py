"""REST API routes."""
import hashlib
import re
import secrets
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, Response, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.db import get_db
from app.models import (
    ApprovalRule, AuditLog, CrossVerification, DocStatus, Document, Invoice, InvoiceStatus, Page,
    SavedCatalogItem, SavedInvoiceTemplate, SavedParty, ThreeWayMatch, User, ValidationIssue,
    WebhookDelivery, WebhookEndpoint, Workspace,
)
from app.pipeline.crossverify import cross_verify
from app.pipeline.detect import detect_file_kind
from app.pipeline.errors import PipelineError, QuotaExceededError, TransientError
from app.pipeline.threeway import three_way_match
from app.schemas import (
    AIDesignIn, AIDesignOut, AnalyticsOut, AnomaliesOut, ApprovalRuleIn, ApprovalRuleOut, AuditLogOut,
    AuthStatusOut, AuthTokenOut, BulkActionOut, BulkDocumentActionIn, BulkDocumentExportIn,
    ChatRequestIn, ChatResponseOut, CreateInvoiceIn, CrossVerifyIn,
    CrossVerifyOut, DocumentDetail, DocumentList, DocumentOut, DocumentRolePatch,
    InvoiceCorrection, InvoiceOut, LoginIn, PageOut, PaymentUpdateIn, PublicInvoiceOut,
    RegisterIn, ResultsOut, SavedCatalogItemIn, SavedCatalogItemOut, SavedPartyIn, SavedPartyOut,
    SavedTemplateIn, SavedTemplateOut, SavedTemplatePatch, SearchResponse, ShareLinkOut, StatsOut,
    TaxSummaryOut, TeamMemberCreateIn, TeamMemberPatchIn, ThreeWayMatchIn, ThreeWayMatchOut, UploadResult,
    UserOut, WebhookCreateIn, WebhookDeliveryOut, WebhookEndpointOut, WebhookPatchIn, WorkspaceOut,
    _effective_payment,
)
from app.security import require_api_key
from app.services import processing
from app.services.accounting import export_accounting_csv, export_selected_documents
from app.services.analytics import compute_analytics, export_invoices
from app.services.auth import (
    SESSION_COOKIE, auth_is_enforced, create_access_token, evaluate_approval_rule,
    get_optional_user, hash_password, record_audit, require_auth, require_roles, slugify,
    verify_password,
)
from app.services.copilot import ask_copilot
from app.services.fraud import scan_workspace_anomalies
from app.services.invoice_designer import generate_ai_invoice_design
from app.services.invoice_pdf import _apply_pdf_watermark, render_invoice_pdf
from app.services.review import apply_correction
from app.services.search import Filters, search
from app.services.tax_report import compute_tax_summary, export_tax_summary_pdf, export_tax_summary_xlsx
from app.services.webhooks import (
    WEBHOOK_EVENTS, dispatch_webhook_event, generate_webhook_secret, mask_secret,
    send_test_webhook, validate_webhook_url,
)
from app.storage import LocalStorage, get_storage

auth_router = APIRouter(prefix="/api/auth", dependencies=[Depends(require_api_key)], tags=["auth"])
share_router = APIRouter(prefix="/api/share", tags=["share"])
router = APIRouter(prefix="/api", dependencies=[Depends(require_api_key), Depends(require_auth)])
CHUNK = 1024 * 1024


# ---------------- auth routes (public) ----------------
def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=max(1, get_settings().auth_token_expire_hours) * 3600,
        path="/",
    )


@auth_router.get("/status", response_model=AuthStatusOut, summary="Check whether login is configured and active")
def auth_status(user: User | None = Depends(get_optional_user), db: Session = Depends(get_db)):
    has_users = (db.scalar(select(func.count()).select_from(User)) or 0) > 0
    ws = db.get(Workspace, user.workspace_id) if user is not None else None
    return AuthStatusOut(
        auth_enforced=auth_is_enforced(db),
        has_users=has_users,
        authenticated=user is not None,
        user=UserOut.model_validate(user) if user else None,
        workspace=WorkspaceOut.model_validate(ws) if ws else None,
    )


@auth_router.post("/register", response_model=AuthTokenOut, status_code=201,
                  summary="Initial setup: create the first Workspace & Admin user")
def register_first_admin(body: RegisterIn, response: Response, db: Session = Depends(get_db)):
    existing = db.scalar(select(func.count()).select_from(User)) or 0
    if existing > 0:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Workspace already configured. Ask an Admin to invite you from Settings -> Team.",
        )
    email = body.email.strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(422, "Please provide a valid email address.")
    ws_name = body.workspace_name.strip()
    ws = Workspace(name=ws_name, slug=slugify(ws_name))
    db.add(ws)
    db.flush()
    user = User(
        workspace_id=ws.id,
        email=email,
        full_name=body.full_name.strip(),
        password_hash=hash_password(body.password),
        role="admin",
        is_active=True,
        last_login_at=datetime.now(timezone.utc),
    )
    db.add(user)
    db.flush()
    record_audit(db, user, "register", "workspace", ws.id, f"Created workspace '{ws.name}' and initial Admin")
    db.commit()
    db.refresh(user)
    db.refresh(ws)
    token = create_access_token(user)
    _set_session_cookie(response, token)
    return AuthTokenOut(
        access_token=token,
        user=UserOut.model_validate(user),
        workspace=WorkspaceOut.model_validate(ws),
    )


@auth_router.post("/login", response_model=AuthTokenOut, summary="Sign in with email and password")
def login(body: LoginIn, response: Response, db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    user = db.scalar(select(User).where(User.email == email))
    if user is None or not user.is_active or not verify_password(body.password, user.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid email or password.")
    user.last_login_at = datetime.now(timezone.utc)
    record_audit(db, user, "login", "user", user.id, "Signed in")
    db.commit()
    db.refresh(user)
    ws = db.get(Workspace, user.workspace_id)
    token = create_access_token(user)
    _set_session_cookie(response, token)
    return AuthTokenOut(
        access_token=token,
        user=UserOut.model_validate(user),
        workspace=WorkspaceOut.model_validate(ws),
    )


@auth_router.post("/logout", summary="Clear session cookie")
def logout(response: Response):
    response.delete_cookie(key=SESSION_COOKIE, path="/")
    return {"ok": True}


@auth_router.get("/me", response_model=UserOut, summary="Current signed-in user")
def auth_me(user: User | None = Depends(get_optional_user)):
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in.")
    return UserOut.model_validate(user)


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
             summary="Upload one or more documents for processing",
             dependencies=[Depends(require_roles("admin", "accountant"))])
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
              summary="Tag a document role (invoice, purchase_order, or receipt)",
              dependencies=[Depends(require_roles("admin", "accountant"))])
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
             summary="Re-run processing (e.g. after a failure)",
             dependencies=[Depends(require_roles("admin", "accountant"))])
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
             summary="Re-queue every failed document",
             dependencies=[Depends(require_roles("admin", "accountant"))])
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
             summary="Save a custom invoice design",
             dependencies=[Depends(require_roles("admin", "accountant"))])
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
              summary="Update or set default for a saved custom invoice design",
              dependencies=[Depends(require_roles("admin", "accountant"))])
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


@router.delete("/invoice-templates/{template_id}", summary="Delete a saved custom invoice design",
               dependencies=[Depends(require_roles("admin", "accountant"))])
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
def correct_invoice(
    invoice_id: str,
    body: InvoiceCorrection,
    user: User | None = Depends(require_roles("admin", "accountant")),
    db: Session = Depends(get_db),
):
    inv = db.get(Invoice, invoice_id)
    if inv is None:
        raise HTTPException(404, "Invoice not found")
    if body.approve:
        rule_check = evaluate_approval_rule(
            db, user.workspace_id if user else None, inv.total, inv.currency, len(inv.issues)
        )
        if rule_check["requires_admin"] and user is not None and user.role != "admin":
            cur_label = rule_check["currency"] or inv.currency or ""
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"Approval blocked by rule: invoices above {cur_label} {rule_check['admin_threshold']} require Admin approval.",
            )
    if user is not None and not body.reviewer:
        body = body.model_copy(update={"reviewer": user.full_name})
    apply_correction(db, inv, body)
    record_audit(
        db,
        user,
        "invoice_approve" if body.approve else "invoice_edit",
        "invoice",
        inv.id,
        f"{inv.invoice_number or inv.id} ({inv.currency or ''} {inv.total or ''})".strip(),
    )
    if body.approve:
        try:
            dispatch_webhook_event(db, "invoice.approved", {
                "invoice_id": inv.id,
                "document_id": inv.document_id,
                "invoice_number": inv.invoice_number,
                "supplier_name": inv.supplier_name,
                "currency": inv.currency,
                "total": str(inv.total) if inv.total is not None else None,
            })
        except Exception:
            pass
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


@router.post("/cross-verify", response_model=CrossVerifyOut, summary="Compare two processed documents",
             dependencies=[Depends(require_roles("admin", "accountant"))])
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
             summary="Run 3-way AP match: Purchase Order vs Delivery Receipt vs Vendor Invoice",
             dependencies=[Depends(require_roles("admin", "accountant"))])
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


@router.post("/parties", response_model=SavedPartyOut, status_code=201, summary="Save a supplier or customer profile",
             dependencies=[Depends(require_roles("admin", "accountant"))])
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


@router.delete("/parties/{party_id}", summary="Delete a saved supplier or customer profile",
               dependencies=[Depends(require_roles("admin", "accountant"))])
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


@router.post("/catalog-items", response_model=SavedCatalogItemOut, status_code=201, summary="Save a reusable line item",
             dependencies=[Depends(require_roles("admin", "accountant"))])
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


@router.delete("/catalog-items/{item_id}", summary="Delete a saved catalog line item",
               dependencies=[Depends(require_roles("admin", "accountant"))])
def delete_catalog_item(item_id: str, db: Session = Depends(get_db)):
    item = db.get(SavedCatalogItem, item_id)
    if item is None:
        raise HTTPException(404, "Saved catalog item not found")
    db.delete(item)
    db.commit()
    return {"deleted": item_id}


# ---------------- ai invoice designer ----------------
@router.post("/invoice-templates/ai-design", response_model=AIDesignOut,
             summary="Generate or refine an A4 invoice HTML template using the backend Gemini API",
             dependencies=[Depends(require_roles("admin", "accountant"))])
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


# ---------------- team management (RBAC) ----------------
@router.get("/team/members", response_model=list[UserOut], summary="List workspace team members")
def list_team_members(user: User | None = Depends(require_auth), db: Session = Depends(get_db)):
    stmt = select(User)
    if user is not None:
        stmt = stmt.where(User.workspace_id == user.workspace_id)
    rows = db.scalars(stmt.order_by(User.created_at.asc())).all()
    return [UserOut.model_validate(r) for r in rows]


@router.post("/team/members", response_model=UserOut, status_code=201, summary="Add a new workspace member")
def create_team_member(
    body: TeamMemberCreateIn,
    admin: User | None = Depends(require_roles("admin")),
    db: Session = Depends(get_db),
):
    if admin is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Set up an Admin account first before inviting members.")
    email = body.email.strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(422, "Please provide a valid email address.")
    if db.scalar(select(User.id).where(User.email == email)) is not None:
        raise HTTPException(409, "A user with this email already exists.")
    member = User(
        workspace_id=admin.workspace_id,
        email=email,
        full_name=body.full_name.strip(),
        password_hash=hash_password(body.password),
        role=body.role,
        is_active=True,
    )
    db.add(member)
    db.flush()
    record_audit(db, admin, "invite_user", "user", member.id, f"Added {member.email} as {member.role}")
    db.commit()
    db.refresh(member)
    return UserOut.model_validate(member)


@router.patch("/team/members/{user_id}", response_model=UserOut, summary="Update member role or status")
def update_team_member(
    user_id: str,
    body: TeamMemberPatchIn,
    admin: User | None = Depends(require_roles("admin")),
    db: Session = Depends(get_db),
):
    if admin is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Set up an Admin account first.")
    target = db.get(User, user_id)
    if target is None or target.workspace_id != admin.workspace_id:
        raise HTTPException(404, "Team member not found.")
    removing_admin = (
        target.role == "admin"
        and target.is_active
        and ((body.role is not None and body.role != "admin") or body.is_active is False)
    )
    if removing_admin:
        active_admins = db.scalar(
            select(func.count()).select_from(User).where(
                User.workspace_id == admin.workspace_id, User.role == "admin", User.is_active.is_(True)
            )
        ) or 0
        if active_admins <= 1:
            raise HTTPException(409, "Cannot demote or deactivate the last active Admin.")
    if body.full_name is not None:
        target.full_name = body.full_name.strip()
    if body.role is not None:
        target.role = body.role
    if body.is_active is not None:
        target.is_active = body.is_active
    if body.password is not None:
        target.password_hash = hash_password(body.password)
    record_audit(db, admin, "update_user", "user", target.id, f"Updated {target.email} (role={target.role}, active={target.is_active})")
    db.commit()
    db.refresh(target)
    return UserOut.model_validate(target)


@router.delete("/team/members/{user_id}", summary="Remove a team member")
def delete_team_member(
    user_id: str,
    admin: User | None = Depends(require_roles("admin")),
    db: Session = Depends(get_db),
):
    if admin is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Set up an Admin account first.")
    if admin.id == user_id:
        raise HTTPException(409, "You cannot delete your own signed-in account.")
    target = db.get(User, user_id)
    if target is None or target.workspace_id != admin.workspace_id:
        raise HTTPException(404, "Team member not found.")
    if target.role == "admin" and target.is_active:
        active_admins = db.scalar(
            select(func.count()).select_from(User).where(
                User.workspace_id == admin.workspace_id, User.role == "admin", User.is_active.is_(True)
            )
        ) or 0
        if active_admins <= 1:
            raise HTTPException(409, "Cannot delete the last active Admin.")
    email = target.email
    db.delete(target)
    record_audit(db, admin, "delete_user", "user", user_id, f"Removed {email}")
    db.commit()
    return {"deleted": user_id}


# ---------------- approval threshold rules ----------------
@router.get("/approval-rules", response_model=list[ApprovalRuleOut], summary="List approval threshold rules")
def list_approval_rules(user: User | None = Depends(require_auth), db: Session = Depends(get_db)):
    stmt = select(ApprovalRule)
    if user is not None:
        stmt = stmt.where(ApprovalRule.workspace_id == user.workspace_id)
    rows = db.scalars(stmt.order_by(ApprovalRule.currency.asc())).all()
    return [ApprovalRuleOut.model_validate(r) for r in rows]


@router.post("/approval-rules", response_model=ApprovalRuleOut, summary="Create or update an approval rule")
def upsert_approval_rule(
    body: ApprovalRuleIn,
    admin: User | None = Depends(require_roles("admin")),
    db: Session = Depends(get_db),
):
    if admin is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Set up an Admin account first to configure approval rules.")
    cur = body.currency.strip().upper()
    if cur != "*" and (len(cur) != 3 or not cur.isalpha()):
        raise HTTPException(422, "Currency must be '*' (all currencies) or a 3-letter ISO code like BDT or USD.")
    existing = db.scalar(
        select(ApprovalRule).where(ApprovalRule.workspace_id == admin.workspace_id, ApprovalRule.currency == cur)
    )
    if existing is not None:
        existing.auto_approve_max_amount = body.auto_approve_max_amount
        existing.require_admin_above = body.require_admin_above
        existing.require_zero_issues = body.require_zero_issues
        existing.enabled = body.enabled
        rule = existing
    else:
        rule = ApprovalRule(
            workspace_id=admin.workspace_id,
            currency=cur,
            auto_approve_max_amount=body.auto_approve_max_amount,
            require_admin_above=body.require_admin_above,
            require_zero_issues=body.require_zero_issues,
            enabled=body.enabled,
        )
        db.add(rule)
    db.flush()
    record_audit(
        db, admin, "rule_update", "approval_rule", rule.id,
        f"{cur}: auto<={body.auto_approve_max_amount}, admin>{body.require_admin_above}, enabled={body.enabled}",
    )
    db.commit()
    db.refresh(rule)
    return ApprovalRuleOut.model_validate(rule)


@router.delete("/approval-rules/{rule_id}", summary="Delete an approval rule")
def delete_approval_rule(
    rule_id: str,
    admin: User | None = Depends(require_roles("admin")),
    db: Session = Depends(get_db),
):
    if admin is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Set up an Admin account first.")
    rule = db.get(ApprovalRule, rule_id)
    if rule is None or rule.workspace_id != admin.workspace_id:
        raise HTTPException(404, "Approval rule not found.")
    cur = rule.currency
    db.delete(rule)
    record_audit(db, admin, "rule_delete", "approval_rule", rule_id, f"Deleted rule for {cur}")
    db.commit()
    return {"deleted": rule_id}


# ---------------- audit logs ----------------
@router.get("/audit-logs", response_model=list[AuditLogOut], summary="Recent security & approval audit events")
def list_audit_logs(
    limit: int = Query(50, ge=1, le=200),
    user: User | None = Depends(require_roles("admin", "accountant")),
    db: Session = Depends(get_db),
):
    stmt = select(AuditLog)
    if user is not None:
        stmt = stmt.where(AuditLog.workspace_id == user.workspace_id)
    rows = db.scalars(stmt.order_by(AuditLog.created_at.desc()).limit(limit)).all()
    return [AuditLogOut.model_validate(r) for r in rows]


# ---------------- payment lifecycle & client share portal ----------------
@router.patch("/invoices/{invoice_id}/payment", response_model=InvoiceOut,
              summary="Update invoice payment status, partial amount paid, or due date")
def update_invoice_payment(
    invoice_id: str,
    body: PaymentUpdateIn,
    user: User | None = Depends(require_roles("admin", "accountant")),
    db: Session = Depends(get_db),
):
    inv = db.get(Invoice, invoice_id)
    if inv is None:
        raise HTTPException(404, "Invoice not found")

    if body.due_date is not None:
        raw_due = body.due_date.strip()
        if raw_due == "":
            inv.due_date = None
        else:
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", raw_due):
                raise HTTPException(422, "due_date must be YYYY-MM-DD.")
            inv.due_date = raw_due

    now = datetime.now(timezone.utc)
    if body.amount_paid is not None:
        amt = body.amount_paid
        inv.amount_paid = amt
        if inv.total is not None and amt >= inv.total:
            inv.payment_status = "paid"
            inv.paid_at = now
        elif amt > Decimal("0"):
            inv.payment_status = "partial"
            inv.paid_at = None
        else:
            inv.payment_status = "unpaid"
            inv.paid_at = None
    elif body.payment_status == "paid":
        inv.payment_status = "paid"
        if inv.total is not None:
            inv.amount_paid = inv.total
        inv.paid_at = now
    elif body.payment_status == "unpaid":
        inv.payment_status = "unpaid"
        inv.amount_paid = Decimal("0")
        inv.paid_at = None
    elif body.payment_status == "partial":
        inv.payment_status = "partial"
        inv.paid_at = None

    record_audit(
        db, user, "payment_update", "invoice", inv.id,
        f"{inv.invoice_number or inv.id}: {inv.payment_status}, paid={inv.amount_paid}, due={inv.due_date}",
    )
    if inv.payment_status == "paid":
        try:
            dispatch_webhook_event(db, "invoice.paid", {
                "invoice_id": inv.id,
                "document_id": inv.document_id,
                "invoice_number": inv.invoice_number,
                "supplier_name": inv.supplier_name,
                "currency": inv.currency,
                "total": str(inv.total) if inv.total is not None else None,
                "amount_paid": str(inv.amount_paid) if inv.amount_paid is not None else None,
            })
        except Exception:
            pass
    db.commit()
    db.refresh(inv)
    return InvoiceOut.model_validate(inv)


@router.post("/invoices/{invoice_id}/share", response_model=ShareLinkOut,
             summary="Generate or retrieve a public client share link for an invoice")
def create_share_link(
    invoice_id: str,
    user: User | None = Depends(require_roles("admin", "accountant")),
    db: Session = Depends(get_db),
):
    inv = db.get(Invoice, invoice_id)
    if inv is None:
        raise HTTPException(404, "Invoice not found")
    if not inv.share_token:
        inv.share_token = secrets.token_urlsafe(24)
        record_audit(db, user, "share_link_create", "invoice", inv.id, f"Created share link for {inv.invoice_number or inv.id}")
        db.commit()
        db.refresh(inv)
    return ShareLinkOut(share_token=inv.share_token, invoice_id=inv.id)


@router.delete("/invoices/{invoice_id}/share", summary="Revoke the public client share link for an invoice")
def revoke_share_link(
    invoice_id: str,
    user: User | None = Depends(require_roles("admin", "accountant")),
    db: Session = Depends(get_db),
):
    inv = db.get(Invoice, invoice_id)
    if inv is None:
        raise HTTPException(404, "Invoice not found")
    inv.share_token = None
    record_audit(db, user, "share_link_revoke", "invoice", inv.id, f"Revoked share link for {inv.invoice_number or inv.id}")
    db.commit()
    return {"revoked": invoice_id}


def _get_shared_invoice(db: Session, token: str) -> tuple[Invoice, Document]:
    row = db.execute(
        select(Invoice, Document)
        .join(Document, Document.id == Invoice.document_id)
        .options(selectinload(Invoice.line_items))
        .where(Invoice.share_token == token)
    ).first()
    if row is None:
        raise HTTPException(404, "Shared invoice link not found or has been revoked.")
    return row[0], row[1]


@share_router.get("/{token}", response_model=PublicInvoiceOut, summary="Public read-only invoice view for clients")
def get_public_invoice(token: str, db: Session = Depends(get_db)):
    inv, doc = _get_shared_invoice(db, token)
    paid = inv.amount_paid if inv.amount_paid is not None else Decimal("0")
    balance = (inv.total - paid) if inv.total is not None else None
    if balance is not None and balance < Decimal("0"):
        balance = Decimal("0")
    return PublicInvoiceOut(
        id=inv.id,
        invoice_number=inv.invoice_number,
        invoice_date=inv.invoice_date,
        due_date=inv.due_date,
        supplier_name=inv.supplier_name,
        customer_name=inv.customer_name,
        subtotal=inv.subtotal,
        tax=inv.tax,
        total=inv.total,
        currency=inv.currency,
        payment_status=_effective_payment(inv.payment_status, inv.due_date),
        amount_paid=paid,
        balance_due=balance,
        paid_at=inv.paid_at,
        filename=doc.filename,
        line_items=inv.line_items,
    )


@share_router.get("/{token}/pdf", summary="Public invoice PDF download (auto-stamps PAID when settled)")
def download_public_invoice_pdf(token: str, db: Session = Depends(get_db)):
    inv, doc = _get_shared_invoice(db, token)
    storage = get_storage()
    if not storage.exists(doc.stored_path):
        raise HTTPException(404, "Invoice file is unavailable.")
    data = storage.read_bytes(doc.stored_path)
    if doc.file_type == "pdf" and inv.payment_status == "paid":
        data = _apply_pdf_watermark(data, "PAID", 0.14, "stamp")
    safe_filename = doc.filename.replace('"', "_")
    return Response(
        content=data,
        media_type=doc.mime_type,
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'},
    )


# ---------------- fraud guard & tax/vat summary reports ----------------
@router.get("/anomalies", response_model=AnomaliesOut,
            summary="Detect duplicate/near-duplicate invoices and historical price spikes")
def list_anomalies(
    currency: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    db: Session = Depends(get_db),
):
    return scan_workspace_anomalies(db, currency=currency, date_from=date_from, date_to=date_to)


@router.get("/reports/tax-summary", response_model=TaxSummaryOut,
            summary="Compute currency-isolated monthly and supplier-wise Tax & VAT summary")
def get_tax_summary(
    currency: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    db: Session = Depends(get_db),
):
    return compute_tax_summary(db, date_from=date_from, date_to=date_to, currency=currency)


@router.get("/reports/tax-summary/export",
            summary="Export Tax & VAT Summary Report as vector A4 PDF or styled Excel workbook")
def export_tax_summary(
    format_: str = Query("pdf", alias="format", pattern="^(pdf|xlsx)$"),
    currency: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    db: Session = Depends(get_db),
):
    summary = compute_tax_summary(db, date_from=date_from, date_to=date_to, currency=currency)
    if format_ == "xlsx":
        payload = export_tax_summary_xlsx(summary)
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = f"docdesk-tax-summary-{summary['active_currency'].lower()}.xlsx"
    else:
        payload = export_tax_summary_pdf(summary)
        media_type = "application/pdf"
        filename = f"docdesk-tax-summary-{summary['active_currency'].lower()}.pdf"
    return Response(
        content=payload,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------- bulk document actions & accounting sync ----------------
def _wh_out(ep: WebhookEndpoint, reveal_secret: bool = False) -> WebhookEndpointOut:
    return WebhookEndpointOut(
        id=ep.id,
        name=ep.name,
        url=ep.url,
        secret_preview=mask_secret(ep.secret),
        secret=ep.secret if reveal_secret else None,
        events=list(ep.events or []),
        enabled=ep.enabled,
        created_at=ep.created_at,
        updated_at=ep.updated_at,
    )


@router.post("/documents/bulk", response_model=BulkActionOut,
             summary="Bulk approve, mark paid, or delete multiple documents")
def bulk_document_action(
    body: BulkDocumentActionIn,
    user: User | None = Depends(require_roles("admin", "accountant")),
    db: Session = Depends(get_db),
):
    ids = list(dict.fromkeys(body.document_ids))
    docs = db.scalars(
        select(Document)
        .options(selectinload(Document.invoices).selectinload(Invoice.issues))
        .where(Document.id.in_(ids))
    ).all()
    affected = 0
    skipped = 0
    errors: list[str] = []
    now = datetime.now(timezone.utc)

    if body.action == "approve":
        ws_id = user.workspace_id if user is not None else None
        for doc in docs:
            if not doc.invoices:
                skipped += 1
                errors.append(f"{doc.filename}: no extracted invoices")
                continue
            for inv in doc.invoices:
                rule_check = evaluate_approval_rule(db, ws_id, inv.total, inv.currency, len(inv.issues))
                if user is not None and user.role != "admin" and rule_check["requires_admin"]:
                    skipped += 1
                    errors.append(
                        f"Invoice {inv.invoice_number or doc.filename} exceeds threshold; Admin approval required"
                    )
                    continue
                inv.status = InvoiceStatus.approved.value
                affected += 1
                try:
                    dispatch_webhook_event(db, "invoice.approved", {
                        "invoice_id": inv.id,
                        "document_id": doc.id,
                        "invoice_number": inv.invoice_number,
                        "supplier_name": inv.supplier_name,
                        "currency": inv.currency,
                        "total": str(inv.total) if inv.total is not None else None,
                    })
                except Exception:
                    pass
            if all(i.status in (InvoiceStatus.approved.value, InvoiceStatus.ok.value) for i in doc.invoices):
                doc.status = DocStatus.completed.value
        record_audit(db, user, "bulk_approve", "document", None, f"approved={affected}, skipped={skipped}")

    elif body.action == "mark_paid":
        for doc in docs:
            if not doc.invoices:
                skipped += 1
                continue
            for inv in doc.invoices:
                inv.payment_status = "paid"
                if inv.total is not None:
                    inv.amount_paid = inv.total
                inv.paid_at = now
                affected += 1
                try:
                    dispatch_webhook_event(db, "invoice.paid", {
                        "invoice_id": inv.id,
                        "document_id": doc.id,
                        "invoice_number": inv.invoice_number,
                        "supplier_name": inv.supplier_name,
                        "currency": inv.currency,
                        "total": str(inv.total) if inv.total is not None else None,
                        "amount_paid": str(inv.amount_paid) if inv.amount_paid is not None else None,
                    })
                except Exception:
                    pass
        record_audit(db, user, "bulk_mark_paid", "document", None, f"paid={affected}, skipped={skipped}")

    elif body.action == "delete":
        storage = get_storage()
        for doc in docs:
            try:
                storage.delete(doc.stored_path)
            except Exception:
                pass
            db.delete(doc)
            affected += 1
        record_audit(db, user, "bulk_delete", "document", None, f"deleted={affected}")

    db.commit()
    return BulkActionOut(
        action=body.action,
        requested=len(ids),
        affected=affected,
        skipped=skipped,
        errors=errors,
    )


@router.post("/documents/bulk-export",
             summary="Export selected documents as Excel, CSV, QuickBooks Bills CSV, or Xero Bills CSV")
def bulk_document_export(body: BulkDocumentExportIn, db: Session = Depends(get_db)):
    ids = list(dict.fromkeys(body.document_ids))
    payload, media_type, filename = export_selected_documents(db, ids, body.format)
    return Response(
        content=payload,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/accounting/export",
            summary="Export invoices as QuickBooks Online or Xero Bills CSV")
def accounting_export(
    format_: str = Query("quickbooks_csv", alias="format", pattern="^(quickbooks_csv|xero_csv)$"),
    currency: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    db: Session = Depends(get_db),
):
    payload, media_type, filename = export_accounting_csv(
        db, format_, currency=currency, date_from=date_from, date_to=date_to
    )
    return Response(
        content=payload,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------- outbound webhooks ----------------
def _clean_events(events: list[str]) -> list[str]:
    allowed = set(WEBHOOK_EVENTS) | {"*"}
    cleaned = [e.strip() for e in events if e.strip() in allowed]
    if not cleaned:
        raise HTTPException(422, f"Select at least one valid event: {', '.join(WEBHOOK_EVENTS)}")
    return list(dict.fromkeys(cleaned))


@router.get("/webhooks", response_model=list[WebhookEndpointOut],
            summary="List configured outbound webhook endpoints",
            dependencies=[Depends(require_roles("admin", "accountant"))])
def list_webhooks(db: Session = Depends(get_db)):
    rows = db.scalars(select(WebhookEndpoint).order_by(WebhookEndpoint.created_at.desc())).all()
    return [_wh_out(r) for r in rows]


@router.post("/webhooks", response_model=WebhookEndpointOut, status_code=201,
             summary="Register an outbound HMAC-signed webhook endpoint")
def create_webhook(
    body: WebhookCreateIn,
    user: User | None = Depends(require_roles("admin")),
    db: Session = Depends(get_db),
):
    try:
        url = validate_webhook_url(body.url)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    events = _clean_events(body.events)
    secret = body.secret.strip() if body.secret and body.secret.strip() else generate_webhook_secret()
    ep = WebhookEndpoint(
        name=body.name.strip(),
        url=url,
        secret=secret,
        events=events,
        enabled=body.enabled,
    )
    db.add(ep)
    db.flush()
    record_audit(db, user, "webhook_create", "webhook", ep.id, f"{ep.name} -> {ep.url}")
    db.commit()
    db.refresh(ep)
    return _wh_out(ep, reveal_secret=True)


@router.patch("/webhooks/{endpoint_id}", response_model=WebhookEndpointOut,
              summary="Update or toggle an outbound webhook endpoint")
def update_webhook(
    endpoint_id: str,
    body: WebhookPatchIn,
    user: User | None = Depends(require_roles("admin")),
    db: Session = Depends(get_db),
):
    ep = db.get(WebhookEndpoint, endpoint_id)
    if ep is None:
        raise HTTPException(404, "Webhook endpoint not found")
    if body.name is not None:
        ep.name = body.name.strip()
    if body.url is not None:
        try:
            ep.url = validate_webhook_url(body.url)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    if body.events is not None:
        ep.events = _clean_events(body.events)
    if body.enabled is not None:
        ep.enabled = body.enabled
    record_audit(db, user, "webhook_update", "webhook", ep.id, f"{ep.name} enabled={ep.enabled}")
    db.commit()
    db.refresh(ep)
    return _wh_out(ep)


@router.delete("/webhooks/{endpoint_id}", summary="Delete an outbound webhook endpoint")
def delete_webhook(
    endpoint_id: str,
    user: User | None = Depends(require_roles("admin")),
    db: Session = Depends(get_db),
):
    ep = db.get(WebhookEndpoint, endpoint_id)
    if ep is None:
        raise HTTPException(404, "Webhook endpoint not found")
    name = ep.name
    db.delete(ep)
    record_audit(db, user, "webhook_delete", "webhook", endpoint_id, f"Deleted webhook {name}")
    db.commit()
    return {"deleted": endpoint_id}


@router.post("/webhooks/{endpoint_id}/test", response_model=WebhookDeliveryOut,
             summary="Send a signed test ping to an outbound webhook endpoint")
def test_webhook(
    endpoint_id: str,
    user: User | None = Depends(require_roles("admin")),
    db: Session = Depends(get_db),
):
    ep = db.get(WebhookEndpoint, endpoint_id)
    if ep is None:
        raise HTTPException(404, "Webhook endpoint not found")
    delivery = send_test_webhook(db, ep)
    record_audit(db, user, "webhook_test", "webhook", ep.id, f"status={delivery.status_code}, ok={delivery.ok}")
    db.commit()
    db.refresh(delivery)
    return WebhookDeliveryOut(
        id=delivery.id,
        endpoint_id=delivery.endpoint_id,
        endpoint_name=ep.name,
        event=delivery.event,
        status_code=delivery.status_code,
        ok=delivery.ok,
        error=delivery.error,
        duration_ms=delivery.duration_ms,
        created_at=delivery.created_at,
    )


@router.get("/webhooks/deliveries", response_model=list[WebhookDeliveryOut],
            summary="List recent outbound webhook delivery attempts",
            dependencies=[Depends(require_roles("admin", "accountant"))])
def list_webhook_deliveries(limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db)):
    rows = db.execute(
        select(WebhookDelivery, WebhookEndpoint.name)
        .join(WebhookEndpoint, WebhookEndpoint.id == WebhookDelivery.endpoint_id)
        .order_by(WebhookDelivery.created_at.desc())
        .limit(limit)
    ).all()
    return [
        WebhookDeliveryOut(
            id=d.id,
            endpoint_id=d.endpoint_id,
            endpoint_name=name,
            event=d.event,
            status_code=d.status_code,
            ok=d.ok,
            error=d.error,
            duration_ms=d.duration_ms,
            created_at=d.created_at,
        )
        for d, name in rows
    ]
