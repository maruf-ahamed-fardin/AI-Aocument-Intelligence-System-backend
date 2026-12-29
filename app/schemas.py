from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator


def _effective_payment(status: str | None, due_date: str | None) -> str:
    st = (status or "unpaid").lower()
    if st == "paid":
        return "paid"
    if due_date and due_date < date.today().isoformat():
        return "overdue"
    return st


class _Base(BaseModel):
    model_config = ConfigDict(from_attributes=True)


def _money(v: Decimal | None) -> str | None:
    return None if v is None else f"{v.quantize(Decimal('0.01'))}"


class EventOut(_Base):
    step: str
    status: str
    message: str | None
    duration_ms: int | None
    attempt: int
    created_at: datetime


class DocumentOut(_Base):
    id: str
    filename: str
    file_type: str
    mime_type: str
    size_bytes: int
    sha256: str
    doc_role: str = "invoice"
    status: str
    progress: float
    page_count: int | None
    pages_done: int
    error: str | None
    duplicate_of_id: str | None
    attempts: int
    processing_ms: int | None
    created_at: datetime
    updated_at: datetime
    invoice_count: int = 0
    issue_count: int = 0


class DocumentDetail(DocumentOut):
    events: list[EventOut] = []


class DocumentList(BaseModel):
    items: list[DocumentOut]
    total: int


class PageOut(_Base):
    page_number: int
    sheet_name: str | None
    method: str
    ocr_confidence: float | None
    text: str


class LineItemOut(_Base):
    position: int
    description: str | None
    quantity: Decimal | None
    unit_price: Decimal | None
    amount: Decimal | None

    @field_serializer("quantity")
    def _q(self, v):
        return None if v is None else f"{v.normalize():f}"

    @field_serializer("unit_price", "amount")
    def _m(self, v):
        return _money(v)


class IssueOut(_Base):
    code: str
    field: str | None
    severity: str
    message: str


class CorrectionOut(_Base):
    field: str
    old_value: str | None
    new_value: str | None
    reviewer: str | None
    created_at: datetime


class InvoiceOut(_Base):
    id: str
    document_id: str
    invoice_index: int
    page_start: int | None
    page_end: int | None
    sheet_name: str | None
    invoice_number: str | None
    invoice_date: str | None
    supplier_name: str | None
    customer_name: str | None
    subtotal: Decimal | None
    tax: Decimal | None
    total: Decimal | None
    currency: str | None
    field_confidence: dict
    evidence: dict
    raw_values: dict
    extraction_method: str
    status: str
    corrected: bool
    due_date: str | None = None
    payment_status: str = "unpaid"
    amount_paid: Decimal | None = Decimal("0")
    balance_due: Decimal | None = None
    paid_at: datetime | None = None
    share_token: str | None = None
    line_items: list[LineItemOut]
    issues: list[IssueOut]
    corrections: list[CorrectionOut]

    @model_validator(mode="after")
    def _compute_payment(self):
        self.payment_status = _effective_payment(self.payment_status, self.due_date)
        paid = self.amount_paid if self.amount_paid is not None else Decimal("0")
        self.amount_paid = paid
        if self.total is not None:
            diff = self.total - paid
            self.balance_due = diff if diff > Decimal("0") else Decimal("0")
        else:
            self.balance_due = None
        return self

    @field_serializer("subtotal", "tax", "total", "amount_paid", "balance_due")
    def _m(self, v):
        return _money(v)


class ResultsOut(BaseModel):
    document: DocumentOut
    invoices: list[InvoiceOut]


class UploadResult(BaseModel):
    filename: str
    accepted: bool
    document_id: str | None = None
    file_type: str | None = None
    duplicate_of_id: str | None = None
    error: str | None = None


class LineItemIn(BaseModel):
    description: str | None = None
    quantity: str | None = None
    unit_price: str | None = None
    amount: str | None = None


class CreateInvoiceLineIn(BaseModel):
    description: str = Field(..., min_length=1, max_length=500)
    quantity: Decimal = Field(default=Decimal("1"), gt=0)
    unit_price: Decimal = Field(..., ge=0)


