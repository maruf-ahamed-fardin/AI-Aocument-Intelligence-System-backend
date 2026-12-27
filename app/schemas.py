from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_serializer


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
    line_items: list[LineItemOut]
    issues: list[IssueOut]
    corrections: list[CorrectionOut]

    @field_serializer("subtotal", "tax", "total")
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
