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
2. The **API on Cloudflare Workers** (free, always-on) parses the
   document server-side (DOCX unzipped in-Worker, CSV/TXT natively) and
   sends it to **Gemini** with a structured-output schema. PDFs and
   images are attached as inline multimodal data, so layout, tables and
   scanned pages are visible to the model. A FastAPI implementation of
   the same API lives in [`backend/`](backend/) as the self-host/reference
   version.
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
  (`GOOGLE_SERVICE_ACCOUNT_JSON`; the Worker signs an RS256 JWT with
  WebCrypto and exchanges it for an OAuth2 access token)
- **Agentic validation** — deterministic normalization + required/range/
  cross-field checks and quality scoring around the probabilistic model
- **Explainable results** — confidence, evidence snippet, document
  metadata, validation report and pipeline trace in every response
- **Production hardening** — per-IP rate limiting (stricter for uploads),
  10 MB file cap, request timeouts, token limits, JSON repair retry,
  CORS locked to the frontend (the FastAPI reference adds an LRU+TTL
  response cache)
- **Tested** — pytest suite for the FastAPI reference (API, file parsing,
  validation, custom fields, unconfigured-engine 503) with Gemini mocked
  at the transport layer, node unit tests for the Worker's
  normalization/validation port; GitHub Actions CI on every push

## Architecture

```mermaid
flowchart LR
    UI["Web app<br/>GitHub Pages"] -->|"HTTPS multipart / JSON"| API["Extraction API<br/>Cloudflare Workers (free)"]
    API --> PARSE["Parse<br/>DOCX unzip · CSV · inline PDF/image"]
    PARSE --> PIPE["Extract → Normalize<br/>→ Validate → Output"]
    PIPE -->|"structured output<br/>+ inline PDF/image"| GEMINI["Google Gemini<br/>AI Studio or Vertex AI"]
    PIPE -->|"fields + confidence +<br/>validation + trace"| UI
```

Full design, request flow, security model and scaling notes:
[docs/architecture.md](docs/architecture.md)

## Repository structure

```
.
├── index.html                  # web app frontend (GitHub Pages)
├── worker/                     # DEPLOYED API: Cloudflare Worker (free)
│   ├── src/index.js            # routes, Gemini auth, parsing, validation
│   ├── wrangler.toml           # vars; secrets set in dashboard
│   ├── test/                   # node unit tests (normalization)
│   └── README.md               # deploy + secret setup
├── backend/                    # FastAPI reference / self-host version
│   ├── app/
│   │   ├── main.py             # FastAPI app, CORS, rate limiting
│   │   ├── documents.py        # PDF/DOCX/TXT/CSV/image parsing
│   │   ├── schemas.py          # extraction schemas + custom fields
│   │   ├── extractor.py        # Gemini pipeline (AI Studio / Vertex)
│   │   ├── validation.py       # normalization + validation rules
│   │   ├── cache.py            # LRU cache with TTL
│   │   └── config.py           # environment-based settings
│   ├── tests/                  # pytest: API, parsing, validation
│   ├── Dockerfile              # binds $PORT (any container host)
│   ├── requirements.txt
│   └── .env.example            # placeholders only — never commit keys
├── render.yaml                 # alternative: Render Blueprint (backend/)
├── docs/architecture.md
├── sample_data/                # synthetic sample documents
└── .github/workflows/          # CI
```

## Quickstart

**Use the live app:** https://umangpurwar03.github.io/document-to-data-platform/

**Run the Worker API locally:** `cd worker && npm install && npm run dev`
(see [worker/README.md](worker/README.md) for secret setup).

**Run the FastAPI reference backend locally:**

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
| Backend API | Cloudflare Workers free plan ([`worker/`](worker/), Git integration or `wrangler deploy`) | Free, always-on, no card |
| CI | GitHub Actions | Free |

API URL: `https://document-to-data-platform-api.<account-subdomain>.workers.dev`
(confirm the exact subdomain after first deploy; the frontend API base
points there).

In the Cloudflare dashboard, set **one** credential route as a Worker
secret (Worker → Settings → Variables and Secrets):
`GOOGLE_SERVICE_ACCOUNT_JSON` (paste the full JSON) or `GEMINI_API_KEY`.
Secrets are never in git. Workers don't sleep, so there is no cold-start
wake-up and no keep-alive ping. The FastAPI version in `backend/` (with
`render.yaml`) remains as a self-host/alternative deployment.

## API summary

| Endpoint | Description |
|---|---|
| `GET /health` | `{status, engine_configured, credential_route, model, cache}` |
| `GET /schemas` | Available extraction schemas and their fields |
| `POST /extract` | `{document_text, schema_id, custom_fields?}` → structured data |
| `POST /extract/file` | Multipart `file` + `schema_id` + `custom_fields?` (JSON) → structured data with document metadata |

Schemas: `private_markets_holding`, `invoice`, `loan_term_sheet`, or
`custom` with your own fields. Details: [worker/README.md](worker/README.md)
(deployed API) and [backend/README.md](backend/README.md) (reference).

## Tech stack

Cloudflare Workers · JavaScript · Python · FastAPI · Pydantic ·
Google Gemini (AI Studio / Vertex AI) · structured outputs ·
multimodal extraction · agentic validation · WebCrypto JWT auth ·
pypdf · python-docx · Docker · GitHub Pages · GitHub Actions

## Security note

Credentials belong **only** in Worker secrets on Cloudflare (or backend
environment secrets when self-hosting the FastAPI version).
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
