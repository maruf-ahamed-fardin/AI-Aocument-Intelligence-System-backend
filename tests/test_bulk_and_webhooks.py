"""Tests for Phase 4: Bulk multi-select actions, QuickBooks/Xero accounting exports, and HMAC webhooks."""
import io
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app
from app.models import DocStatus, Document, Invoice, InvoiceStatus, LineItem
from app.services.webhooks import sign_payload


class BulkAndWebhooksTestCase(unittest.TestCase):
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

    def _seed_doc(self, hash_char: str, number: str, total: str, supplier: str = "Global Tech") -> str:
        with self.Session() as db:
            doc = Document(
                filename=f"{number}.pdf",
                stored_path=f"/tmp/nonexistent-{number}.pdf",
                file_type="pdf",
                mime_type="application/pdf",
                size_bytes=512,
                sha256=hash_char * 64,
                status=DocStatus.needs_review.value,
                progress=100.0,
            )
            db.add(doc)
            db.flush()
            inv = Invoice(
                document_id=doc.id,
                invoice_number=number,
                invoice_date="2026-04-01",
                due_date="2026-04-15",
                supplier_name=supplier,
                customer_name="DocDesk Org",
                subtotal=Decimal(total),
                tax=Decimal("0.00"),
                total=Decimal(total),
                currency="USD",
                extraction_method="llm",
                status=InvoiceStatus.needs_review.value,
            )
            inv.line_items = [
                LineItem(
                    position=1,
                    description="Cloud Subscription",
                    quantity=Decimal("1"),
                    unit_price=Decimal(total),
                    amount=Decimal(total),
                )
            ]
            db.add(inv)
            db.commit()
            return doc.id

    def test_bulk_approve_respects_rbac_threshold_and_bulk_paid_and_delete(self):
        doc_a = self._seed_doc("a", "BULK-500", "500.00")
        doc_b = self._seed_doc("b", "BULK-2500", "2500.00")

        # Register Admin
        reg = self.client.post("/api/auth/register", json={
            "workspace_name": "Bulk Corp",
            "full_name": "Boss Admin",
            "email": "boss@bulk.test",
            "password": "password123",
        })
        self.assertEqual(reg.status_code, 201)
        admin_tok = reg.json()["access_token"]
        admin_hdr = {"Authorization": f"Bearer {admin_tok}"}

        # Create Accountant
        acc = self.client.post("/api/team/members", headers=admin_hdr, json={
            "full_name": "Acc User",
            "email": "acc@bulk.test",
            "password": "password123",
            "role": "accountant",
        })
        self.assertEqual(acc.status_code, 201)
        acc_login = self.client.post("/api/auth/login", json={
            "email": "acc@bulk.test",
            "password": "password123",
        })
        acc_hdr = {"Authorization": f"Bearer {acc_login.json()['access_token']}"}

        # Rule: Admin required above 1000.00 USD
        rule = self.client.post("/api/approval-rules", headers=admin_hdr, json={
            "currency": "USD",
            "auto_approve_max_amount": None,
            "require_admin_above": "1000.00",
            "require_zero_issues": True,
            "enabled": True,
        })
        self.assertEqual(rule.status_code, 200)

        # Accountant bulk approve -> doc_a approved, doc_b skipped!
        r1 = self.client.post("/api/documents/bulk", headers=acc_hdr, json={
            "document_ids": [doc_a, doc_b],
            "action": "approve",
        })
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()["affected"], 1)
        self.assertEqual(r1.json()["skipped"], 1)
        self.assertEqual(len(r1.json()["errors"]), 1)

        # Admin bulk approve doc_b -> succeeds
        r2 = self.client.post("/api/documents/bulk", headers=admin_hdr, json={
            "document_ids": [doc_b],
            "action": "approve",
        })
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["affected"], 1)
        self.assertEqual(r2.json()["skipped"], 0)

        # Mark both paid
        r3 = self.client.post("/api/documents/bulk", headers=admin_hdr, json={
            "document_ids": [doc_a, doc_b],
            "action": "mark_paid",
        })
        self.assertEqual(r3.status_code, 200)
        self.assertEqual(r3.json()["affected"], 2)

        # Bulk exports: xlsx, quickbooks_csv, xero_csv
        ex_xl = self.client.post("/api/documents/bulk-export", headers=admin_hdr, json={
            "document_ids": [doc_a, doc_b],
            "format": "xlsx",
        })
        self.assertEqual(ex_xl.status_code, 200)
        wb = load_workbook(io.BytesIO(ex_xl.content))
        self.assertIn("Invoices", wb.sheetnames)
        self.assertEqual(wb["Invoices"].max_row, 3)

        ex_qb = self.client.post("/api/documents/bulk-export", headers=admin_hdr, json={
            "document_ids": [doc_a],
            "format": "quickbooks_csv",
        })
        self.assertEqual(ex_qb.status_code, 200)
        self.assertIn("*BillNo", ex_qb.content.decode("utf-8-sig"))

        ex_xr = self.client.post("/api/documents/bulk-export", headers=admin_hdr, json={
            "document_ids": [doc_a],
            "format": "xero_csv",
        })
        self.assertEqual(ex_xr.status_code, 200)
        self.assertIn("*ContactName", ex_xr.content.decode("utf-8-sig"))

        # Bulk delete doc_a
        r4 = self.client.post("/api/documents/bulk", headers=admin_hdr, json={
            "document_ids": [doc_a],
            "action": "delete",
        })
        self.assertEqual(r4.status_code, 200)
        self.assertEqual(r4.json()["affected"], 1)
        self.assertEqual(self.client.get(f"/api/documents/{doc_a}", headers=admin_hdr).status_code, 404)

    def test_webhooks_crud_hmac_signature_and_accounting_export(self):
        self._seed_doc("x", "ACC-1", "250.00", supplier="Vertex Cloud")

        # SSRF metadata URL rejected
        bad = self.client.post("/api/webhooks", json={
            "name": "Bad Hook",
            "url": "http://169.254.169.254/latest/meta-data",
            "events": ["invoice.approved"],
        })
        self.assertEqual(bad.status_code, 422)

        # Create valid webhook
        created = self.client.post("/api/webhooks", json={
            "name": "ERP Sync",
            "url": "https://hooks.example.test/docdesk",
            "events": ["invoice.processed", "invoice.approved", "invoice.paid"],
        })
        self.assertEqual(created.status_code, 201)
        ep = created.json()
        self.assertTrue(ep["secret"].startswith("whsec_"))
        self.assertIn("...", ep["secret_preview"])
        secret = ep["secret"]
        ep_id = ep["id"]

        captured = {}

        def fake_post(url, content, headers, timeout):
            captured["url"] = url
            captured["content"] = content
            captured["headers"] = headers
            return SimpleNamespace(status_code=200)

        with patch("app.services.webhooks._default_http_post", side_effect=fake_post):
            t_res = self.client.post(f"/api/webhooks/{ep_id}/test")
        self.assertEqual(t_res.status_code, 200)
        self.assertTrue(t_res.json()["ok"])
        self.assertEqual(t_res.json()["status_code"], 200)
        self.assertEqual(captured["headers"]["X-DocDesk-Event"], "webhook.test")
        expected_sig = sign_payload(secret, captured["content"])
        self.assertEqual(captured["headers"]["X-DocDesk-Signature"], expected_sig)

        # Delivery log recorded
        dels = self.client.get("/api/webhooks/deliveries")
        self.assertEqual(dels.status_code, 200)
        self.assertEqual(len(dels.json()), 1)
        self.assertEqual(dels.json()[0]["endpoint_name"], "ERP Sync")

        # Accounting exports
        qb = self.client.get("/api/accounting/export", params={"format": "quickbooks_csv"})
        self.assertEqual(qb.status_code, 200)
        self.assertIn("*BillNo", qb.content.decode("utf-8-sig"))
        self.assertIn("Vertex Cloud", qb.content.decode("utf-8-sig"))

        xr = self.client.get("/api/accounting/export", params={"format": "xero_csv"})
        self.assertEqual(xr.status_code, 200)
        self.assertIn("*ContactName", xr.content.decode("utf-8-sig"))
        self.assertIn("Vertex Cloud", xr.content.decode("utf-8-sig"))


if __name__ == "__main__":
    unittest.main()