class CreateInvoiceIn(BaseModel):
    invoice_number: str = Field(..., min_length=1, max_length=128)
    invoice_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    due_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    currency: str = Field(default="USD", min_length=3, max_length=3)
    supplier_name: str = Field(..., min_length=1, max_length=512)
    supplier_details: str | None = Field(default=None, max_length=500)
    customer_name: str = Field(..., min_length=1, max_length=512)
    customer_details: str | None = Field(default=None, max_length=500)
    tax_rate: Decimal = Field(default=Decimal("0"), ge=0, le=100)
    notes: str | None = Field(default=None, max_length=1000)
    line_items: list[CreateInvoiceLineIn] = Field(..., min_length=1, max_length=100)
    save_to_documents: bool = False
    rendered_html: str | None = Field(default=None, max_length=150_000)
    watermark_enabled: bool = False
    watermark_text: str | None = Field(default=None, max_length=80)
    watermark_opacity: float = Field(default=0.08, ge=0.02, le=0.35)
    watermark_style: str = Field(default="diagonal", pattern="^(diagonal|stamp)$")


class SavedTemplateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    mode: str = Field(default="visual", pattern="^(visual|html)$")
    design_config: dict = Field(default_factory=dict)
    custom_html: str | None = Field(default=None, max_length=150_000)
    is_default: bool = False


class SavedTemplatePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    mode: str | None = Field(default=None, pattern="^(visual|html)$")
    design_config: dict | None = None
    custom_html: str | None = Field(default=None, max_length=150_000)
    is_default: bool | None = None


class SavedTemplateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    mode: str
    design_config: dict
    custom_html: str | None = None
    is_default: bool
    created_at: datetime
    updated_at: datetime


class InvoiceCorrection(BaseModel):
    reviewer: str | None = Field(default=None, max_length=128)
    fields: dict[str, str | None] = Field(default_factory=dict,
                                          description="field name -> corrected value as text (null clears it)")
    line_items: list[LineItemIn] | None = None
    approve: bool = Field(default=False, description="Accept the invoice even if warnings remain")


class SearchHit(BaseModel):
    document_id: str
    filename: str
    file_type: str
    invoice_id: str | None
    invoice_number: str | None
    invoice_date: str | None
    supplier_name: str | None
    customer_name: str | None
    total: str | None
    currency: str | None
    status: str | None
    page_number: int | None
    snippet: str | None
    score: float
    match: str  # keyword | semantic | hybrid | field | filter


class SearchResponse(BaseModel):
    query: str | None
    mode: str
    embedding_model: str | None = None
    total: int
    items: list[SearchHit]


class CrossVerifyIn(BaseModel):
    left_document_id: str
    right_document_id: str


class CrossVerifyOut(BaseModel):
    id: str
    left_document_id: str
    right_document_id: str
    status: str
    summary: dict
    result: dict
    created_at: datetime


class StatsOut(BaseModel):
    documents: int
    by_status: dict[str, int]
    by_type: dict[str, int]
    invoices: int
    invoices_needing_review: int
    open_issues: int
    avg_processing_ms: float | None


class DocumentRolePatch(BaseModel):
    doc_role: str = Field(..., pattern="^(invoice|purchase_order|receipt)$")


# ---------------- analytics ----------------
class CurrencyTotalOut(BaseModel):
    currency: str
    total: str
    subtotal: str
    tax: str
    invoice_count: int


class MonthlySpendOut(BaseModel):
    month: str
    currency: str
    total: str
    invoice_count: int


class SupplierSpendOut(BaseModel):
    supplier_name: str
    currency: str
    total: str
    invoice_count: int
    share_pct: float


class IssueCodeCountOut(BaseModel):
    code: str
    severity: str
    count: int


class FileTypeCountOut(BaseModel):
    file_type: str
    count: int
    share_pct: float


class CustomerSpendOut(BaseModel):
    customer_name: str
    currency: str
    total: str
    invoice_count: int
    share_pct: float


class VerificationStatsOut(BaseModel):
    two_way_total: int = 0
    two_way_matches: int = 0
    two_way_mismatches: int = 0
    three_way_total: int = 0
    three_way_approved: int = 0
    three_way_variance: int = 0
    three_way_blocked: int = 0


class DirectoryStatsOut(BaseModel):
    saved_templates: int = 0
    saved_suppliers: int = 0
    saved_customers: int = 0
    catalog_items: int = 0


