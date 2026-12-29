"""Unit & API tests for Analytics/Export, Ask DocDesk Copilot, 3-Way Matching, and Saved Directory."""
import io
import unittest
from decimal import Decimal
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app
from app.models import DocStatus, Document, Invoice, InvoiceStatus, LineItem, ValidationIssue


def _make_doc(db, filename: str, role: str = "invoice", status: str = DocStatus.completed.value) -> Document:
    doc = Document(
        filename=filename,
        stored_path=f"/tmp/{filename}",
        file_type="pdf",
        mime_type="application/pdf",
        size_bytes=1024,
        sha256="a" * 64,
        doc_role=role,
        status=status,
        progress=100.0,
        processing_ms=1500,
    )
    db.add(doc)
    db.flush()
    return doc


def _make_inv(
    db,
    doc: Document,
    number: str,
    date: str,
    supplier: str,
    currency: str,
    subtotal: str,
    tax: str,
    total: str,
    status: str = InvoiceStatus.ok.value,
    lines: list[tuple[str, str, str, str]] | None = None,
    issues: list[tuple[str, str, str]] | None = None,
) -> Invoice:
    inv = Invoice(
        document_id=doc.id,
        invoice_number=number,
        invoice_date=date,
        supplier_name=supplier,
        customer_name="Acme Robotics Inc.",
        subtotal=Decimal(subtotal),
        tax=Decimal(tax),
        total=Decimal(total),
        currency=currency,
        extraction_method="llm",
        status=status,
    )
    db.add(inv)
    db.flush()
    for idx, (desc, qty, price, amt) in enumerate(lines or [], start=1):
        db.add(LineItem(
            invoice_id=inv.id,
            position=idx,
            description=desc,
            quantity=Decimal(qty),
            unit_price=Decimal(price),
            amount=Decimal(amt),
        ))
    for code, sev, msg in issues or []:
        db.add(ValidationIssue(invoice_id=inv.id, code=code, severity=sev, message=msg, field="total"))
    db.flush()
    return inv


class NewFeaturesTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)

        def override_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_db
        self.client = TestClient(app)

    def tearDown(self) -> None:
        app.dependency_overrides.clear()
        self.engine.dispose()

    def _seed_analytics(self):
        with self.Session() as db:
            d1 = _make_doc(db, "inv1.pdf")
            _make_inv(
                db, d1, "INV-1", "2026-01-15", "Alpha Supply", "USD",
                "100.00", "10.00", "110.00", InvoiceStatus.ok.value,
                lines=[("Widget A", "2", "50.00", "100.00")],
            )
            d2 = _make_doc(db, "inv2.pdf", status=DocStatus.needs_review.value)
            _make_inv(
                db, d2, "INV-2", "2026-02-10", "Beta Corp", "USD",
                "200.00", "20.00", "220.00", InvoiceStatus.needs_review.value,
                lines=[("Service B", "1", "200.00", "200.00")],
                issues=[("TOTAL_MISMATCH", "error", "Total mismatch")],
            )
            d3 = _make_doc(db, "inv3.pdf")
            _make_inv(
                db, d3, "INV-3", "2026-02-20", "Euro Vendor", "EUR",
                "500.00", "100.00", "600.00", InvoiceStatus.approved.value,
                lines=[("Cloud Plan", "1", "500.00", "500.00")],
            )
            db.commit()

    def test_analytics_multi_currency_and_export(self):
        self._seed_analytics()
        r = self.client.get("/api/analytics")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["available_currencies"], ["EUR", "USD"])
        self.assertEqual(data["active_currency"], "USD")
        self.assertEqual(data["invoice_count"], 3)
        self.assertEqual(data["needs_review_count"], 1)
        by_cur = {t["currency"]: t for t in data["totals_by_currency"]}
        self.assertEqual(by_cur["USD"]["total"], "330.00")
        self.assertEqual(by_cur["EUR"]["total"], "600.00")
        self.assertEqual(data["issues_by_code"][0]["code"], "TOTAL_MISMATCH")
        # Executive dashboard expansion fields
        self.assertEqual(data["documents_by_type"][0]["file_type"], "pdf")
        self.assertEqual(data["documents_by_role"]["invoice"], 3)
        self.assertIn("verification_stats", data)
        self.assertIn("directory_stats", data)
        self.assertEqual(len(data["recent_invoices"]), 3)
        self.assertGreaterEqual(len(data["recent_activity"]), 3)
        self.assertEqual(len(data["top_customers"]), 1)
        self.assertEqual(data["top_customers"][0]["customer_name"], "Acme Robotics Inc.")

        # Export CSV
        csv_resp = self.client.get("/api/invoices/export?format=csv&currency=USD")
        self.assertEqual(csv_resp.status_code, 200)
        text = csv_resp.content.decode("utf-8-sig")
        self.assertIn("INV-1", text)
        self.assertIn("INV-2", text)
        self.assertNotIn("INV-3", text)

        # Export Excel (3 sheets)
        xlsx_resp = self.client.get("/api/invoices/export?format=xlsx")
        self.assertEqual(xlsx_resp.status_code, 200)
        wb = load_workbook(io.BytesIO(xlsx_resp.content))
        self.assertEqual(wb.sheetnames, ["Invoices", "Line Items", "Validation Issues"])
        self.assertEqual(wb["Invoices"].max_row, 4)  # header + 3 invoices
        self.assertEqual(wb["Line Items"].max_row, 4)
        self.assertEqual(wb["Validation Issues"].max_row, 2)

    def test_copilot_empty_fallback_and_hallucination_filter(self):
        # Empty workspace
        empty = self.client.post("/api/chat", json={"question": "What did we spend?"})
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.json()["mode"], "fallback")
        self.assertEqual(empty.json()["citations"], [])

        self._seed_analytics()
        # Deterministic fallback without LLM key
        with patch("app.services.copilot.llm_mod.get_llm", return_value=None):
            fb = self.client.post("/api/chat", json={"question": "Who are my top suppliers?"})
            self.assertEqual(fb.status_code, 200)
            body = fb.json()
            self.assertEqual(body["mode"], "fallback")
            self.assertIn("USD 330.00", body["answer"])
            self.assertGreater(len(body["citations"]), 0)

        # Mocked Gemini returns one valid doc_id and one hallucinated id -> hallucinated id must be dropped
        valid_id = fb.json()["citations"][0]["document_id"]

        class FakeLLM:
            def generate_json(self, prompt, text, schema, use_cache=False):
                return {
                    "answer": "Alpha Supply and Beta Corp are in USD.",
                    "cited_document_ids": [valid_id, "fake-hallucinated-id"],
                    "follow_up_questions": ["Show EUR invoices"],
                }

        with patch("app.services.copilot.llm_mod.get_llm", return_value=FakeLLM()):
            gm = self.client.post("/api/chat", json={"question": "Summarize USD suppliers"})
            self.assertEqual(gm.status_code, 200)
            gbody = gm.json()
            self.assertEqual(gbody["mode"], "gemini")
            self.assertEqual([c["document_id"] for c in gbody["citations"]], [valid_id])

    def test_role_tag_and_three_way_match_verdicts(self):
        with self.Session() as db:
            po = _make_doc(db, "po.pdf", role="purchase_order")
            _make_inv(db, po, "PO-10", "2026-03-01", "Hardware Ltd", "USD", "1000.00", "0.00", "1000.00",
                      lines=[("Laptop Pro", "10", "100.00", "1000.00")])

            rec_ok = _make_doc(db, "grn_ok.pdf", role="receipt")
            _make_inv(db, rec_ok, "GRN-10", "2026-03-03", "Hardware Ltd", "USD", "1000.00", "0.00", "1000.00",
                      lines=[("Laptop Pro", "10", "100.00", "1000.00")])

            inv_ok = _make_doc(db, "inv_ok.pdf", role="invoice")
            _make_inv(db, inv_ok, "INV-10", "2026-03-05", "Hardware Ltd", "USD", "1000.00", "0.00", "1000.00",
                      lines=[("Laptop Pro", "10", "100.00", "1000.00")])

            rec_short = _make_doc(db, "grn_short.pdf", role="receipt")
            _make_inv(db, rec_short, "GRN-11", "2026-03-03", "Hardware Ltd", "USD", "800.00", "0.00", "800.00",
                      lines=[("Laptop Pro", "8", "100.00", "800.00")])

            inv_over = _make_doc(db, "inv_over.pdf", role="invoice")
            _make_inv(db, inv_over, "INV-11", "2026-03-05", "Hardware Ltd", "USD", "1050.00", "0.00", "1050.00",
                      lines=[("Laptop Pro", "10", "105.00", "1050.00")])
            db.commit()
            ids = (po.id, rec_ok.id, inv_ok.id, rec_short.id, inv_over.id)

        po_id, rec_ok_id, inv_ok_id, rec_short_id, inv_over_id = ids

        # PATCH role
        rr = self.client.patch(f"/api/documents/{inv_ok_id}/role", json={"doc_role": "invoice"})
        self.assertEqual(rr.status_code, 200)
        self.assertEqual(rr.json()["doc_role"], "invoice")

        # Approved match
        m1 = self.client.post("/api/three-way-match", json={
            "po_document_id": po_id,
            "receipt_document_id": rec_ok_id,
            "invoice_document_id": inv_ok_id,
        })
        self.assertEqual(m1.status_code, 200)
        self.assertEqual(m1.json()["status"], "approved")

        # Blocked match (overbilled qty & higher unit price)
        m2 = self.client.post("/api/three-way-match", json={
            "po_document_id": po_id,
            "receipt_document_id": rec_short_id,
            "invoice_document_id": inv_over_id,
        })
        self.assertEqual(m2.status_code, 200)
        self.assertEqual(m2.json()["status"], "blocked")
        codes = {f["code"] for f in m2.json()["result"]["findings"]}
        self.assertIn("OVERBILLED_QTY", codes)
        self.assertIn("PRICE_VARIANCE", codes)
        self.assertIn("SHORT_DELIVERY", codes)

        # History endpoint
        hist = self.client.get("/api/three-way-match")
        self.assertEqual(hist.status_code, 200)
        self.assertEqual(len(hist.json()), 2)

    def test_saved_parties_and_catalog_crud(self):
        p = self.client.post("/api/parties", json={
            "role": "customer",
            "name": "Acme Robotics",
            "details": "55 Howard St",
            "default_currency": "usd",
        })
        self.assertEqual(p.status_code, 201)
        pid = p.json()["id"]
        self.assertEqual(p.json()["default_currency"], "USD")
        self.assertEqual(len(self.client.get("/api/parties?role=customer").json()), 1)
        self.assertEqual(self.client.delete(f"/api/parties/{pid}").status_code, 200)
        self.assertEqual(len(self.client.get("/api/parties").json()), 0)

        c = self.client.post("/api/catalog-items", json={
            "description": "UI/UX Design Sprint",
            "default_quantity": "2",
            "unit_price": "1500.50",
            "currency": "usd",
        })
        self.assertEqual(c.status_code, 201)
        cid = c.json()["id"]
        self.assertEqual(c.json()["unit_price"], "1500.50")
        self.assertEqual(len(self.client.get("/api/catalog-items").json()), 1)
        self.assertEqual(self.client.delete(f"/api/catalog-items/{cid}").status_code, 200)
        self.assertEqual(len(self.client.get("/api/catalog-items").json()), 0)

    def test_ai_invoice_design_endpoint(self):
        class FakeDesignerLLM:
            def generate_json(self, prompt, text, schema, use_cache=False, temperature=0.0):
                return {
                    "name": "Royal Gold Invoice",
                    "summary": "Navy and gold A4 invoice with clean table layout.",
                    "accent_color": "#b45309",
                    "html": (
                        "<!DOCTYPE html><html><head><script>alert(1)</script></head><body>"
                        "<table>{{#line_items}}<tr><td>{{description}}</td></tr>{{/line_items}}</table>"
                        "<p>Total: {{total}}</p></body></html>"
                    ),
                }

        with patch("app.services.invoice_designer.get_llm", return_value=FakeDesignerLLM()):
            resp = self.client.post(
                "/api/invoice-templates/ai-design",
                json={"prompt": "Luxury navy and gold invoice design", "style": "corporate"},
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["name"], "Royal Gold Invoice")
        self.assertEqual(body["accent_color"], "#b45309")
        self.assertIn("summary", body)
        self.assertIn("model", body)
        self.assertNotIn("<script", body["html"].lower())
        self.assertIn("{{#line_items}}", body["html"])
        self.assertIn("{{total}}", body["html"])

        with patch("app.services.invoice_designer.get_llm", return_value=None):
            no_key = self.client.post(
                "/api/invoice-templates/ai-design",
                json={"prompt": "Minimal invoice"},
            )
        self.assertEqual(no_key.status_code, 503)


if __name__ == "__main__":
    unittest.main()
