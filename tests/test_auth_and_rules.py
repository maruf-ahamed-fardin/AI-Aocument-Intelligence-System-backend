"""Tests for Auth, Workspaces, RBAC roles, Approval Threshold Rules, and Audit Logs."""
import unittest
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app
from app.models import DocStatus, Document, Invoice, InvoiceStatus


class AuthAndRulesTestCase(unittest.TestCase):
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

    def _seed_invoice(self, number: str, total: str, currency: str = "USD") -> str:
        with self.Session() as db:
            doc = Document(
                filename=f"{number}.pdf",
                stored_path=f"/tmp/{number}.pdf",
                file_type="pdf",
                mime_type="application/pdf",
                size_bytes=512,
                sha256="b" * 64,
                status=DocStatus.completed.value,
                progress=100.0,
            )
            db.add(doc)
            db.flush()
            inv = Invoice(
                document_id=doc.id,
                invoice_number=number,
                invoice_date="2026-12-01",
                supplier_name="Acme Vendor",
                customer_name="Client Co",
                subtotal=Decimal(total),
                tax=Decimal("0.00"),
                total=Decimal(total),
                currency=currency,
                extraction_method="llm",
                status=InvoiceStatus.ok.value,
            )
            db.add(inv)
            db.commit()
            return inv.id

    def test_auth_rbac_approval_rules_and_audit(self):
        # 1. Open mode before first user
        st = self.client.get("/api/auth/status")
        self.assertEqual(st.status_code, 200)
        self.assertFalse(st.json()["auth_enforced"])
        self.assertFalse(st.json()["has_users"])
        self.assertEqual(self.client.get("/api/documents").status_code, 200)

        # 2. Register initial Admin
        reg = self.client.post("/api/auth/register", json={
            "workspace_name": "Northstar Finance",
            "full_name": "Fardin Admin",
            "email": "admin@northstar.test",
            "password": "StrongPassword123!",
        })
        self.assertEqual(reg.status_code, 201)
        admin_token = reg.json()["access_token"]
        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        self.client.cookies.clear()

        # 3. Second public signup blocked (403)
        reg2 = self.client.post("/api/auth/register", json={
            "workspace_name": "Intruder Co",
            "full_name": "Mallory",
            "email": "mallory@evil.test",
            "password": "StrongPassword123!",
        })
        self.assertEqual(reg2.status_code, 403)

        # 4. Unauthenticated /api/documents now blocked (401)
        self.assertEqual(self.client.get("/api/documents").status_code, 401)
        self.assertEqual(self.client.get("/api/documents", headers=admin_headers).status_code, 200)

        # 5. Admin invites accountant & viewer
        acc = self.client.post("/api/team/members", headers=admin_headers, json={
            "full_name": "Rafi Accountant",
            "email": "rafi@northstar.test",
            "password": "AccountantPass123!",
            "role": "accountant",
        })
        self.assertEqual(acc.status_code, 201)

        vw = self.client.post("/api/team/members", headers=admin_headers, json={
            "full_name": "Sara Viewer",
            "email": "sara@northstar.test",
            "password": "ViewerPass123!",
            "role": "viewer",
        })
        self.assertEqual(vw.status_code, 201)

        acc_tok = self.client.post("/api/auth/login", json={
            "email": "rafi@northstar.test",
            "password": "AccountantPass123!",
        }).json()["access_token"]
        vw_tok = self.client.post("/api/auth/login", json={
            "email": "sara@northstar.test",
            "password": "ViewerPass123!",
        }).json()["access_token"]
        self.client.cookies.clear()
        acc_headers = {"Authorization": f"Bearer {acc_tok}"}
        vw_headers = {"Authorization": f"Bearer {vw_tok}"}

        # 6. Viewer can read, blocked on mutations (403)
        self.assertEqual(self.client.get("/api/analytics", headers=vw_headers).status_code, 200)
        self.assertEqual(self.client.get("/api/documents", headers=vw_headers).status_code, 200)
        self.assertEqual(
            self.client.post("/api/parties", headers=vw_headers, json={"role": "customer", "name": "Test"}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post("/api/invoice-templates/ai-design", headers=vw_headers, json={"prompt": "Minimal"}).status_code,
            403,
        )

        # 7. Approval threshold rule: require_admin_above = 500.00
        rule = self.client.post("/api/approval-rules", headers=admin_headers, json={
            "currency": "USD",
            "auto_approve_max_amount": "100.00",
            "require_admin_above": "500.00",
            "require_zero_issues": True,
            "enabled": True,
        })
        self.assertEqual(rule.status_code, 200)

        inv_small = self._seed_invoice("INV-SMALL", "200.00", "USD")
        inv_big = self._seed_invoice("INV-BIG", "1000.00", "USD")

        # Viewer cannot approve
        self.assertEqual(
            self.client.patch(f"/api/invoices/{inv_small}", headers=vw_headers, json={"approve": True}).status_code,
            403,
        )
        # Accountant can approve $200, blocked on $1000
        self.assertEqual(
            self.client.patch(f"/api/invoices/{inv_small}", headers=acc_headers, json={"approve": True}).status_code,
            200,
        )
        self.assertEqual(
            self.client.patch(f"/api/invoices/{inv_big}", headers=acc_headers, json={"approve": True}).status_code,
            403,
        )
        # Admin can approve $1000
        self.assertEqual(
            self.client.patch(f"/api/invoices/{inv_big}", headers=admin_headers, json={"approve": True}).status_code,
            200,
        )

        # 8. Audit log captured key actions
        logs = self.client.get("/api/audit-logs", headers=admin_headers)
        self.assertEqual(logs.status_code, 200)
        actions = {row["action"] for row in logs.json()}
        for expected in ("register", "login", "invite_user", "rule_update", "invoice_approve"):
            self.assertIn(expected, actions)


if __name__ == "__main__":
    unittest.main()