class RecentInvoiceOut(BaseModel):
    id: str
    document_id: str
    filename: str
    doc_role: str = "invoice"
    invoice_number: str | None = None
    invoice_date: str | None = None
    supplier_name: str | None = None
    customer_name: str | None = None
    subtotal: str | None = None
    tax: str | None = None
    total: str | None = None
    currency: str | None = None
    status: str
    due_date: str | None = None
    payment_status: str = "unpaid"
    amount_paid: str = "0.00"
    balance_due: str | None = None
    issue_count: int = 0
    extraction_method: str = "llm"


class PaymentStatsOut(BaseModel):
    unpaid_count: int = 0
    partial_count: int = 0
    paid_count: int = 0
    overdue_count: int = 0
    collected_total: str = "0.00"
    outstanding_total: str = "0.00"
    overdue_total: str = "0.00"


class ActivityItemOut(BaseModel):
    kind: str  # upload | correction | approval | two_way | three_way
    title: str
    subtitle: str
    status: str
    href: str
    created_at: str


class AnalyticsOut(BaseModel):
    available_currencies: list[str]
    active_currency: str | None
    totals_by_currency: list[CurrencyTotalOut]
    document_count: int
    invoice_count: int
    ok_count: int
    approved_count: int
    needs_review_count: int
    auto_pass_rate: float
    avg_processing_ms: float | None
    monthly_spend: list[MonthlySpendOut]
    top_suppliers: list[SupplierSpendOut]
    top_customers: list[CustomerSpendOut] = Field(default_factory=list)
    issues_by_code: list[IssueCodeCountOut]
    status_breakdown: dict[str, int]
    documents_by_status: dict[str, int] = Field(default_factory=dict)
    documents_by_type: list[FileTypeCountOut] = Field(default_factory=list)
    documents_by_role: dict[str, int] = Field(default_factory=dict)
    extraction_methods: dict[str, int] = Field(default_factory=dict)
    verification_stats: VerificationStatsOut = Field(default_factory=VerificationStatsOut)
    directory_stats: DirectoryStatsOut = Field(default_factory=DirectoryStatsOut)
    payment_stats: PaymentStatsOut = Field(default_factory=PaymentStatsOut)
    recent_invoices: list[RecentInvoiceOut] = Field(default_factory=list)
    recent_activity: list[ActivityItemOut] = Field(default_factory=list)


# ---------------- copilot / chat ----------------
class ChatTurnIn(BaseModel):
    role: str = Field(..., pattern="^(user|assistant)$")
    content: str = Field(..., max_length=4000)


class ChatRequestIn(BaseModel):
    question: str = Field(..., min_length=1, max_length=2000)
    history: list[ChatTurnIn] = Field(default_factory=list, max_length=20)
    currency: str | None = Field(default=None, min_length=3, max_length=3)


class CopilotCitationOut(BaseModel):
    document_id: str
    filename: str
    invoice_id: str | None = None
    invoice_number: str | None = None
    supplier_name: str | None = None
    total: str | None = None
    currency: str | None = None
    page_number: int | None = None
    snippet: str | None = None


class CopilotMetricOut(BaseModel):
    label: str
    value: str


class ChatResponseOut(BaseModel):
    answer: str
    mode: str  # gemini | fallback
    citations: list[CopilotCitationOut]
    summary_metrics: list[CopilotMetricOut]
    follow_ups: list[str]


# ---------------- 3-way matching ----------------
class ThreeWayMatchIn(BaseModel):
    po_document_id: str
    receipt_document_id: str
    invoice_document_id: str


class AIDesignIn(BaseModel):
    prompt: str = Field(..., min_length=3, max_length=2000)
    style: str = Field(default="auto", max_length=40)
    accent_color: str | None = Field(default=None, max_length=16)
    company_name: str | None = Field(default=None, max_length=160)
    current_html: str | None = Field(default=None, max_length=150_000)


class AIDesignOut(BaseModel):
    name: str
    summary: str
    accent_color: str
    html: str
    model: str


# ---------------- auth, workspaces, approval rules & audit log ----------------
class WorkspaceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    name: str
    slug: str
    created_at: datetime


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    workspace_id: str
    email: str
    full_name: str
    role: str
    is_active: bool
    created_at: datetime
    last_login_at: datetime | None = None


