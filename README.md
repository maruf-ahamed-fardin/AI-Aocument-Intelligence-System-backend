# AI Document Intelligence System — Backend

FastAPI + Celery + Redis + PostgreSQL (`pgvector`) + Gemini backend for extracting, validating,
cross-verifying, and searching invoices, receipts, scanned PDFs, images, Excel, and CSV files.

Companion frontend repository:
https://github.com/maruf-ahamed-fardin/AI-Aocument-Intelligence-System

**Key property: it never invents values.** Every value the model returns must be found in the
document text; anything that cannot be found is discarded and flagged.

| | |
| --- | --- |
| Architecture and design decisions | [docs/architecture.md](docs/architecture.md) |
| Database schema | [docs/database.md](docs/database.md) · DDL: [docs/schema.sql](docs/schema.sql) |
| Evaluation report (measured metrics) | [docs/evaluation_report.md](docs/evaluation_report.md) |
| AI prompts and AI-assisted development | [docs/AI_DISCLOSURE.md](docs/AI_DISCLOSURE.md) |
| API reference (live) | http://localhost:8000/docs (OpenAPI) |

## Quick start (Docker)

Requirements: Docker Desktop (Windows/macOS) or Docker Engine + Compose (Linux).

```bash
cp .env.example .env          # then put your GEMINI_API_KEY in .env
docker compose up --build
```

* API + interactive docs: http://localhost:8000/docs
* Health: http://localhost:8000/health

Services: `postgres` (pgvector), `redis`, `api`, `worker` (orchestration and extraction),
`worker-ocr` (OCR, scale with `docker compose up --scale worker-ocr=4`).

Run the tests inside the container:

```bash
docker compose run --rm api pytest -q
```

## Local development (without Docker)

Python 3.12+. Without Postgres/Redis it uses SQLite and runs jobs inline:

```bash
python -m venv .venv && .venv/Scripts/activate      # Windows; on Linux/macOS: source .venv/bin/activate
pip install -r requirements-dev.txt
set CELERY_EAGER=true                                # PowerShell: $env:CELERY_EAGER="true"; bash: export CELERY_EAGER=true
uvicorn app.main:app --reload --port 8000
pytest -q
```

Scanned documents need either Tesseract on the PATH (installed automatically in Docker) or a
`GEMINI_API_KEY` (vision fallback).

## Configuration

All settings are environment variables (see [.env.example](.env.example)); the main ones:

| Variable | Default | Purpose |
| --- | --- | --- |
| `GEMINI_API_KEY` | none | Enables LLM extraction, vision OCR fallback and semantic embeddings |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Extraction model |
| `GEMINI_FAST_MODEL` | `gemini-3.1-flash-lite` | Vision OCR fallback model |
| `LLM_ENABLED` | `true` | `false` = regex extraction only, no data leaves the server |
| `API_KEY` | none | If set, every `/api` call needs `X-API-Key` |
| `CORS_ORIGINS` | `http://localhost:3000` | Allowed frontend origin(s) |
| `OCR_MIN_CONFIDENCE` | `60` | Below this Tesseract confidence, the vision fallback is tried |
| `PAGE_BATCH_SIZE` | `20` | Pages per OCR job for large PDFs |
| `MAX_UPLOAD_MB` | `200` | Per-file upload limit |

## API overview

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/documents` | Upload one or more files (multipart field `files`) |
| GET | `/api/documents` | List, filter by status / type / filename |
| GET | `/api/documents/{id}` | Status, progress, processing history |
| GET | `/api/documents/{id}/results` | Extracted invoices, line items, issues, corrections |
| GET | `/api/documents/{id}/pages` | Text per page/sheet and how it was obtained |
| GET | `/api/documents/{id}/file` | Original file |
| POST | `/api/documents/{id}/reprocess` | Re-run processing |
| POST | `/api/jobs/reprocess-failed` | Re-queue every failed document |
| GET / PATCH | `/api/invoices/{id}` | Read / correct fields and line items, approve |
| GET | `/api/search` | `q`, `mode=keyword\|semantic\|hybrid`, supplier, customer, status, currency, date and amount ranges |
| POST / GET | `/api/cross-verify` | Compare two documents / list previous comparisons |
| GET | `/api/stats` | Counts for the dashboard |

## Project structure

```
app/
  api.py              REST endpoints
  worker.py           Celery tasks (fan-out OCR, finalize)
  models.py           SQLAlchemy models (schema)
  pipeline/           detect, pdf, ocr, spreadsheet, segment, extract, normalize, validate,
                      crossverify, embed, llm (Gemini client with retries and cache)
  services/           processing (orchestration), search, review (corrections)
prompts/extraction.md LLM extraction prompt
evaluation/           synthetic data generator, labeled dataset builder, evaluation + report
tests/                pytest suite
docs/                 architecture, schema, evaluation report, AI disclosure
docker-compose.yml
```
