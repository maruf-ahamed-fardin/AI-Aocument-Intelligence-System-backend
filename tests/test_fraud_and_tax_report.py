"""Tests for Phase 3: Fraud Guard (near-duplicates & price spikes) and Tax/VAT Reports (JSON/PDF/XLSX)."""
import io
import unittest
from decimal import Decimal

import pymupdf
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app
from app.models import DocStatus, Document, Invoice, InvoiceStatus, LineItem
from app.pipeline.validate import needs_review
from app.services.fraud import near_duplicate_issues, price_spike_issues


class FraudAndTaxReportTestCase(unittest.TestCase):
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

    def _seed_invoice(
        self,
        *,
        hash_char: str,
        number: str,
        inv_date: str,
        supplier: str,
        currency: str,
        subtotal: str,
        tax: str,
        total: str,
        items: list[tuple[str, str, str, str]] | None = None,
    ) -> tuple[str, str]:
        with self.Session() as db:
            doc = Document(
                filename=f"{number}.pdf",
                stored_path=f"/tmp/{number}.pdf",
                file_type="pdf",
                mime_type="application/pdf",
                size_bytes=1024,
                sha256=hash_char * 64,
                status=DocStatus.completed.value,
                progress=100.0,
            )
            db.add(doc)
            db.flush()
            inv = Invoice(
                document_id=doc.id,
                invoice_number=number,
                invoice_date=inv_date,
                supplier_name=supplier,
                customer_name="DocDesk Client",
                subtotal=Decimal(subtotal),
                tax=Decimal(tax),
                total=Decimal(total),
                currency=currency,
                extraction_method="llm",
                status=InvoiceStatus.ok.value,
            )
            if items:
                inv.line_items = [
                    LineItem(
                        position=idx,
                        description=desc,
                        quantity=Decimal(qty),
                        unit_price=Decimal(up),
                        amount=Decimal(amt),
                    )
                    for idx, (desc, qty, up, amt) in enumerate(items, start=1)
                ]
            db.add(inv)
            db.commit()
            return doc.id, inv.id

    def test_near_duplicate_and_price_spike_detection(self):
        self._seed_invoice(
            hash_char="a",
            number="INV-101",
            inv_date="2026-03-01",
            supplier="Acme Logistics",
            currency="USD",
            subtotal="100.00",
            tax="15.00",
            total="115.00",
            items=[("Express Freight", "1", "100.00", "100.00")],
        )
        doc_b, _ = self._seed_invoice(
            hash_char="b",
            number="INV-101-COPY",
            inv_date="2026-03-03",
            supplier="Acme Logistics LLC",
            currency="USD",
            subtotal="100.00",
            tax="15.00",
            total="115.00",
            items=[("Express Freight", "1", "100.00", "100.00")],
        )
        doc_c, _ = self._seed_invoice(
            hash_char="c",
            number="INV-202",
            inv_date="2026-03-20",
            supplier="Acme Logistics",
            currency="USD",
            subtotal="145.00",
            tax="21.75",
            total="166.75",
            items=[("Express Freight", "1", "145.00", "145.00")],
        )

        # Direct pipeline helper checks
        with self.Session() as db:
            nd = near_duplicate_issues(
                db, "new-doc-x", "Acme Logistics LLC", Decimal("115.00"), "USD", "2026-03-04", "INV-999"
            )
            self.assertEqual(len(nd), 1)
            self.assertEqual(nd[0]["code"], "POSSIBLE_DUPLICATE")
            self.assertTrue(needs_review(nd))

            ps = price_spike_issues(
                db, "new-doc-y", "Acme Logistics", "USD",
                [{"position": 1, "description": "Express Freight", "unit_price": Decimal("145.00")}],
                Decimal("166.75"),
            )
            self.assertEqual(len(ps), 1)
            self.assertEqual(ps[0]["code"], "PRICE_SPIKE")
            self.assertTrue(needs_review(ps))

        # Workspace anomalies API check
        res = self.client.get("/api/anomalies", params={"currency": "USD"})
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertGreaterEqual(body["near_duplicate_count"], 1)
        self.assertGreaterEqual(body["price_spike_count"], 1)
        kinds = {item["kind"] for item in body["items"]}
        self.assertIn("near_duplicate", kinds)
        self.assertIn("price_spike", kinds)
        docs_flagged = {item["document_id"] for item in body["items"]}
        self.assertIn(doc_b, docs_flagged)
        self.assertIn(doc_c, docs_flagged)

    def test_tax_summary_json_pdf_and_xlsx(self):
        # Two USD invoices across two suppliers & two months
        self._seed_invoice(
            hash_char="1",
            number="TAX-USD-1",
            inv_date="2026-01-10",
            supplier="Alpha Cloud",
            currency="USD",
            subtotal="200.00",
            tax="30.00",
            total="230.00",
        )
        self._seed_invoice(
            hash_char="2",
            number="TAX-USD-2",
            inv_date="2026-02-15",
            supplier="Beta Freight",
            currency="USD",
            subtotal="300.00",
            tax="45.00",
            total="345.00",
        )
        # Separate BDT invoice — must NOT contaminate USD totals
        self._seed_invoice(
            hash_char="3",
            number="TAX-BDT-1",
            inv_date="2026-02-18",
            supplier="Dhaka Telecom",
            currency="BDT",
            subtotal="10000.00",
            tax="1500.00",
            total="11500.00",
        )

        # JSON summary scoped to USD
        res = self.client.get("/api/reports/tax-summary", params={"currency": "USD"})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["active_currency"], "USD")
        self.assertEqual(data["invoice_count"], 2)
        self.assertEqual(data["taxed_invoice_count"], 2)
        self.assertEqual(data["subtotal"], "500.00")
        self.assertEqual(data["tax"], "75.00")
        self.assertEqual(data["total"], "575.00")
        self.assertEqual(data["effective_tax_rate_pct"], "15.00")
        self.assertEqual(len(data["by_supplier"]), 2)
        self.assertEqual(len(data["by_month"]), 2)
        self.assertEqual({c["currency"] for c in data["by_currency"]}, {"USD", "BDT"})

        # Vector PDF export
        pdf_res = self.client.get("/api/reports/tax-summary/export", params={"format": "pdf", "currency": "USD"})
        self.assertEqual(pdf_res.status_code, 200)
        self.assertIn("application/pdf", pdf_res.headers["content-type"])
        self.assertTrue(pdf_res.content.startswith(b"%PDF-"))
        pdf_doc = pymupdf.open(stream=pdf_res.content, filetype="pdf")
        self.assertGreaterEqual(pdf_doc.page_count, 1)
        pdf_doc.close()

        # Styled XLSX export
        xl_res = self.client.get("/api/reports/tax-summary/export", params={"format": "xlsx", "currency": "USD"})
        self.assertEqual(xl_res.status_code, 200)
        wb = load_workbook(io.BytesIO(xl_res.content))
        self.assertEqual(wb.sheetnames, ["Summary by Supplier", "Monthly Tax", "Tax Invoice Ledger"])
        self.assertEqual(wb["Summary by Supplier"]["A4"].value, "TOTAL")


if __name__ == "__main__":
    unittest.main()
