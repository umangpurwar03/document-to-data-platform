# Document to Data Platform

**Upload a document — PDF, DOCX, TXT, CSV or image — and get structured,
validated data back, extracted by Google Gemini and checked by an agentic
validation layer.**

🔗 **Live app:** https://umangpurwar03.github.io/document-to-data-platform/
🧑‍💻 **Portfolio:** https://umangpurwar03.github.io/

Built by **Umang Purwar**, GenAI Engineer, based on his production work on
document-intelligence pipelines for private-markets data (LLM extraction
across 10+ financial datapoints, including Spread, Interest Rate and
multiplier-aware numeric outputs, with caching, timeouts and token limits
hardening the pipeline). Sample documents in this repo are **synthetic** —
no employer data or code.

## How it works

1. **Upload** a file (PDF, DOCX, TXT, MD, CSV, PNG/JPG/WebP, up to 10 MB)
   or paste document text, and pick an extraction schema — or define your
   own custom fields.
2. The **FastAPI backend** parses the document server-side (PDF text +
   page count via pypdf, DOCX via python-docx, CSV/TXT natively) and sends
   it to **Gemini** with a structured-output schema. PDFs and images are
   also attached as inline multimodal data, so layout, tables and scanned
   pages are visible to the model.
3. **Agentic validation** normalizes and checks the model's output:
   multiplier-aware numbers (`4.5x` → 4.5, `450 bps`, `9.75%`, `12.5m`),
   ISO dates, currency codes, required/range rules and cross-field
   reconciliation (invoice `total = subtotal + tax`, spread vs all-in
   rate, date ordering), with a quality score.
4. You get a structured table/JSON with **per-field confidence and
   evidence snippets**, the validation report, a timed pipeline trace,
   and JSON/CSV export.

**Parse → Extract (Gemini) → Normalize → Validate → Structured Output**

Extraction is always real: if the backend has no Gemini credentials
configured it returns `503 Extraction engine not configured` rather than
fabricating results.

## Features

- **Real file upload** — PDF/DOCX/TXT/MD/CSV/image, parsed server-side,
  PDFs and images sent to Gemini as inline multimodal data
- **Schema-driven extraction** — one schema definition drives the Gemini
  prompt, the structured-output `responseSchema`, and the validation
  rules; built-in schemas for private-markets holdings, invoices and loan
  term sheets, plus per-request **custom fields**
- **Two credential routes, auto-detected** — Google AI Studio API key
  (`GEMINI_API_KEY`) or Vertex AI service account
  (`GOOGLE_SERVICE_ACCOUNT_JSON`, OAuth2 via google-auth)
- **Agentic validation** — deterministic normalization + required/range/
  cross-field checks and quality scoring around the probabilistic model
- **Explainable results** — confidence, evidence snippet, document
  metadata, validation report and pipeline trace in every response
- **Production hardening** — LRU+TTL response cache (file-hash keys),
  per-IP rate limiting (stricter for uploads), 10 MB file cap, request
  timeouts, token limits, JSON repair retry, CORS locked to the frontend
- **Tested** — pytest suite (API, file parsing, validation, custom
  fields, unconfigured-engine 503) with Gemini mocked at the transport
  layer; GitHub Actions CI on every push

## Architecture

```mermaid
flowchart LR
    UI["Web app<br/>GitHub Pages"] -->|"HTTPS multipart / JSON"| API["FastAPI backend<br/>Render (free tier)"]
    API --> PARSE["Parse<br/>pypdf · python-docx · CSV"]
    PARSE --> PIPE["Extract → Normalize<br/>→ Validate → Output"]
    PIPE -->|"structured output<br/>+ inline PDF/image"| GEMINI["Google Gemini<br/>AI Studio or Vertex AI"]
    PIPE --> CACHE["LRU cache<br/>TTL, file-hash keys"]
    PIPE -->|"fields + confidence +<br/>validation + trace"| UI
```

Full design, request flow, security model and scaling notes:
[docs/architecture.md](docs/architecture.md)

## Repository structure

