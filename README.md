# AI Document Intelligence System — Backend

FastAPI + Celery + Redis + PostgreSQL (`pgvector`) + Gemini backend for extracting, validating,
cross-verifying, searching, and generating invoices, receipts, scanned PDFs, images, Excel, and CSV
files.

Companion frontend repository:
https://github.com/maruf-ahamed-fardin/AI-Aocument-Intelligence-System

**Core guarantee: it never invents values.** Every field the model returns must appear in the
original document text; anything ungrounded is discarded and flagged for human review.

| | |
| --- | --- |
| Architecture and design decisions | [docs/architecture.md](docs/architecture.md) |
| Database schema | [docs/database.md](docs/database.md) · DDL: [docs/schema.sql](docs/schema.sql) |
| Evaluation report (measured metrics) | [docs/evaluation_report.md](docs/evaluation_report.md) |
| AI prompts and AI-assisted development | [docs/AI_DISCLOSURE.md](docs/AI_DISCLOSURE.md) |
| API reference (live) | http://localhost:8000/docs (OpenAPI) |
| Prometheus metrics | http://localhost:8000/metrics |

## Measured highlights

Measured on a 28-file synthetic labeled dataset (35 invoices, 94 line items, 6 broken files) running
the full pipeline with `gemini-3.5-flash-lite` (see [docs/evaluation_report.md](docs/evaluation_report.md)):

- **100.0%** field accuracy across 8 fields (regex baseline: **78.2%**)
- **100.0%** document success rate (22/22 valid files) and **6/6** broken files handled cleanly
- **100.0%** line-item recall & precision (94 true items) and **3/3** injected errors caught by validation
- **2.43 s** median processing time per document (single-process inline mode)

## Quick start (Docker)

Requirements: Docker Desktop (Windows/macOS) or Docker Engine + Compose (Linux).

```bash
cp .env.example .env          # add your GEMINI_API_KEY in .env
docker compose up --build
```

* API + interactive docs: http://localhost:8000/docs
* Health: http://localhost:8000/health
* Metrics: http://localhost:8000/metrics

Services: `postgres` (`pgvector`), `redis`, `api`, `worker` (orchestration and extraction),
`worker-ocr` (CPU-bound OCR, scale with `docker compose up --scale worker-ocr=4`).

Run database migrations and tests:

```bash
alembic upgrade head
docker compose run --rm api pytest -q
```

## Local development (without Docker)

Python 3.12+. Without Postgres/Redis it uses SQLite and runs jobs inline:

```bash
python -m venv .venv && .venv/Scripts/activate      # Windows; Linux/macOS: source .venv/bin/activate
pip install -r requirements-dev.txt
set CELERY_EAGER=true                                # PowerShell: $env:CELERY_EAGER="true"; bash: export CELERY_EAGER=true
uvicorn app.main:app --reload --port 8000
pytest -q
```

Scanned documents need either Tesseract on the `PATH` (installed automatically in Docker) or a
`GEMINI_API_KEY` (vision fallback).

## Production hardening

- **Alembic migrations:** versioned schema history under `alembic/versions/` (`0001_initial_schema`, `0002_saved_invoice_templates`).
- **Storage abstraction (`app/storage.py`):** pluggable `LocalStorage` or `S3Storage` (AWS S3, MinIO, Cloudflare R2) controlled by `STORAGE_BACKEND`.
- **Redis sliding-window rate limiting (`app/security.py`):** shared across API replicas when Redis/Celery mode is active, with safe in-memory fallback in eager/local mode.
- **Observability (`app/observability.py`):** `X-Request-ID` correlation header, optional structured JSON logs (`LOG_FORMAT=json`), Prometheus `GET /metrics`, and optional Sentry SDK (`SENTRY_DSN`).
- **Safe HTML-to-PDF rendering (`app/services/invoice_pdf.py`):** renders sanitized custom HTML/CSS to vector A4 PDFs via `pymupdf.Story` (stripping scripts, event handlers, and external URLs) and stamps optional vector diagonal/framed watermarks.
- **CI:** GitHub Actions workflow (`.github/workflows/ci.yml`) runs `pytest -q` and builds the Docker image on push/PR.