class AuthStatusOut(BaseModel):
    auth_enforced: bool
    has_users: bool
    authenticated: bool
    user: UserOut | None = None
    workspace: WorkspaceOut | None = None


class RegisterIn(BaseModel):
    workspace_name: str = Field(..., min_length=2, max_length=160)
    full_name: str = Field(..., min_length=2, max_length=160)
    email: str = Field(..., min_length=5, max_length=255)
    password: str = Field(..., min_length=8, max_length=128)


class LoginIn(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1, max_length=128)


class AuthTokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut
    workspace: WorkspaceOut


class TeamMemberCreateIn(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=160)
    email: str = Field(..., min_length=5, max_length=255)
    password: str = Field(..., min_length=8, max_length=128)
    role: str = Field(..., pattern="^(admin|accountant|viewer)$")


class TeamMemberPatchIn(BaseModel):
    full_name: str | None = Field(default=None, min_length=2, max_length=160)
    role: str | None = Field(default=None, pattern="^(admin|accountant|viewer)$")
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=8, max_length=128)


class ApprovalRuleIn(BaseModel):
    currency: str = Field(default="*", min_length=1, max_length=8)
    auto_approve_max_amount: Decimal | None = Field(default=None, ge=0)
    require_admin_above: Decimal | None = Field(default=None, ge=0)
    require_zero_issues: bool = True
    enabled: bool = True


class ApprovalRuleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    workspace_id: str
    currency: str
    auto_approve_max_amount: Decimal | None = None
    require_admin_above: Decimal | None = None
    require_zero_issues: bool
    enabled: bool
    created_at: datetime
    updated_at: datetime

    @field_serializer("auto_approve_max_amount", "require_admin_above")
    def _ser_money(self, v: Decimal | None) -> str | None:
        return _money(v)


class AuditLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    workspace_id: str | None = None
    user_id: str | None = None
    user_email: str | None = None
    action: str
    resource_type: str
    resource_id: str | None = None
    detail: str | None = None
    created_at: datetime


# ---------------- payment lifecycle & client share portal ----------------
class PaymentUpdateIn(BaseModel):
    payment_status: str | None = Field(default=None, pattern="^(unpaid|partial|paid)$")
    amount_paid: Decimal | None = Field(default=None, ge=0)
    due_date: str | None = Field(default=None, max_length=10)


class ShareLinkOut(BaseModel):
    share_token: str
    invoice_id: str


class PublicInvoiceOut(BaseModel):
    id: str
    invoice_number: str | None = None
    invoice_date: str | None = None
    due_date: str | None = None
    supplier_name: str | None = None
    customer_name: str | None = None
    subtotal: Decimal | None = None
    tax: Decimal | None = None
    total: Decimal | None = None
    currency: str | None = None
    payment_status: str = "unpaid"
    amount_paid: Decimal | None = Decimal("0")
    balance_due: Decimal | None = None
    paid_at: datetime | None = None
    filename: str
    line_items: list[LineItemOut] = Field(default_factory=list)

    @field_serializer("subtotal", "tax", "total", "amount_paid", "balance_due")
    def _ser_money(self, v):
        return _money(v)


class ThreeWayMatchOut(BaseModel):
    id: str
    po_document_id: str
    receipt_document_id: str
    invoice_document_id: str
    status: str  # approved | variance | blocked
    summary: dict
    result: dict
    created_at: datetime


# ---------------- saved directory (parties & catalog) ----------------
class SavedPartyIn(BaseModel):
    role: str = Field(..., pattern="^(supplier|customer)$")
    name: str = Field(..., min_length=1, max_length=512)
    details: str | None = Field(default=None, max_length=1000)
    default_currency: str | None = Field(default=None, min_length=3, max_length=3)


class SavedPartyOut(_Base):
    id: str
    role: str
    name: str
    details: str | None = None
    default_currency: str | None = None
    created_at: datetime
    updated_at: datetime


class SavedCatalogItemIn(BaseModel):
    description: str = Field(..., min_length=1, max_length=500)
    default_quantity: Decimal = Field(default=Decimal("1"), gt=0)
    unit_price: Decimal = Field(..., ge=0)
    currency: str | None = Field(default=None, min_length=3, max_length=3)


