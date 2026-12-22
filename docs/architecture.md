# Architecture — Document to Data Platform

A product by **Umang Purwar** (GenAI Engineer), based on his production
work extracting structured, validated data from private-markets
documents. Users upload a real document; Google Gemini extracts the
fields; deterministic code normalizes and validates them. Sample
documents in this repo are synthetic; no employer data or code.

## System overview

```mermaid
flowchart LR
    subgraph Client["Browser (public)"]
        UI["Web app<br/>GitHub Pages"]
    end

    subgraph Backend["API on Cloudflare Workers (secrets live here)"]
        API["Worker<br/>/health /schemas<br/>/extract /extract/file"]
        RL["Rate limit<br/>+ 10 MB size cap"]
        PARSE["Document parsing<br/>DOCX unzip · CSV · inline PDF/image"]
        PIPE["Pipeline<br/>Extract → Normalize<br/>→ Validate → Output"]
        VAL["Agentic validation<br/>required · range · cross-field"]
    end

    GEMINI["Google Gemini<br/>structured output +<br/>inline PDF/image"]

    UI -->|"HTTPS multipart upload / JSON"| API
    API --> RL --> PARSE --> PIPE
    PIPE -->|"AI Studio key or<br/>Vertex AI service account (JWT)"| GEMINI
    PIPE --> VAL
    VAL -->|"fields + confidence + evidence<br/>validation report + trace"| UI
```

## Request flow

```mermaid
sequenceDiagram
    participant U as User
    participant F as Frontend (GitHub Pages)
    participant B as Worker API (Cloudflare)
    participant G as Gemini

    U->>F: Upload PDF/DOCX/TXT/CSV/image, choose schema or custom fields
    F->>B: POST /extract/file (multipart)
    B->>B: Rate limit (stricter for uploads) + 10 MB cap
    B->>B: Parse in memory (DOCX unzip, CSV/TXT text;<br/>PDF/image kept as inline data)
    B->>G: Structured-output request (responseSchema, temp 0,<br/>token cap, timeout, inline file for PDF/image)
    alt Malformed JSON
        B->>G: One repair retry with the malformed output
    end
    B->>B: Normalize (4.5x, 450 bps, dates, currency)
    B->>B: Validate (required, ranges, cross-field) + quality score
    B-->>F: Document metadata + fields + confidence +<br/>evidence snippets + report + trace
    F-->>U: Structured table/JSON, validation report, export
```

If no Gemini credentials are configured on the backend, extraction
endpoints return `503 Extraction engine not configured`. The product
never fabricates extraction results; there is no silent fallback.

## Components

| Component | Responsibility |
|---|---|
| Frontend (`index.html`, repo root) | Web app on GitHub Pages: file upload, schema/custom-field selection, results with confidence + evidence, validation report, history, JSON/CSV export. Talks only to the backend API; holds no credentials. |
| `worker/src/index.js` | **Deployed API** (Cloudflare Workers, single dependency-free file): routes, CORS (Pages origin), best-effort per-IP rate limiting, DOCX unzip + CSV/TXT parsing, inline PDF/image, Gemini transport (AI Studio key; Vertex AI via WebCrypto RS256 JWT → OAuth2, token cached in-isolate), JSON repair retry, normalization + validation port, error mapping (413/415/422/429/502/503). |
| `worker/wrangler.toml` | Worker name, compatibility date, plain vars (location, model, CORS). Secrets are set in the Cloudflare dashboard, never here. |
| `backend/` | FastAPI implementation of the identical contract — self-host/reference version (adds pypdf text extraction and an LRU+TTL response cache). |
| `backend/app/main.py` | FastAPI app: routes, CORS (Pages origin), per-IP rate limiting (uploads stricter), cache wiring, size limits, error mapping (413/415/422/429/502/503). |
| `backend/app/documents.py` | In-memory parsing: PDF text + pages via pypdf (bytes also kept for Gemini inline data), DOCX paragraphs/tables via python-docx, TXT/MD/CSV text, images as inline data. |
| `backend/app/schemas.py` | Extraction schemas — single source of truth driving the Gemini prompt, the structured-output `responseSchema`, and validation. Custom-field resolution/merging. |
| `backend/app/extractor.py` | Pipeline orchestration; Gemini transport for both credential routes (AI Studio `x-goog-api-key`; Vertex AI OAuth2 via google-auth with cached access token); multimodal inline data; JSON repair retry; per-field confidence + evidence; step trace. |
| `backend/app/validation.py` | Multiplier-aware numeric parsing (`4.5x`, `450 bps`, `12.5m`), ISO date and currency normalization, required/range/cross-field rules, quality score. |
| `backend/app/cache.py` | Thread-safe in-memory LRU cache with TTL, keyed by schema signature + content hash. |
| `backend/app/config.py` | Environment-only configuration; credential-route auto-detection. |
| `render.yaml` | Alternative deployment: Render Blueprint for the FastAPI backend (Docker, secret env vars). Not the primary host — Render's free tier demanded card verification. |
| `sample_data/` | Synthetic sample documents matching each schema. |

