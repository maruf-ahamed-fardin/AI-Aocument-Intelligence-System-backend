"""Tests for Phase 2: Payment tracking (partial/paid/overdue) and public share links."""
import unittest
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app
from app.models import DocStatus, Document, Invoice, InvoiceStatus


class PaymentsAndShareTestCase(unittest.TestCase):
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

    def _seed_invoice(self, number: str, total: str, due_date: str | None = None) -> str:
        with self.Session() as db:
            doc = Document(
                filename=f"{number}.pdf",
                stored_path=f"/tmp/{number}.pdf",
                file_type="pdf",
                mime_type="application/pdf",
                size_bytes=512,
                sha256="c" * 64,
                status=DocStatus.completed.value,
                progress=100.0,
            )
            db.add(doc)
            db.flush()
            inv = Invoice(
                document_id=doc.id,
                invoice_number=number,
                invoice_date="2026-01-01",
                due_date=due_date,
                supplier_name="Northstar Studio",
                customer_name="Acme Inc.",
                subtotal=Decimal(total),
                tax=Decimal("0.00"),
                total=Decimal(total),
                currency="USD",
                extraction_method="llm",
                status=InvoiceStatus.ok.value,
            )
            db.add(inv)
            db.commit()
            return inv.id

    def test_payment_lifecycle_overdue_and_share_links(self):
        inv_id = self._seed_invoice("INV-PAY-1", "1000.00", due_date="2025-01-01")

        # Analytics should flag overdue invoice
        an = self.client.get("/api/analytics")
        self.assertEqual(an.status_code, 200)
        ps = an.json()["payment_stats"]
        self.assertEqual(ps["overdue_count"], 1)
        self.assertEqual(ps["overdue_total"], "1000.00")

        # Partial payment
        p1 = self.client.patch(f"/api/invoices/{inv_id}/payment", json={"amount_paid": "400.00"})
        self.assertEqual(p1.status_code, 200)
        self.assertEqual(p1.json()["amount_paid"], "400.00")
        self.assertEqual(p1.json()["balance_due"], "600.00")
        # Still overdue because due date is in the past and not fully paid
        self.assertEqual(p1.json()["payment_status"], "overdue")

        # Update due date to future -> becomes "partial"
        p2 = self.client.patch(f"/api/invoices/{inv_id}/payment", json={"due_date": "2099-12-31"})
        self.assertEqual(p2.status_code, 200)
        self.assertEqual(p2.json()["payment_status"], "partial")

        # Mark Paid -> full amount settled, balance 0.00, paid_at set
        p3 = self.client.patch(f"/api/invoices/{inv_id}/payment", json={"payment_status": "paid"})
        self.assertEqual(p3.status_code, 200)
        self.assertEqual(p3.json()["payment_status"], "paid")
        self.assertEqual(p3.json()["amount_paid"], "1000.00")
        self.assertEqual(p3.json()["balance_due"], "0.00")
        self.assertIsNotNone(p3.json()["paid_at"])

        # Share link create -> public view -> revoke -> 404
        sh = self.client.post(f"/api/invoices/{inv_id}/share")
        self.assertEqual(sh.status_code, 200)
        token = sh.json()["share_token"]
        self.assertTrue(len(token) >= 16)

        pub = self.client.get(f"/api/share/{token}")
        self.assertEqual(pub.status_code, 200)
        self.assertEqual(pub.json()["invoice_number"], "INV-PAY-1")
        self.assertEqual(pub.json()["payment_status"], "paid")

        rev = self.client.delete(f"/api/invoices/{inv_id}/share")
        self.assertEqual(rev.status_code, 200)
        self.assertEqual(self.client.get(f"/api/share/{token}").status_code, 404)

    def test_viewer_blocked_from_payment_and_share_mutations(self):
        inv_id = self._seed_invoice("INV-RBAC-1", "500.00")
        reg = self.client.post("/api/auth/register", json={
            "workspace_name": "Pay Test Co",
            "full_name": "Admin",
            "email": "admin@pay.test",
            "password": "StrongPassword123!",
        })
        admin_h = {"Authorization": f"Bearer {reg.json()['access_token']}"}
        self.client.post("/api/team/members", headers=admin_h, json={
            "full_name": "Viewer",
            "email": "viewer@pay.test",
            "password": "ViewerPassword123!",
            "role": "viewer",
        })
        vw_tok = self.client.post("/api/auth/login", json={
            "email": "viewer@pay.test",
            "password": "ViewerPassword123!",
        }).json()["access_token"]
        self.client.cookies.clear()
        vw_h = {"Authorization": f"Bearer {vw_tok}"}

        self.assertEqual(
            self.client.patch(f"/api/invoices/{inv_id}/payment", headers=vw_h, json={"payment_status": "paid"}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(f"/api/invoices/{inv_id}/share", headers=vw_h).status_code,
            403,
        )


if __name__ == "__main__":
    unittest.main()
