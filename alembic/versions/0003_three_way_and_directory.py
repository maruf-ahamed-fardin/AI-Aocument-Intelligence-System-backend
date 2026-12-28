"""Add documents.doc_role, three_way_matches, saved_parties, and saved_catalog_items.

Revision ID: 0003_three_way_and_directory
Revises: 0002_saved_invoice_templates
Create Date: 2026-12-28
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_three_way_and_directory"
down_revision: str | None = "0002_saved_invoice_templates"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("doc_role", sa.String(24), nullable=False, server_default="invoice"),
    )
    op.create_index("ix_documents_doc_role", "documents", ["doc_role"])

    op.create_table(
        "three_way_matches",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("po_document_id", sa.String(36), sa.ForeignKey("documents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("receipt_document_id", sa.String(36), sa.ForeignKey("documents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("invoice_document_id", sa.String(36), sa.ForeignKey("documents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("summary", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_three_way_matches_po_document_id", "three_way_matches", ["po_document_id"])
    op.create_index("ix_three_way_matches_receipt_document_id", "three_way_matches", ["receipt_document_id"])
    op.create_index("ix_three_way_matches_invoice_document_id", "three_way_matches", ["invoice_document_id"])

    op.create_table(
        "saved_parties",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("name", sa.String(512), nullable=False),
        sa.Column("details", sa.Text(), nullable=True),
        sa.Column("default_currency", sa.String(3), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_saved_parties_role", "saved_parties", ["role"])

    op.create_table(
        "saved_catalog_items",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("description", sa.String(500), nullable=False),
        sa.Column("default_quantity", sa.Numeric(18, 4), nullable=False, server_default="1"),
        sa.Column("unit_price", sa.Numeric(18, 4), nullable=False),
        sa.Column("currency", sa.String(3), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("saved_catalog_items")
    op.drop_index("ix_saved_parties_role", table_name="saved_parties")
    op.drop_table("saved_parties")
    op.drop_index("ix_three_way_matches_invoice_document_id", table_name="three_way_matches")
    op.drop_index("ix_three_way_matches_receipt_document_id", table_name="three_way_matches")
    op.drop_index("ix_three_way_matches_po_document_id", table_name="three_way_matches")
    op.drop_table("three_way_matches")
    op.drop_index("ix_documents_doc_role", table_name="documents")
    op.drop_column("documents", "doc_role")