```
.
├── index.html                  # web app frontend (GitHub Pages)
├── render.yaml                 # Render Blueprint (free-tier backend)
├── backend/
│   ├── app/
│   │   ├── main.py             # FastAPI app, CORS, rate limiting
│   │   ├── documents.py        # PDF/DOCX/TXT/CSV/image parsing
│   │   ├── schemas.py          # extraction schemas + custom fields
│   │   ├── extractor.py        # Gemini pipeline (AI Studio / Vertex)
│   │   ├── validation.py       # normalization + validation rules
│   │   ├── cache.py            # LRU cache with TTL
│   │   └── config.py           # environment-based settings
│   ├── tests/                  # pytest: API, parsing, validation
│   ├── Dockerfile              # binds $PORT (Render)
│   ├── requirements.txt
│   └── .env.example            # placeholders only — never commit keys
├── docs/architecture.md
├── sample_data/                # synthetic sample documents
└── .github/workflows/          # CI + keep-alive ping for Render
```

## Quickstart

**Use the live app:** https://umangpurwar03.github.io/document-to-data-platform/

**Run the backend locally:**

```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Route A — AI Studio key:
GEMINI_API_KEY=... uvicorn app.main:app --reload --port 8000

# Route B — Vertex AI service account (full JSON as one env value):
GOOGLE_SERVICE_ACCOUNT_JSON='{"type":"service_account",...}' \
  uvicorn app.main:app --reload --port 8000
```

```bash
# Upload a file
curl -X POST http://localhost:8000/extract/file \
  -F file=@../sample_data/invoice.txt \
  -F schema_id=invoice

# Or extract from raw text, with a custom field added
curl -X POST http://localhost:8000/extract \
  -H "Content-Type: application/json" \
  -d '{"schema_id": "invoice",
       "document_text": "Invoice Number: INV-1\nVendor: Acme\nCurrency: INR\nInvoice Date: 05/12/2026\nSubtotal: 250,000\nTax: 45,000\nTotal: 295,000"}'
```

**Tests:** `cd backend && pip install pytest && python -m pytest tests -q`
(no network or real credentials needed; Gemini is mocked).

> Local development without credentials: set `ALLOW_DEMO_MODE=true` to use
> a deterministic text extractor. It is labelled `mode: "demo"` and must
> never be enabled in production — the deployed API returns 503 instead
> of faking results when unconfigured.

## Deployment

| Piece | Host | Cost |
|---|---|---|
| Frontend | GitHub Pages (this repo) | Free |
| Backend API | Render free web service via [`render.yaml`](render.yaml) (Docker, `backend/`) | Free tier |
| CI + keep-alive | GitHub Actions | Free |

On Render, set **one** credential route as environment secrets in the
dashboard: `GEMINI_API_KEY`, or `GOOGLE_SERVICE_ACCOUNT_JSON` (plus
optionally `GOOGLE_CLOUD_PROJECT` / `GOOGLE_CLOUD_LOCATION`). Secrets are
never in git. Render's free tier sleeps after ~15 minutes idle;
[`.github/workflows/keep-alive.yml`](.github/workflows/keep-alive.yml)
pings `/health` every 10 minutes to keep it warm (note: 24/7 keep-alive
uses ~730 of the 750 free instance-hours/month).

## API summary

| Endpoint | Description |
|---|---|
| `GET /health` | `{status, engine_configured, credential_route, model, cache}` |
| `GET /schemas` | Available extraction schemas and their fields |
| `POST /extract` | `{document_text, schema_id, custom_fields?}` → structured data |
| `POST /extract/file` | Multipart `file` + `schema_id` + `custom_fields?` (JSON) → structured data with document metadata |

Schemas: `private_markets_holding`, `invoice`, `loan_term_sheet`, or
`custom` with your own fields. Details: [backend/README.md](backend/README.md).

## Tech stack

Python · FastAPI · Pydantic · Google Gemini (AI Studio / Vertex AI) ·
structured outputs · multimodal extraction · agentic validation ·
pypdf · python-docx · LRU caching · Docker · Render · GitHub Pages ·
GitHub Actions

## Security note

Credentials belong **only** in backend environment secrets on Render.
Nothing in this repository or the public frontend contains a real key,
and `.gitignore` blocks `.env` and service-account files from ever being
committed. Uploaded files are parsed in memory and discarded after the
request; only a content hash is kept as a cache key.

## Author

**Umang Purwar** — GenAI Engineer (Agentic AI, LLMs, RAG, Python, FastAPI)

- Portfolio: https://umangpurwar03.github.io/
- GitHub: https://github.com/umangpurwar03
- LinkedIn: https://www.linkedin.com/in/umangpurwar/

## License

[MIT](LICENSE)
