from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


_settings = get_settings()
_connect_args = {"check_same_thread": False} if _settings.database_url.startswith("sqlite") else {}
engine = create_engine(_settings.database_url, connect_args=_connect_args, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db() -> None:
    from app import models  # noqa: F401  (register tables)

    if _settings.is_postgres:
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    Base.metadata.create_all(engine)
    # Idempotent upgrade for existing databases missing documents.doc_role.
    cols = {c["name"] for c in inspect(engine).get_columns("documents")}
    if "doc_role" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE documents ADD COLUMN doc_role VARCHAR(24) NOT NULL DEFAULT 'invoice'"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_documents_doc_role ON documents (doc_role)"))
    # Idempotent upgrade for existing databases missing invoice payment & share columns.
    inv_cols = {c["name"] for c in inspect(engine).get_columns("invoices")}
    inv_alters = [
        ("due_date", "ALTER TABLE invoices ADD COLUMN due_date VARCHAR(10)"),
        ("payment_status", "ALTER TABLE invoices ADD COLUMN payment_status VARCHAR(16) NOT NULL DEFAULT 'unpaid'"),
        ("amount_paid", "ALTER TABLE invoices ADD COLUMN amount_paid NUMERIC(18, 4) NOT NULL DEFAULT 0"),
        ("paid_at", "ALTER TABLE invoices ADD COLUMN paid_at DATETIME"),
        ("share_token", "ALTER TABLE invoices ADD COLUMN share_token VARCHAR(64)"),
    ]
    missing_inv = [stmt for col, stmt in inv_alters if col not in inv_cols]
    if missing_inv:
        with engine.begin() as conn:
            for stmt in missing_inv:
                if "paid_at" in stmt and _settings.is_postgres:
                    stmt = "ALTER TABLE invoices ADD COLUMN paid_at TIMESTAMPTZ"
                conn.execute(text(stmt))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_invoices_due_date ON invoices (due_date)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_invoices_payment_status ON invoices (payment_status)"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_invoices_share_token ON invoices (share_token)"))
    if _settings.is_postgres:
        with engine.begin() as conn:
            # Full-text index used by keyword search.
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_text_chunks_fts ON text_chunks "
                "USING gin (to_tsvector('english', content))"
            ))
            # Approximate nearest-neighbour index for semantic search.
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_text_chunks_embedding ON text_chunks "
                "USING hnsw (embedding vector_cosine_ops)"
            ))


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