## Configuration

All settings are environment variables (see [.env.example](.env.example)):

| Variable | Default | Purpose |
| --- | --- | --- |
| `GEMINI_API_KEY` | none | Enables LLM extraction, vision OCR fallback, and semantic embeddings |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Extraction model |
| `GEMINI_FAST_MODEL` | `gemini-3.1-flash-lite` | Vision OCR fallback model |
| `LLM_ENABLED` | `true` | `false` = regex extraction only, no data leaves the server |
| `API_KEY` | none | If set, every `/api` call requires `X-API-Key` |
| `CORS_ORIGINS` | `http://localhost:3000` | Allowed frontend origin(s) |
| `RATE_LIMIT_PER_MINUTE` | `120` | Per-client sliding-window request limit for `/api` |
| `STORAGE_BACKEND` | `local` | `local` (disk) or `s3` (S3-compatible object storage) |
| `S3_BUCKET` | none | Bucket name when `STORAGE_BACKEND=s3` |
| `S3_ENDPOINT_URL` | none | Optional endpoint URL for MinIO / R2 / custom S3 |
| `LOG_FORMAT` | `text` | `text` or `json` structured logging |
| `SENTRY_DSN` | none | Enables Sentry error and trace reporting when `sentry-sdk` is installed |
| `OCR_MIN_CONFIDENCE` | `60` | Below this Tesseract confidence, the vision fallback runs |
| `PAGE_BATCH_SIZE` | `20` | Pages per OCR job for large PDFs |
| `MAX_UPLOAD_MB` | `200` | Per-file upload limit |

## API overview

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/documents` | Upload one or more files (multipart field `files`) |
| GET | `/api/documents` | List, filter by status / type / filename |
| GET | `/api/documents/{id}` | Status, progress, processing history |
| GET | `/api/documents/{id}/results` | Extracted invoices, line items, issues, corrections |
| GET | `/api/documents/{id}/pages` | Text per page/sheet and extraction method |
| GET | `/api/documents/{id}/file` | Original file stream |
| POST | `/api/documents/{id}/reprocess` | Re-run processing |
| POST | `/api/jobs/reprocess-failed` | Re-queue every failed document |
| GET / PATCH | `/api/invoices/{id}` | Read / correct fields and line items, approve |
| POST | `/api/invoices/generate` | Render vector A4 PDF (download or save directly to documents, supports sanitized HTML & vector watermarks) |
| GET / POST / PATCH / DELETE | `/api/invoice-templates` | Persist, update, set default, and delete custom invoice designs |
| GET | `/api/search` | `q`, `mode=keyword\|semantic\|hybrid`, supplier, customer, status, currency, date and amount ranges |
| POST / GET | `/api/cross-verify` | Compare two processed documents / list previous comparisons |
| GET | `/api/stats` | Dashboard summary counts |
| GET | `/health` | Service readiness and engine status |
| GET | `/metrics` | Prometheus metrics exposition |

## Project structure

```
app/
  api.py              REST endpoints
  worker.py           Celery tasks (fan-out OCR, finalize)
  models.py           SQLAlchemy models (documents, invoices, chunks, saved templates)
  schemas.py          Pydantic v2 request/response contracts
  security.py         API key auth, Request ID middleware, Redis rate limiting, security headers
  observability.py    JSON logging, request correlation, Prometheus metrics, Sentry hook
  storage.py          Pluggable LocalStorage / S3Storage layer
  pipeline/           detect, pdf, ocr, spreadsheet, segment, extract, normalize, validate,
                      crossverify, embed, llm (Gemini client with retries and cache)
  services/           processing, search, review, invoice_pdf (vector A4 + HTML-to-PDF + watermark)
alembic/              Versioned database migrations
prompts/extraction.md LLM extraction prompt
evaluation/           Synthetic data generator, labeled dataset builder, evaluation + report
tests/                Pytest suite
docs/                 Architecture, schema, evaluation report, AI disclosure
```
