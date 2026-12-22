# Backend — Document to Data Platform API

FastAPI service that extracts structured, validated data from uploaded
documents using **Google Gemini**, with deterministic normalization and
agentic validation around the model output.

- **File upload** (`POST /extract/file`): PDF, DOCX, TXT, MD, CSV,
  PNG/JPG/WebP up to 10 MB. PDFs are parsed for text/page count (pypdf)
  and also sent to Gemini as inline multimodal data; images go inline;
  DOCX/TXT/CSV are parsed to text server-side.
- **Raw text** (`POST /extract`) for API consumers.
- **Schemas:** `private_markets_holding`, `invoice`, `loan_term_sheet`,
  plus per-request custom fields (extend a built-in schema or define a
  `custom` one).
- **Credentials, auto-detected:** `GEMINI_API_KEY` (AI Studio) or
  `GOOGLE_SERVICE_ACCOUNT_JSON` (Vertex AI, OAuth2 via google-auth).
  With neither set, extraction returns **503** — results are never faked.
  A deterministic extractor exists only behind `ALLOW_DEMO_MODE=true`
  for local development/tests.

## Run locally

```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

GEMINI_API_KEY=... uvicorn app.main:app --reload --port 8000
# or: GOOGLE_SERVICE_ACCOUNT_JSON='{"type":"service_account",...}' \
#       uvicorn app.main:app --reload --port 8000
```

Interactive API docs: <http://localhost:8000/docs>

With Docker (binds `$PORT`, default 8000 — as on Render):

```bash
cd backend
docker build -t document-to-data-api .
docker run --rm -p 8000:8000 -e GEMINI_API_KEY=... document-to-data-api
```

## API examples

```bash
# Health: engine configured? which credential route? which model?
curl http://localhost:8000/health
# {"status":"ok","engine_configured":true,
#  "credential_route":"vertex_service_account","model":"gemini-2.5-flash",...}

# Available extraction schemas
curl http://localhost:8000/schemas

# Upload a document
curl -X POST http://localhost:8000/extract/file \
  -F file=@../sample_data/private_markets_holding.txt \
  -F schema_id=private_markets_holding

# Upload with custom fields added to a built-in schema
curl -X POST http://localhost:8000/extract/file \
  -F file=@statement.pdf \
  -F schema_id=invoice \
  -F 'custom_fields=[{"name":"po_number","label":"PO Number","type":"string"}]'

# Fully custom schema from raw text
curl -X POST http://localhost:8000/extract \
  -H "Content-Type: application/json" \
  -d '{"schema_id": "custom",
       "custom_fields": [{"name": "vendor", "type": "string", "required": true},
                          {"name": "total_amount", "label": "Total", "type": "number"}],
       "document_text": "Vendor: Acme\nTotal: 295,000"}'
```

Response (abridged):

```json
{
  "schema_id": "private_markets_holding",
  "mode": "gemini",
  "model": "gemini-2.5-flash",
  "cached": false,
  "document": {"filename": "statement.pdf", "file_type": "pdf",
               "mime_type": "application/pdf", "size_bytes": 184320, "pages": 3},
  "data": {
    "fund_name": "Aurora Private Credit Fund III",
    "principal_amount": 12500000.0,
    "spread_bps": 450.0,
    "interest_rate_pct": 9.75,
    "leverage_multiple": 4.5,
    "valuation_date": "2026-12-31"
  },
  "fields": [
    {"name": "spread_bps", "label": "Spread", "value": 450.0,
     "normalized": 450.0, "raw_value": "450 bps", "confidence": 0.98,
     "source_snippet": "Spread: S+450 bps",
     "evidence_snippet": "Spread: S+450 bps", "unit": "bps"}
  ],
  "validation": {"passed": true, "score": 1.0, "checks_run": 14,
                 "errors": [], "warnings": []},
  "quality_score": 1.0,
  "trace": [
    {"step": "parse", "detail": "...", "elapsed_ms": 12.0},
    {"step": "extract", "detail": "Gemini (gemini-2.5-flash, ...) ...",
     "elapsed_ms": 1830.5},
    {"step": "validate", "detail": "...", "elapsed_ms": 1832.1}
  ],
  "processing_ms": 1832.4
}
```

Errors: `413` file/text too large · `415` unsupported file type ·
`422` invalid custom fields · `404` unknown schema · `429` rate limited ·
`502` Gemini call failed · `503` extraction engine not configured.

## Environment variables

See [`.env.example`](.env.example). Key points:

| Variable | Purpose | Default |
|---|---|---|
| `GEMINI_API_KEY` | AI Studio credential route (secret) | unset |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Vertex AI credential route: full SA JSON (secret) | unset |
| `GOOGLE_CLOUD_PROJECT` | Vertex project (else read from SA JSON) | unset |
| `GOOGLE_CLOUD_LOCATION` | Vertex location | `us-central1` |
| `GEMINI_MODEL` | Gemini model id | `gemini-2.5-flash` |
| `ALLOW_DEMO_MODE` | Local-dev deterministic extractor — never in production | `false` |
| `MAX_FILE_BYTES` | Upload size cap | `10485760` (10 MB) |
| `MAX_DOCUMENT_CHARS` | Text/prompt size cap | `100000` |
| `REQUEST_TIMEOUT_SECONDS` | Model call timeout | `60` |
| `MAX_OUTPUT_TOKENS` | Model output cap | `4096` |
| `CACHE_MAX_ENTRIES` / `CACHE_TTL_SECONDS` | Response cache | `256` / `3600` |
| `RATE_LIMIT_REQUESTS` | Per-IP text limit / window | `30` / `60s` |
| `FILE_RATE_LIMIT_REQUESTS` | Per-IP upload limit / window | `10` / `60s` |
| `CORS_ORIGINS` | Allowed frontend origins | GitHub Pages + localhost |

**Security:** credentials are read only from the environment, sent only
to Google (header / OAuth2 bearer), and never returned to clients. Never
commit a real `.env` or service-account JSON — `.gitignore` blocks them.
Uploaded files are parsed in memory and discarded after the request.

## Deployment (Render free tier)

The repo root [`render.yaml`](../render.yaml) Blueprint creates a free
Docker web service from this folder with `/health` checks. Set one
credential route as environment secrets in the Render dashboard. Free
instances sleep after ~15 min idle; the repo's keep-alive GitHub Action
pings `/health` every 10 minutes (24/7 keep-alive ≈ 730 of the 750 free
instance-hours/month — disable it if you run other free services).

## Module layout

```
app/
  main.py        FastAPI app, routes, CORS, rate limiting, cache wiring
  documents.py   PDF/DOCX/TXT/CSV/image parsing (in-memory)
  schemas.py     extraction schemas + custom-field resolution
  extractor.py   Gemini pipeline (AI Studio / Vertex), trace, repair retry
  validation.py  normalization + agentic validation rules
  cache.py       in-memory LRU cache with TTL
  config.py      environment-based settings, credential-route detection
tests/
  test_api.py         health, 503, upload, custom fields, mocked Gemini
  test_extractor.py   pipeline, custom schemas, cache
  test_validation.py  parsing/validation rules
```

## Tests

```bash
pip install pytest
python -m pytest tests -q   # no network, no real credentials required
```