## Design decisions

- **Schemas as code.** One definition per document type generates the
  model prompt, the structured-output response schema and the validation
  rules, so they cannot drift apart. Adding a document type = adding one
  schema; users can also supply custom fields per request.
- **Raw values from the model, normalization in code.** Gemini returns
  each value exactly as written (`"450 bps"`, `"4.5x"`) with confidence
  and an evidence snippet; deterministic code converts to canonical
  numbers/dates/currencies. The probabilistic part is fenced in by rules.
- **Multimodal where it matters.** PDFs and images go to Gemini as inline
  data (layout, tables, scans), with parsed text alongside when
  available. DOCX/CSV/TXT are parsed server-side to text.
- **No fake results.** Unconfigured engine → 503; model failure → 502.
  A deterministic extractor exists only behind `ALLOW_DEMO_MODE=true`
  for local development and tests, always labelled `mode: "demo"`.
- **Production hardening, mirrored from real pipelines.** Configurable
  token limits, request timeouts, response caching, upload size caps and
  per-IP rate limiting are first-class settings, bounding cost and abuse
  on a public endpoint backed by a metered model.
- **Explainability.** Every field carries confidence and the exact
  evidence snippet; every response carries document metadata, a
  validation report with quality score, and a pipeline trace with
  per-step timing.

## Security

- Credentials exist **only** as Worker secrets on Cloudflare
  (`GEMINI_API_KEY` or `GOOGLE_SERVICE_ACCOUNT_JSON`, pasted in the
  dashboard; backend env secrets when self-hosting). They are never in
  this repository, never in frontend code, and never sent to browsers —
  GitHub Pages is public, so anything shipped there is public.
- `.gitignore` blocks `.env`, service-account JSON and key files;
  `.env.example` contains empty placeholders only.
- CORS is restricted to the portfolio origin (plus localhost for dev).
- Per-IP rate limiting (stricter for file uploads), a 10 MB upload cap
  and prompt/token caps bound abuse and model cost.
- Uploaded files are parsed in memory and discarded after the request;
  the cache stores extraction results keyed by content hash, not files.

## Scaling notes

- The Worker's rate limiter is an in-isolate map: best-effort across
  edge isolates, fine at portfolio scale. A hard limit would use
  Durable Objects; repeat-document caching could use the Cache API
  (the FastAPI reference ships an in-memory LRU+TTL cache). The pipeline
  itself is stateless.
- Extraction is embarrassingly parallel per document; a queue
  (e.g. Cloud Tasks / SQS) plus workers would handle batch ingestion.
- Model cost is bounded by `MAX_OUTPUT_TOKENS`, input caps, caching of
  repeat documents, and temperature-0 structured output.

## Deployment

| Piece | Host | Cost |
|---|---|---|
| Frontend | GitHub Pages (this repo) | Free |
| Backend API | Cloudflare Workers free plan (`worker/`, dashboard Git integration or `wrangler deploy`) | Free, always-on, no card |
| CI | GitHub Actions (`.github/workflows/ci.yml`) | Free |

API URL: `https://document-to-data-platform-api.<account-subdomain>.workers.dev`
— confirm the exact subdomain after first deploy and point the frontend
API base at it. Workers don't sleep, so there is no cold-start wake-up
and no keep-alive ping (the old Render keep-alive workflow was removed).
Workers Free allows 100k requests/day with 10 ms CPU per request (time
waiting on Gemini doesn't count as CPU) — ample for this product.
Alternative: self-host the FastAPI backend in `backend/` anywhere Docker
runs (`render.yaml` included); it implements the identical contract.
