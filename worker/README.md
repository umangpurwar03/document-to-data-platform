# Document to Data Platform API — Cloudflare Workers

The **deployed** extraction API: a single dependency-free Worker
(`src/index.js`) on Cloudflare's free plan — always-on, no cold-start
sleep, no card required. It mirrors the FastAPI backend in
[`../backend/`](../backend/) (kept as the self-host/reference
implementation) endpoint-for-endpoint:

| Endpoint | Description |
|---|---|
| `GET /health` | `{status, engine_configured, credential_route, model, demo_mode}` |
| `GET /schemas` | Available extraction schemas and their fields |
| `POST /extract` | `{document_text, schema_id, custom_fields?}` → structured data |
| `POST /extract/file` | Multipart `file` + `schema_id` + `custom_fields?` (JSON) |

PDF/PNG/JPG/WebP uploads go to Gemini as inline multimodal data;
TXT/MD/CSV are parsed to text in the Worker; DOCX is unzipped in-Worker
(local-header ZIP parse + `DecompressionStream`) and its
`word/document.xml` text extracted. Gemini returns raw values with
confidence + evidence snippets under a structured-output
`responseSchema`; deterministic code then normalizes (multiplier-aware:
`4.5x`, `450 bps`, `12.5m`, ISO dates, currency codes) and validates
(required/range/cross-field checks, quality score). If no credentials
are configured the API returns `503 Extraction engine not configured` —
results are never faked. Errors: 413 (file > 10 MB), 415 (unsupported
type), 422 (bad custom fields), 404 (unknown schema), 429 (rate limit),
502 (Gemini failure).

## Secrets

Set **one** credential route as a Worker **secret** (never in git, never
in `wrangler.toml`):

- `GOOGLE_SERVICE_ACCOUNT_JSON` — the full service-account JSON pasted as
  one value. The Worker signs an RS256 JWT with WebCrypto, exchanges it
  for an OAuth2 access token (cached in-isolate until expiry), and calls
  Vertex AI `generateContent` for the `project_id` in the JSON.
- `GEMINI_API_KEY` — alternative Google AI Studio key, sent as the
  `x-goog-api-key` header.

Plain vars live in `wrangler.toml`: `GOOGLE_CLOUD_LOCATION=us-central1`,
`GEMINI_MODEL=gemini-2.5-flash`,
`CORS_ORIGINS=https://umangpurwar03.github.io`
(localhost origins are also allowed for development).

## Deploy

**Option A — Cloudflare dashboard Git integration (recommended):**
Workers & Pages → Create → Workers → connect the GitHub repo
`umangpurwar03/document-to-data-platform`, set the root directory to
`worker/`, deploy command `npx wrangler deploy`. Every push to `main`
redeploys. Then add the secret under the Worker's
**Settings → Variables and Secrets → Add → Secret**:
name `GOOGLE_SERVICE_ACCOUNT_JSON`, value = paste the full JSON.

**Option B — Wrangler CLI:**

```bash
cd worker
npm install
npx wrangler login
npx wrangler secret put GOOGLE_SERVICE_ACCOUNT_JSON   # paste JSON when prompted
npm run deploy
```

The API URL will be
`https://document-to-data-platform-api.<account-subdomain>.workers.dev`
— confirm the exact subdomain after the first deploy and point the
frontend's API base at it.

## Local development

```bash
cd worker
npm install
# create .dev.vars (gitignored) with: GOOGLE_SERVICE_ACCOUNT_JSON={...}
npm run dev
npm test   # normalization/validation unit tests (node --test)
```

## Free-plan notes

- Workers Free: 100k requests/day, 10 ms CPU per request (time waiting on
  the Gemini `fetch` doesn't count as CPU), 128 MB memory. Plenty for
  portfolio traffic; the 10 MB upload cap keeps base64 payloads sane.
- Rate limiting is a best-effort in-isolate map (30/min text, 10/min
  file per IP) — approximate across edge isolates, sufficient to bound
  abuse of the metered Gemini key at this scale. A hard limit would use
  Durable Objects.
- No response cache in the Worker (the FastAPI reference has LRU+TTL);
  repeat-document caching could use the Cache API later.
