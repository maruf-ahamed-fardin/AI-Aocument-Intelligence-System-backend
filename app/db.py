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
