"""Tests for the vector PDF invoice generator, HTML sanitization, and vector watermarks."""
from decimal import Decimal

import pymupdf
from fastapi.testclient import TestClient

from app.main import app
from app.schemas import CreateInvoiceIn, CreateInvoiceLineIn
from app.services.invoice_pdf import (
    compute_invoice_totals,
    render_invoice_pdf,
    sanitize_invoice_html,
)


def _sample_payload(save: bool = False, **extra) -> dict:
    base = {
        "invoice_number": "INV-2026-042",
        "invoice_date": "2026-12-27",
        "due_date": "2027-01-10",
        "currency": "USD",
        "supplier_name": "Northstar Studio LLC",
        "supplier_details": "100 Market St, Suite 400\nbilling@northstar.test",
        "customer_name": "Acme Robotics Inc.",
        "customer_details": "55 Howard St\nap@acmerobotics.test",
        "tax_rate": "10",
        "notes": "Net 14 days. Wire transfer preferred.",
        "line_items": [
            {"description": "UI Design Sprint", "quantity": "2", "unit_price": "1500.00"},
            {"description": "Cloud Architecture Review", "quantity": "1.5", "unit_price": "400.00"},
        ],
        "save_to_documents": save,
    }
    base.update(extra)
    return base


def test_compute_invoice_totals_exact_decimal():
    payload = CreateInvoiceIn(
        invoice_number="INV-1",
        invoice_date="2026-12-27",
        currency="USD",
        supplier_name="Supplier",
        customer_name="Customer",
        tax_rate=Decimal("7.5"),
        line_items=[
            CreateInvoiceLineIn(description="Item A", quantity=Decimal("3"), unit_price=Decimal("10.10")),
            CreateInvoiceLineIn(description="Item B", quantity=Decimal("1"), unit_price=Decimal("19.70")),
        ],
    )
    totals = compute_invoice_totals(payload)
    assert totals.subtotal == Decimal("50.00")
    assert totals.tax == Decimal("3.75")
    assert totals.total == Decimal("53.75")


def test_sanitize_invoice_html_strips_dangerous_content():
    dirty = (
        '<html><body><script>alert(1)</script>'
        '<img src="https://evil.example/x.png" onerror="alert(2)">'
        '<!--WM_START--><div>OLD WM</div><!--WM_END-->'
        '<div style="color:#111">Safe Invoice</div></body></html>'
    )
    clean = sanitize_invoice_html(dirty)
    assert "<script" not in clean.lower()
    assert "onerror" not in clean.lower()
    assert "evil.example" not in clean.lower()
    assert "OLD WM" not in clean
    assert "Safe Invoice" in clean


def test_render_invoice_pdf_with_html_and_watermark():
    html = (
        "<html><body style='font-family:sans-serif;color:#111'>"
        "<div style='background:#111318;color:#fff;padding:18px'>"
        "<h1>NORTHSTAR STUDIO</h1><p>INV-2026-042</p></div>"
        "<p>Total: USD 3,960.00</p></body></html>"
    )
    payload = CreateInvoiceIn.model_validate(
        _sample_payload(
            rendered_html=html,
            watermark_enabled=True,
            watermark_text="CONFIDENTIAL",
            watermark_opacity=0.1,
            watermark_style="diagonal",
        )
    )
    pdf_bytes = render_invoice_pdf(payload)
    assert pdf_bytes.startswith(b"%PDF-")
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    full_text = "\n".join(page.get_text("text") for page in doc)
    doc.close()
    assert "INV-2026-042" in full_text
    assert "3,960.00" in full_text
    assert "CONFIDENTIAL" in full_text


def test_render_invoice_pdf_contains_searchable_text():
    payload = CreateInvoiceIn.model_validate(_sample_payload())
    pdf_bytes = render_invoice_pdf(payload)
    assert pdf_bytes.startswith(b"%PDF-")
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    full_text = "\n".join(page.get_text("text") for page in doc)
    doc.close()
    assert "INV-2026-042" in full_text
    assert "Northstar Studio LLC" in full_text
    assert "Acme Robotics Inc." in full_text
    assert "3,960.00" in full_text


def test_generate_endpoint_download_and_save():
    with TestClient(app) as client:
        r_dl = client.post("/api/invoices/generate", json=_sample_payload(save=False))
        assert r_dl.status_code == 200
        assert r_dl.headers["content-type"] == "application/pdf"
        assert r_dl.content.startswith(b"%PDF-")
        assert "INV-2026-042.pdf" in r_dl.headers.get("content-disposition", "")

        r_save = client.post("/api/invoices/generate", json=_sample_payload(save=True))
        assert r_save.status_code == 200
        data = r_save.json()
        assert data["accepted"] is True
        assert data["file_type"] == "pdf"
        assert data["document_id"]


def test_saved_invoice_templates_crud():
    with TestClient(app) as client:
        r1 = client.post(
            "/api/invoice-templates",
            json={
                "name": "Agency Dark",
                "mode": "visual",
                "design_config": {"presetId": "linear", "accentColor": "#5e6ad2"},
                "is_default": True,
            },
        )
        assert r1.status_code == 201
        t1 = r1.json()
        assert t1["is_default"] is True

        r2 = client.post(
            "/api/invoice-templates",
            json={
                "name": "Custom HTML",
                "mode": "html",
                "design_config": {"presetId": "vercel"},
                "custom_html": "<html><body>{{invoice_number}}</body></html>",
                "is_default": False,
            },
        )
        assert r2.status_code == 201
        t2 = r2.json()

        r_patch = client.patch(
            f"/api/invoice-templates/{t2['id']}",
            json={"name": "My Default HTML", "is_default": True},
        )
        assert r_patch.status_code == 200
        assert r_patch.json()["name"] == "My Default HTML"
        assert r_patch.json()["is_default"] is True

        r_list = client.get("/api/invoice-templates")
        assert r_list.status_code == 200
        items = r_list.json()
        assert len(items) == 2
        assert items[0]["id"] == t2["id"]
        assert items[0]["is_default"] is True
        assert items[1]["is_default"] is False

        r_del = client.delete(f"/api/invoice-templates/{t1['id']}")
        assert r_del.status_code == 200
        assert len(client.get("/api/invoice-templates").json()) == 1
