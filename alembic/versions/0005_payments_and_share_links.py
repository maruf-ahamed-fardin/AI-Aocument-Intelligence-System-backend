"""Add payment tracking and shareable client link columns to invoices.

Revision ID: 0005_payments_and_share_links
Revises: 0004_auth_and_approval_rules
Create Date: 2026-12-29
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_payments_and_share_links"
down_revision: str | None = "0004_auth_and_approval_rules"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("invoices", sa.Column("due_date", sa.String(10), nullable=True))
    op.add_column("invoices", sa.Column("payment_status", sa.String(16), nullable=False, server_default="unpaid"))
    op.add_column("invoices", sa.Column("amount_paid", sa.Numeric(18, 4), nullable=False, server_default="0"))
    op.add_column("invoices", sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("invoices", sa.Column("share_token", sa.String(64), nullable=True))
    op.create_index("ix_invoices_due_date", "invoices", ["due_date"])
    op.create_index("ix_invoices_payment_status", "invoices", ["payment_status"])
    op.create_index("ix_invoices_share_token", "invoices", ["share_token"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_invoices_share_token", table_name="invoices")
    op.drop_index("ix_invoices_payment_status", table_name="invoices")
    op.drop_index("ix_invoices_due_date", table_name="invoices")
    op.drop_column("invoices", "share_token")
    op.drop_column("invoices", "paid_at")
    op.drop_column("invoices", "amount_paid")
    op.drop_column("invoices", "payment_status")
    op.drop_column("invoices", "due_date")
