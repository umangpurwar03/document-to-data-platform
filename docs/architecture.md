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

    subgraph Backend["Backend on Render (secrets live here)"]
        API["FastAPI<br/>/health /schemas<br/>/extract /extract/file"]
        RL["Rate limit<br/>+ 10 MB size cap"]
        PARSE["Document parsing<br/>pypdf · python-docx · CSV"]
        CACHE["LRU response cache<br/>TTL, file-hash keys"]
        PIPE["Pipeline<br/>Extract → Normalize<br/>→ Validate → Output"]
        VAL["Agentic validation<br/>required · range · cross-field"]
    end

    GEMINI["Google Gemini<br/>structured output +<br/>inline PDF/image"]

    UI -->|"HTTPS multipart upload / JSON"| API
    API --> RL --> PARSE --> CACHE
    CACHE -->|"miss"| PIPE
    PIPE -->|"AI Studio key or<br/>Vertex AI service account"| GEMINI
    PIPE --> VAL
    VAL -->|"fields + confidence + evidence<br/>validation report + trace"| UI
```

## Request flow

```mermaid
sequenceDiagram
    participant U as User
    participant F as Frontend (GitHub Pages)
    participant B as FastAPI backend (Render)
    participant C as Cache
    participant G as Gemini

    U->>F: Upload PDF/DOCX/TXT/CSV/image, choose schema or custom fields
    F->>B: POST /extract/file (multipart)
    B->>B: Rate limit (stricter for uploads) + 10 MB cap
    B->>B: Parse in memory (text, pages; PDF/image kept as inline data)
    B->>C: Lookup hash(schema signature, file bytes, mode)
    alt Cache hit
        C-->>B: Previous result
        B-->>F: Result (cached: true)
    else Cache miss
        B->>G: Structured-output request (responseSchema, temp 0,<br/>token cap, timeout, inline file for PDF/image)
        alt Malformed JSON
            B->>G: One repair retry with the malformed output
        end
        B->>B: Normalize (4.5x, 450 bps, dates, currency)
        B->>B: Validate (required, ranges, cross-field) + quality score
        B->>C: Store result
        B-->>F: Document metadata + fields + confidence +<br/>evidence snippets + report + trace
    end
    F-->>U: Structured table/JSON, validation report, export
```

If no Gemini credentials are configured on the backend, extraction
endpoints return `503 Extraction engine not configured`. The product
never fabricates extraction results; there is no silent fallback.

## Components

| Component | Responsibility |
|---|---|
| Frontend (`index.html`, repo root) | Web app on GitHub Pages: file upload, schema/custom-field selection, results with confidence + evidence, validation report, history, JSON/CSV export. Talks only to the backend API; holds no credentials. |
| `backend/app/main.py` | FastAPI app: routes, CORS (Pages origin), per-IP rate limiting (uploads stricter), cache wiring, size limits, error mapping (413/415/422/429/502/503). |
| `backend/app/documents.py` | In-memory parsing: PDF text + pages via pypdf (bytes also kept for Gemini inline data), DOCX paragraphs/tables via python-docx, TXT/MD/CSV text, images as inline data. |
| `backend/app/schemas.py` | Extraction schemas — single source of truth driving the Gemini prompt, the structured-output `responseSchema`, and validation. Custom-field resolution/merging. |
| `backend/app/extractor.py` | Pipeline orchestration; Gemini transport for both credential routes (AI Studio `x-goog-api-key`; Vertex AI OAuth2 via google-auth with cached access token); multimodal inline data; JSON repair retry; per-field confidence + evidence; step trace. |
| `backend/app/validation.py` | Multiplier-aware numeric parsing (`4.5x`, `450 bps`, `12.5m`), ISO date and currency normalization, required/range/cross-field rules, quality score. |
| `backend/app/cache.py` | Thread-safe in-memory LRU cache with TTL, keyed by schema signature + content hash. |
| `backend/app/config.py` | Environment-only configuration; credential-route auto-detection. |
| `render.yaml` | Render Blueprint: free Docker web service, health checks, secret env vars. |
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

- Credentials exist **only** as backend environment secrets on Render
  (`GEMINI_API_KEY` or `GOOGLE_SERVICE_ACCOUNT_JSON`). They are never in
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

- The cache and rate limiter are in-memory: correct for a single
  instance. For multi-instance production, move both to Redis and put
  the API behind a load balancer; the pipeline itself is stateless.
- Extraction is embarrassingly parallel per document; a queue
  (e.g. Cloud Tasks / SQS) plus workers would handle batch ingestion.
- Model cost is bounded by `MAX_OUTPUT_TOKENS`, input caps, caching of
  repeat documents, and temperature-0 structured output.

## Deployment

| Piece | Host | Cost |
|---|---|---|
| Frontend | GitHub Pages (this repo) | Free |
| Backend API | Render free web service via `render.yaml` (Docker, `backend/`, binds `$PORT`) | Free tier |
| CI | GitHub Actions (`.github/workflows/ci.yml`) | Free |
| Keep-alive | GitHub Actions cron pinging `/health` every 10 min | Free |

Render free instances sleep after ~15 minutes idle (first request then
takes ~30–60 s to wake). The keep-alive workflow
(`.github/workflows/keep-alive.yml`) pings the health endpoint — set the
`API_URL` repository variable if the service URL differs. Note the free
allowance is 750 instance-hours/month: 24/7 keep-alive for one service
uses ~730 h, so disable it if other free services share the account.