class SavedCatalogItemOut(_Base):
    id: str
    description: str
    default_quantity: Decimal
    unit_price: Decimal
    currency: str | None = None
    created_at: datetime
    updated_at: datetime

    @field_serializer("default_quantity")
    def _q(self, v):
        return f"{Decimal(str(v)).normalize():f}"

    @field_serializer("unit_price")
    def _p(self, v):
        return _money(Decimal(str(v)))


# ---------------- fraud guard & tax/vat reports ----------------
class AnomalyItemOut(BaseModel):
    id: str
    kind: str  # duplicate | near_duplicate | price_spike
    severity: str  # error | warning
    document_id: str
    invoice_id: str
    filename: str
    invoice_number: str | None = None
    invoice_date: str | None = None
    supplier_name: str | None = None
    currency: str | None = None
    amount: str
    baseline_amount: str | None = None
    delta_pct: float | None = None
    related_document_id: str | None = None
    related_invoice_number: str | None = None
    item_description: str | None = None
    message: str


class AnomaliesOut(BaseModel):
    total_count: int
    near_duplicate_count: int
    price_spike_count: int
    items: list[AnomalyItemOut] = Field(default_factory=list)


class TaxCurrencySummaryOut(BaseModel):
    currency: str
    invoice_count: int
    taxed_invoice_count: int
    subtotal: str
    tax: str
    total: str
    effective_tax_rate_pct: str


class TaxSupplierRowOut(BaseModel):
    supplier_name: str
    invoice_count: int
    subtotal: str
    tax: str
    total: str
    effective_tax_rate_pct: str


class TaxMonthRowOut(BaseModel):
    month: str
    invoice_count: int
    subtotal: str
    tax: str
    total: str
    effective_tax_rate_pct: str


class TaxInvoiceRowOut(BaseModel):
    id: str
    document_id: str
    filename: str
    invoice_number: str | None = None
    invoice_date: str | None = None
    supplier_name: str
    currency: str
    subtotal: str
    tax: str
    total: str
    effective_tax_rate_pct: str
    status: str
    payment_status: str


class TaxSummaryOut(BaseModel):
    date_from: str | None = None
    date_to: str | None = None
    available_currencies: list[str] = Field(default_factory=list)
    active_currency: str
    invoice_count: int
    taxed_invoice_count: int
    subtotal: str
    tax: str
    total: str
    effective_tax_rate_pct: str
    by_currency: list[TaxCurrencySummaryOut] = Field(default_factory=list)
    by_supplier: list[TaxSupplierRowOut] = Field(default_factory=list)
    by_month: list[TaxMonthRowOut] = Field(default_factory=list)
    invoices: list[TaxInvoiceRowOut] = Field(default_factory=list)


# ---------------- bulk actions & webhooks ----------------
class BulkDocumentActionIn(BaseModel):
    document_ids: list[str] = Field(..., min_length=1, max_length=100)
    action: str = Field(..., pattern="^(approve|mark_paid|delete)$")


class BulkDocumentExportIn(BaseModel):
    document_ids: list[str] = Field(..., min_length=1, max_length=100)
    format: str = Field(default="xlsx", pattern="^(xlsx|csv|quickbooks_csv|xero_csv)$")


class BulkActionOut(BaseModel):
    action: str
    requested: int
    affected: int
    skipped: int
    errors: list[str] = Field(default_factory=list)


class WebhookCreateIn(BaseModel):
    name: str = Field(..., min_length=2, max_length=128)
    url: str = Field(..., min_length=8, max_length=1024)
    secret: str | None = Field(default=None, max_length=128)
    events: list[str] = Field(
        default_factory=lambda: ["invoice.processed", "invoice.approved", "invoice.paid"]
    )
    enabled: bool = True


class WebhookPatchIn(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=128)
    url: str | None = Field(default=None, min_length=8, max_length=1024)
    events: list[str] | None = None
    enabled: bool | None = None


class WebhookEndpointOut(BaseModel):
    id: str
    name: str
    url: str
    secret_preview: str
    secret: str | None = None
    events: list[str] = Field(default_factory=list)
    enabled: bool
    created_at: datetime
    updated_at: datetime


class WebhookDeliveryOut(BaseModel):
    id: int
    endpoint_id: str
    endpoint_name: str | None = None
    event: str
    status_code: int | None = None
    ok: bool
    error: str | None = None
    duration_ms: int | None = None
    created_at: datetime
