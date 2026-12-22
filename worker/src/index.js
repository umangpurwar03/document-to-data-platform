// Document to Data Platform API — Cloudflare Workers edition.
//
// Same contract as the FastAPI backend in ../backend/ (kept in the repo as
// the self-host/reference implementation). This Worker is the deployed API:
// free tier, always-on, no card. Extraction is real Google Gemini with
// structured JSON output; credentials come only from Worker secrets:
//   GOOGLE_SERVICE_ACCOUNT_JSON  full service-account JSON (Vertex AI), or
//   GEMINI_API_KEY               Google AI Studio API key.
// Without either, extraction returns 503 — results are never faked.

const MAX_FILE_BYTES = 10 * 1024 * 1024;
const MAX_DOCUMENT_CHARS = 100_000;
const MAX_OUTPUT_TOKENS = 4096;
const GEMINI_TIMEOUT_MS = 60_000;
const RATE_WINDOW_MS = 60_000;
const RATE_LIMITS = { text: 30, file: 10 };

// ---------------------------------------------------------------------------
// Schemas (mirror of backend/app/schemas.py)
// ---------------------------------------------------------------------------

function field(name, label, type, required = false, opts = {}) {
  return {
    name, label, type, required,
    aliases: opts.aliases || [],
    minimum: opts.minimum ?? null,
    maximum: opts.maximum ?? null,
    unit: opts.unit ?? null,
    description: opts.description || "",
  };
}

const SCHEMAS = {
  private_markets_holding: {
    id: "private_markets_holding",
    title: "Private Markets Holding Statement",
    description:
      "Holding-level datapoints from a private-markets statement: " +
      "principal, spread, interest rate and multiplier-aware values.",
    fields: [
      field("fund_name", "Fund Name", "string", true, { aliases: ["Fund", "Vehicle"] }),
      field("borrower", "Borrower", "string", true, { aliases: ["Company", "Issuer", "Obligor"] }),
      field("instrument", "Instrument", "string", false, { aliases: ["Facility Type", "Loan Type"] }),
      field("currency", "Currency", "currency", true, { aliases: ["Ccy"] }),
      field("principal_amount", "Principal Amount", "number", true, {
        aliases: ["Principal", "Outstanding Principal", "Par Amount"], minimum: 0,
      }),
      field("spread_bps", "Spread", "number", true, {
        aliases: ["Spread (bps)", "Margin"], minimum: 0, maximum: 5000, unit: "bps",
        description: "Credit spread over the reference rate, in basis points.",
      }),
      field("interest_rate_pct", "Interest Rate", "number", true, {
        aliases: ["All-in Rate", "Coupon", "Rate"], minimum: 0, maximum: 100, unit: "%",
        description: "All-in interest rate as a percentage.",
      }),
      field("leverage_multiple", "Leverage Multiple", "number", false, {
        aliases: ["Leverage", "Debt / EBITDA", "Multiple"], minimum: 0, maximum: 30, unit: "x",
        description: "Multiplier-aware field: '4.5x' normalizes to 4.5.",
      }),
      field("valuation_date", "Valuation Date", "date", true, { aliases: ["As of", "Statement Date"] }),
      field("maturity_date", "Maturity Date", "date", false, { aliases: ["Maturity"] }),
    ],
  },
  invoice: {
    id: "invoice",
    title: "Invoice",
    description: "Vendor invoice with line totals that must reconcile: total = subtotal + tax.",
    fields: [
      field("invoice_number", "Invoice Number", "string", true, { aliases: ["Invoice No", "Invoice #"] }),
      field("vendor", "Vendor", "string", true, { aliases: ["Seller", "From", "Supplier"] }),
      field("currency", "Currency", "currency", true, { aliases: ["Ccy"] }),
      field("invoice_date", "Invoice Date", "date", true, { aliases: ["Date", "Issued"] }),
      field("due_date", "Due Date", "date", false, { aliases: ["Payment Due"] }),
      field("subtotal", "Subtotal", "number", true, { aliases: ["Sub Total", "Net Amount"], minimum: 0 }),
      field("tax_amount", "Tax", "number", true, { aliases: ["Tax Amount", "GST", "VAT"], minimum: 0 }),
      field("total_amount", "Total", "number", true, {
        aliases: ["Total Amount", "Amount Due", "Grand Total"], minimum: 0,
      }),
    ],
  },
  loan_term_sheet: {
    id: "loan_term_sheet",
    title: "Loan Term Sheet",
    description: "Key commercial terms from a loan term sheet.",
    fields: [
      field("borrower", "Borrower", "string", true, { aliases: ["Company"] }),
      field("lender", "Lender", "string", true, { aliases: ["Arranger", "Bank"] }),
      field("currency", "Currency", "currency", true, { aliases: ["Ccy"] }),
      field("facility_amount", "Facility Amount", "number", true, {
        aliases: ["Facility", "Loan Amount", "Commitment"], minimum: 0,
      }),
      field("spread_bps", "Spread", "number", false, {
        aliases: ["Spread (bps)", "Margin"], minimum: 0, maximum: 5000, unit: "bps",
      }),
      field("interest_rate_pct", "Interest Rate", "number", true, {
        aliases: ["All-in Rate", "Rate"], minimum: 0, maximum: 100, unit: "%",
      }),
      field("tenor_months", "Tenor (months)", "number", false, {
        aliases: ["Tenor", "Term (months)"], minimum: 1, maximum: 600, unit: "months",
      }),
      field("leverage_multiple", "Leverage Multiple", "number", false, {
        aliases: ["Leverage", "Multiple"], minimum: 0, maximum: 30, unit: "x",
      }),
      field("maturity_date", "Maturity Date", "date", false, { aliases: ["Maturity"] }),
    ],
  },
};

const FIELD_TYPES = ["string", "number", "date", "currency"];
const FIELD_NAME_RE = /^[a-z][a-z0-9_]{0,63}$/;

class ApiError extends Error {
  constructor(status, detail) {
    super(detail);
    this.status = status;
    this.detail = detail;
  }
}

function publicSchema(schema) {
  return {
    id: schema.id,
    title: schema.title,
    description: schema.description,
    fields: schema.fields.map((f) => ({
      name: f.name, label: f.label, type: f.type,
      required: f.required, unit: f.unit, description: f.description,
    })),
  };
}

function responseSchema(schema) {
  const entry = {
    type: "OBJECT",
    properties: {
      value: { type: "STRING", nullable: true },
      confidence: { type: "NUMBER" },
      source_snippet: { type: "STRING", nullable: true },
    },
    required: ["value", "confidence", "source_snippet"],
  };
  const properties = {};
  for (const f of schema.fields) properties[f.name] = entry;
  return {
    type: "OBJECT",
    properties,
    required: schema.fields.map((f) => f.name),
  };
}

function customField(spec) {
  if (!spec || typeof spec !== "object" || Array.isArray(spec)) {
    throw new ApiError(422, "Each custom field must be an object.");
  }
  const name = String(spec.name || "").trim().toLowerCase();
  if (!FIELD_NAME_RE.test(name)) {
    throw new ApiError(422,
      `Invalid custom field name '${name}': use lowercase letters, ` +
      "digits and underscores, starting with a letter.");
  }
  const type = String(spec.type || "string").trim().toLowerCase();
  if (!FIELD_TYPES.includes(type)) {
    throw new ApiError(422,
      `Invalid type '${type}' for field '${name}'. Allowed: ${FIELD_TYPES.join(", ")}.`);
  }
  const label = String(spec.label || name.replace(/_/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase())).trim();
  let aliases = spec.aliases || [];
  if (typeof aliases === "string") aliases = [aliases];
  return field(name, label, type, Boolean(spec.required), {
    aliases: aliases.map(String),
    minimum: typeof spec.minimum === "number" ? spec.minimum : null,
    maximum: typeof spec.maximum === "number" ? spec.maximum : null,
    unit: spec.unit ?? null,
    description: String(spec.description || ""),
  });
}

function resolveSchema(schemaId, customFields) {
  if (customFields != null && !Array.isArray(customFields)) {
    throw new ApiError(422, "custom_fields must be a JSON array.");
  }
  const custom = (customFields || []).map(customField);
  if (custom.length > 50) {
    throw new ApiError(422, "At most 50 custom fields per request.");
  }
  if (!schemaId || schemaId === "custom") {
    if (!custom.length) {
      throw new ApiError(422, "Provide schema_id (see GET /schemas) or custom_fields.");
    }
    return {
      id: "custom", title: "Custom Schema",
      description: "User-defined extraction fields.", fields: custom,
    };
  }
  const base = SCHEMAS[schemaId];
  if (!base) {
    throw new ApiError(404,
      `Unknown schema_id '${schemaId}'. Available: ` +
      `${Object.keys(SCHEMAS).sort().join(", ")} or 'custom' with custom_fields.`);
  }
  if (!custom.length) return base;
  const merged = new Map(base.fields.map((f) => [f.name, f]));
  for (const f of custom) merged.set(f.name, f);
  return { ...base, fields: [...merged.values()] };
}

// ---------------------------------------------------------------------------
// Normalization + validation (port of backend/app/validation.py)
// ---------------------------------------------------------------------------

const NUMBER_RE = /-?\d[\d,]*\.?\d*/;
const SUFFIX_MULTIPLIERS = [
  ["k", 1e3], ["m", 1e6], ["mn", 1e6], ["b", 1e9], ["bn", 1e9], ["cr", 1e7],
];
const CURRENCY_CODES = new Set(
  ["USD", "EUR", "GBP", "INR", "JPY", "AUD", "CAD", "CHF", "SGD", "AED"]);
const CURRENCY_SYMBOLS = { "$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "¥": "JPY" };

function parseNumber(raw) {
  if (raw == null) return null;
  if (typeof raw === "number") return Number.isFinite(raw) ? raw : null;
  const text = String(raw).trim().toLowerCase().replace(/−/g, "-");
  if (!text || ["n/a", "na", "-", "none", "null"].includes(text)) return null;
  const match = NUMBER_RE.exec(text);
  if (!match) return null;
  let value = parseFloat(match[0].replace(/,/g, ""));
  if (Number.isNaN(value)) return null;
  const suffix = text.slice(match.index + match[0].length)
    .trim().replace(/^[x×% ]+/, "").trim();
  for (const [token, factor] of SUFFIX_MULTIPLIERS) {
    if (suffix.startsWith(token) &&
        !suffix.startsWith("bps") && !suffix.startsWith("months")) {
      value *= factor;
      break;
    }
  }
  return value;
}

const MONTHS = {
  jan: 1, feb: 2, mar: 3, apr: 4, may: 5, jun: 6,
  jul: 7, aug: 8, sep: 9, oct: 10, nov: 11, dec: 12,
};

function isoDate(y, m, d) {
  y = +y; m = +m; d = +d;
  if (m < 1 || m > 12 || d < 1 || d > 31) return null;
  const dt = new Date(Date.UTC(y, m - 1, d));
  if (dt.getUTCFullYear() !== y || dt.getUTCMonth() !== m - 1 ||
      dt.getUTCDate() !== d) return null;
  return dt.toISOString().slice(0, 10);
}

function parseDate(raw) {
  if (raw == null) return null;
  const text = String(raw).trim();
  let m;
  // %Y-%m-%d and %Y/%m/%d
  if ((m = /^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$/.exec(text))) {
    return isoDate(m[1], m[2], m[3]);
  }
  // %d/%m/%Y, %d-%m-%Y (day-first, as in validation.py order)
  if ((m = /^(\d{1,2})[-/](\d{1,2})[-/](\d{4})$/.exec(text))) {
    return isoDate(m[3], m[2], m[1]) || isoDate(m[3], m[1], m[2]);
  }
  // %d %b %Y / %d %B %Y / %d-%b-%Y
  if ((m = /^(\d{1,2})[ -]([A-Za-z]{3,9})[ -](\d{4})$/.exec(text))) {
    const mon = MONTHS[m[2].slice(0, 3).toLowerCase()];
    if (mon) return isoDate(m[3], mon, m[1]);
  }
  // %b %d, %Y / %B %d, %Y
  if ((m = /^([A-Za-z]{3,9}) (\d{1,2}), (\d{4})$/.exec(text))) {
    const mon = MONTHS[m[1].slice(0, 3).toLowerCase()];
    if (mon) return isoDate(m[3], mon, m[2]);
  }
  return null;
}

function parseCurrency(raw) {
  if (raw == null) return null;
  const text = String(raw).trim();
  if (CURRENCY_SYMBOLS[text]) return CURRENCY_SYMBOLS[text];
  const code = /\b([A-Z]{3})\b/.exec(text.toUpperCase());
  if (code && CURRENCY_CODES.has(code[1])) return code[1];
  for (const [symbol, iso] of Object.entries(CURRENCY_SYMBOLS)) {
    if (text.includes(symbol)) return iso;
  }
  return null;
}

function normalizeValue(f, raw) {
  if (raw == null || (typeof raw === "string" && !raw.trim())) return null;
  if (f.type === "number") return parseNumber(raw);
  if (f.type === "date") return parseDate(raw);
  if (f.type === "currency") return parseCurrency(raw);
  return String(raw).trim();
}

function validate(schema, values) {
  const issues = [];
  const checks = [];
  let checksRun = 0;
  const addCheck = (name, status, detail) => checks.push({ name, status, detail });
  const issue = (fld, rule, severity, message) => {
    issues.push({ field: fld, rule, severity, message });
    addCheck(`${fld}:${rule}`, severity === "error" ? "fail" : "warn", message);
  };

  for (const f of schema.fields) {
    const value = values[f.name];
    checksRun += 1;
    if (value == null) {
      if (f.required) {
        issue(f.name, "required", "error", `${f.label} is required but missing.`);
      } else {
        addCheck(`${f.name}:required`, "pass", `${f.label} is optional and absent.`);
      }
      continue;
    }
    addCheck(`${f.name}:required`, "pass", `${f.label} present.`);
    if (f.type === "number") {
      checksRun += 1;
      if (typeof value !== "number" || Number.isNaN(value)) {
        issue(f.name, "type", "error", `${f.label} is not numeric: ${value}.`);
        continue;
      }
      let rangeOk = true;
      if (f.minimum != null && value < f.minimum) {
        rangeOk = false;
        issue(f.name, "range", "error",
          `${f.label} ${value} is below minimum ${f.minimum}.`);
      }
      if (f.maximum != null && value > f.maximum) {
        rangeOk = false;
        issue(f.name, "range", "error",
          `${f.label} ${value} exceeds maximum ${f.maximum}.`);
      }
      if (rangeOk) addCheck(`${f.name}:range`, "pass", `${f.label} ${value} in range.`);
    }
    if (f.type === "date") {
      checksRun += 1;
      if (parseDate(value) == null) {
        issue(f.name, "date_format", "error",
          `${f.label} is not a valid date: ${value}.`);
      } else {
        addCheck(`${f.name}:date_format`, "pass", `${f.label} is ISO date ${value}.`);
      }
    }
  }

  // Cross-field: invoice total = subtotal + tax (1 cent/unit tolerance).
  if (schema.id === "invoice") {
    const { subtotal, tax_amount: tax, total_amount: total } = values;
    if ([subtotal, tax, total].every((v) => typeof v === "number")) {
      checksRun += 1;
      if (Math.abs(subtotal + tax - total) > 0.01) {
        issue("total_amount", "cross_field", "error",
          `Total ${total} != subtotal ${subtotal} + tax ${tax} (= ${subtotal + tax}).`);
      } else {
        addCheck("total_amount:cross_field", "pass",
          `Total ${total} = subtotal ${subtotal} + tax ${tax}.`);
      }
    }
  }
  // Cross-field: all-in rate should normally cover the spread alone.
  const spread = values.spread_bps;
  const rate = values.interest_rate_pct;
  if (typeof spread === "number" && typeof rate === "number") {
    checksRun += 1;
    if (spread / 100 > rate) {
      issue("interest_rate_pct", "cross_field", "warning",
        `Spread ${spread} bps (${(spread / 100).toFixed(2)}%) exceeds the ` +
        `all-in interest rate ${rate}% — check the extraction.`);
    } else {
      addCheck("interest_rate_pct:cross_field", "pass",
        `Spread ${spread} bps within all-in rate ${rate}%.`);
    }
  }
  // Cross-field: end date should not precede start date.
  const start = values.valuation_date || values.invoice_date;
  const end = values.maturity_date || values.due_date;
  if (start && end && parseDate(start) && parseDate(end)) {
    checksRun += 1;
    if (parseDate(end) < parseDate(start)) {
      issue("maturity_date", "cross_field", "warning",
        `End date ${end} is before start date ${start}.`);
    } else {
      addCheck("maturity_date:cross_field", "pass",
        `End date ${end} is on/after start date ${start}.`);
    }
  }

  const errors = issues.filter((i) => i.severity === "error");
  const warnings = issues.filter((i) => i.severity === "warning");
  const penalty = errors.length * 1.0 + warnings.length * 0.25;
  const score = checksRun === 0
    ? 1.0
    : Math.max(0, Math.round((1 - penalty / checksRun) * 1000) / 1000);
  return {
    passed: errors.length === 0,
    score,
    quality_score: score,
    checks_run: checksRun,
    checks,
    errors,
    warnings,
  };
}

// ---------------------------------------------------------------------------
// Document parsing (mirror of backend/app/documents.py, Worker-native)
// ---------------------------------------------------------------------------

const SUPPORTED = {
  ".pdf": ["pdf", "application/pdf"],
  ".docx": ["docx",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"],
  ".txt": ["txt", "text/plain"],
  ".md": ["md", "text/markdown"],
  ".csv": ["csv", "text/csv"],
  ".png": ["image", "image/png"],
  ".jpg": ["image", "image/jpeg"],
  ".jpeg": ["image", "image/jpeg"],
  ".webp": ["image", "image/webp"],
};

function base64Encode(bytes) {
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

function parseCsvRows(text) {
  const rows = [];
  let row = [], cell = "", inQuotes = false;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (inQuotes) {
      if (c === '"' && text[i + 1] === '"') { cell += '"'; i++; }
      else if (c === '"') inQuotes = false;
      else cell += c;
    } else if (c === '"') inQuotes = true;
    else if (c === ",") { row.push(cell); cell = ""; }
    else if (c === "\n" || c === "\r") {
      if (c === "\r" && text[i + 1] === "\n") i++;
      row.push(cell); cell = "";
      if (row.some((v) => v.trim())) rows.push(row);
      row = [];
    } else cell += c;
  }
  row.push(cell);
  if (row.some((v) => v.trim())) rows.push(row);
  return rows;
}

function renderCsv(text) {
  const rows = parseCsvRows(text);
  if (!rows.length) return text;
  const header = rows[0];
  const lines = [header.join(" | ")];
  for (const row of rows.slice(1)) {
    if (row.length === header.length && header.length > 1) {
      lines.push(header.map((h, i) => `${h}: ${row[i]}`).join(", "));
    } else {
      lines.push(row.join(" | "));
    }
  }
  return lines.join("\n");
}

// Minimal ZIP reader: walk local file headers; fall back to the central
// directory when sizes are deferred to data descriptors (flag bit 3).
function zipEntries(bytes) {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const decoder = new TextDecoder();
  const entries = new Map();
  let offset = 0;
  while (offset + 30 <= bytes.length &&
         view.getUint32(offset, true) === 0x04034b50) {
    const flags = view.getUint16(offset + 6, true);
    const method = view.getUint16(offset + 8, true);
    const compSize = view.getUint32(offset + 18, true);
    const nameLen = view.getUint16(offset + 26, true);
    const extraLen = view.getUint16(offset + 28, true);
    const nameStart = offset + 30;
    const name = decoder.decode(bytes.subarray(nameStart, nameStart + nameLen));
    const dataStart = nameStart + nameLen + extraLen;
    if (flags & 0x08) break; // sizes in data descriptor: use central dir
    entries.set(name, { method, data: bytes.subarray(dataStart, dataStart + compSize) });
    offset = dataStart + compSize;
  }
  if (entries.size) return entries;

  // Central directory fallback.
  for (let i = bytes.length - 22; i >= 0; i--) {
    if (view.getUint32(i, true) !== 0x06054b50) continue;
    const count = view.getUint16(i + 10, true);
    let p = view.getUint32(i + 16, true);
    for (let n = 0; n < count && p + 46 <= bytes.length; n++) {
      if (view.getUint32(p, true) !== 0x02014b50) break;
      const method = view.getUint16(p + 10, true);
      const compSize = view.getUint32(p + 20, true);
      const nameLen = view.getUint16(p + 28, true);
      const extraLen = view.getUint16(p + 30, true);
      const commentLen = view.getUint16(p + 32, true);
      const localOffset = view.getUint32(p + 42, true);
      const name = decoder.decode(bytes.subarray(p + 46, p + 46 + nameLen));
      const lNameLen = view.getUint16(localOffset + 26, true);
      const lExtraLen = view.getUint16(localOffset + 28, true);
      const dataStart = localOffset + 30 + lNameLen + lExtraLen;
      entries.set(name, {
        method, data: bytes.subarray(dataStart, dataStart + compSize),
      });
      p += 46 + nameLen + extraLen + commentLen;
    }
    break;
  }
  return entries;
}

async function inflateRaw(data) {
  const stream = new Blob([data]).stream()
    .pipeThrough(new DecompressionStream("deflate-raw"));
  return new Uint8Array(await new Response(stream).arrayBuffer());
}

async function parseDocx(bytes) {
  let xml;
  try {
    const entry = zipEntries(bytes).get("word/document.xml");
    if (!entry) throw new Error("word/document.xml not found");
    const raw = entry.method === 8 ? await inflateRaw(entry.data) : entry.data;
    xml = new TextDecoder().decode(raw);
  } catch (err) {
    throw new ApiError(400, `Could not read DOCX file: ${err.message}`);
  }
  const text = xml
    .replace(/<w:tab[^>]*\/>/g, "\t")
    .replace(/<\/w:p>/g, "\n")
    .replace(/<\/w:tr>/g, "\n")
    .replace(/<\/w:tc>/g, " | ")
    .replace(/<[^>]+>/g, "")
    .replace(/&lt;/g, "<").replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"').replace(/&apos;/g, "'")
    .replace(/&amp;/g, "&");
  return text.split("\n").map((l) => l.trim()).filter(Boolean).join("\n");
}

function countPdfPages(bytes) {
  // Rough page count from page objects; Gemini sees the real file anyway.
  const text = new TextDecoder("latin1").decode(bytes);
  const matches = text.match(/\/Type\s*\/Page(?![s\w])/g);
  return matches ? matches.length : null;
}

async function parseUpload(filename, bytes) {
  if (!bytes.length) throw new ApiError(400, "Uploaded file is empty.");
  const dot = (filename || "").lastIndexOf(".");
  const ext = dot >= 0 ? filename.slice(dot).toLowerCase() : "";
  if (!SUPPORTED[ext]) {
    throw new ApiError(415,
      `Unsupported file type '${ext || filename}'. Supported: ` +
      "PDF, DOCX, TXT, MD, CSV, PNG, JPG, WebP.");
  }
  const [fileType, mimeType] = SUPPORTED[ext];
  const doc = {
    filename: (filename || `document${ext}`).split(/[\\/]/).pop(),
    file_type: fileType,
    type: fileType,
    mime_type: mimeType,
    size_bytes: bytes.length,
    size: bytes.length,
    pages: null,
    text: null,
    inlineMime: null,
    inlineData: null,
  };
  if (fileType === "pdf") {
    doc.pages = countPdfPages(bytes);
    doc.inlineMime = mimeType;
    doc.inlineData = bytes;
  } else if (fileType === "image") {
    doc.inlineMime = mimeType;
    doc.inlineData = bytes;
  } else if (fileType === "docx") {
    doc.text = await parseDocx(bytes);
  } else {
    const text = new TextDecoder().decode(bytes);
    doc.text = fileType === "csv" ? renderCsv(text) : text;
  }
  if (!doc.text && !doc.inlineData) {
    throw new ApiError(400, "No readable content found in the uploaded file.");
  }
  return doc;
}

function documentMetadata(doc) {
  if (!doc) return null;
  return {
    filename: doc.filename,
    file_type: doc.file_type,
    type: doc.type,
    mime_type: doc.mime_type,
    size_bytes: doc.size_bytes,
    size: doc.size,
    pages: doc.pages,
  };
}

// ---------------------------------------------------------------------------
// Gemini transport: AI Studio key OR Vertex AI service account (JWT OAuth2)
// ---------------------------------------------------------------------------

function credentialRoute(env) {
  if (env.GOOGLE_SERVICE_ACCOUNT_JSON) return "vertex_service_account";
  if (env.GEMINI_API_KEY) return "ai_studio_api_key";
  return null;
}

function base64Url(bytes) {
  return base64Encode(bytes).replace(/\+/g, "-").replace(/\//g, "_")
    .replace(/=+$/, "");
}

let tokenCache = { key: null, token: null, expiresAt: 0 };

async function vertexAccessToken(env) {
  let info;
  try {
    info = JSON.parse(env.GOOGLE_SERVICE_ACCOUNT_JSON);
  } catch {
    throw new ApiError(502, "GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON.");
  }
  const now = Math.floor(Date.now() / 1000);
  if (tokenCache.key === info.client_email && tokenCache.token &&
      tokenCache.expiresAt - 60 > now) {
    return { token: tokenCache.token, info };
  }
  const header = { alg: "RS256", typ: "JWT" };
  const claims = {
    iss: info.client_email,
    scope: "https://www.googleapis.com/auth/cloud-platform",
    aud: "https://oauth2.googleapis.com/token",
    iat: now,
    exp: now + 3600,
  };
  const enc = new TextEncoder();
  const signingInput =
    `${base64Url(enc.encode(JSON.stringify(header)))}.` +
    `${base64Url(enc.encode(JSON.stringify(claims)))}`;
  let signature;
  try {
    const pemBody = String(info.private_key || "")
      .replace(/-----BEGIN PRIVATE KEY-----/, "")
      .replace(/-----END PRIVATE KEY-----/, "")
      .replace(/\s+/g, "");
    const der = Uint8Array.from(atob(pemBody), (c) => c.charCodeAt(0));
    const key = await crypto.subtle.importKey(
      "pkcs8", der,
      { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
      false, ["sign"]);
    signature = new Uint8Array(await crypto.subtle.sign(
      "RSASSA-PKCS1-v1_5", key, enc.encode(signingInput)));
  } catch (err) {
    throw new ApiError(502, `Vertex AI authentication failed: ${err.message}`);
  }
  const jwt = `${signingInput}.${base64Url(signature)}`;
  let response;
  try {
    response = await fetch("https://oauth2.googleapis.com/token", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "urn:ietf:params:oauth:grant-type:jwt-bearer",
        assertion: jwt,
      }),
    });
  } catch (err) {
    throw new ApiError(502, `Vertex AI authentication failed: ${err.message}`);
  }
  if (!response.ok) {
    const detail = (await response.text()).slice(0, 300);
    throw new ApiError(502,
      `Vertex AI authentication failed (HTTP ${response.status}): ${detail}`);
  }
  const body = await response.json();
  tokenCache = {
    key: info.client_email,
    token: body.access_token,
    expiresAt: now + (body.expires_in || 3600),
  };
  return { token: body.access_token, info };
}

async function geminiRequest(env) {
  const model = env.GEMINI_MODEL || "gemini-2.5-flash";
  if (credentialRoute(env) === "vertex_service_account") {
    const { token, info } = await vertexAccessToken(env);
    const project = env.GOOGLE_CLOUD_PROJECT || info.project_id;
    if (!project) {
      throw new ApiError(502,
        "Vertex AI project unknown: set GOOGLE_CLOUD_PROJECT or use " +
        "a service-account JSON containing project_id.");
    }
    const location = env.GOOGLE_CLOUD_LOCATION || "us-central1";
    const host = location === "global"
      ? "aiplatform.googleapis.com"
      : `${location}-aiplatform.googleapis.com`;
    return {
      model,
      url: `https://${host}/v1/projects/${project}/locations/${location}` +
        `/publishers/google/models/${model}:generateContent`,
      headers: { Authorization: `Bearer ${token}` },
    };
  }
  return {
    model,
    url: "https://generativelanguage.googleapis.com/v1beta/models/" +
      `${model}:generateContent`,
    headers: { "x-goog-api-key": env.GEMINI_API_KEY },
  };
}

async function callGemini(env, schema, parts) {
  const { url, headers } = await geminiRequest(env);
  const payload = {
    contents: [{ role: "user", parts }],
    generationConfig: {
      temperature: 0,
      maxOutputTokens: MAX_OUTPUT_TOKENS,
      responseMimeType: "application/json",
      responseSchema: responseSchema(schema),
    },
  };
  let response;
  try {
    response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...headers },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(GEMINI_TIMEOUT_MS),
    });
  } catch (err) {
    throw new ApiError(502, `Gemini request failed: ${err.message}`);
  }
  if (!response.ok) {
    const detail = (await response.text()).slice(0, 300);
    throw new ApiError(502,
      `Gemini request failed (HTTP ${response.status}): ${detail}`);
  }
  let body;
  try {
    body = await response.json();
  } catch (err) {
    throw new ApiError(502, `Gemini request failed: ${err.message}`);
  }
  const partsOut = body?.candidates?.[0]?.content?.parts;
  if (!Array.isArray(partsOut)) {
    throw new ApiError(502, "Unexpected Gemini response shape.");
  }
  return partsOut.map((p) => p.text || "").join("");
}

function buildPrompt(schema, documentText) {
  const fieldLines = schema.fields.map((f) =>
    `- "${f.name}" (${f.type}` +
    (f.unit ? `, unit ${f.unit}` : "") +
    (f.required ? ", required" : "") +
    `): ${f.description || f.label}`).join("\n");
  let prompt =
    "You are a document extraction engine. Extract the fields below " +
    "from the attached document. For each field return the raw value " +
    "exactly as written in the document (keep units and formatting, " +
    'e.g. "450 bps", "4.5x", "$12,500,000"), a confidence between ' +
    "0 and 1, and a short exact source snippet as evidence. Use null " +
    "value and null snippet when a field is absent. Do not invent " +
    `values.\n\nFields:\n${fieldLines}`;
  prompt += documentText
    ? `\n\nDocument text:\n"""\n${documentText}\n"""`
    : "\n\nThe document is attached as a file.";
  return prompt;
}

function parseModelJson(text) {
  const cleaned = text.trim()
    .replace(/^```(?:json)?/m, "").replace(/```$/m, "").trim();
  return JSON.parse(cleaned);
}

async function geminiExtract(env, schema, documentText, inlineMime, inlineData, trace, started) {
  const parts = [{ text: buildPrompt(schema, documentText) }];
  if (inlineData && inlineMime) {
    parts.push({
      inlineData: { mimeType: inlineMime, data: base64Encode(inlineData) },
    });
  }
  const text = await callGemini(env, schema, parts);
  let parsed;
  try {
    parsed = parseModelJson(text);
  } catch {
    addTrace(trace, "repair",
      "Model returned malformed JSON; requesting repair.", started);
    const repairParts = [{
      text: "The following was meant to be a single JSON object but is " +
        "malformed. Return ONLY the corrected JSON object, no prose.\n\n" +
        text.slice(0, 20_000),
    }];
    try {
      parsed = parseModelJson(await callGemini(env, schema, repairParts));
    } catch (err) {
      if (err instanceof ApiError) throw err;
      throw new ApiError(502, "Gemini returned malformed JSON twice.");
    }
  }
  const found = {};
  for (const f of schema.fields) {
    const entry = parsed?.[f.name];
    let raw, confidence, snippet;
    if (entry && typeof entry === "object") {
      raw = entry.value;
      confidence = entry.confidence ?? 0.8;
      snippet = entry.source_snippet ?? null;
    } else {
      raw = entry; confidence = 0.8; snippet = null;
    }
    if (raw != null && String(raw).trim() !== "") {
      confidence = Number(confidence);
      if (Number.isNaN(confidence)) confidence = 0.8;
      found[f.name] = {
        raw, confidence: Math.min(1, Math.max(0, confidence)), snippet,
      };
    }
  }
  return found;
}

// ---------------------------------------------------------------------------
// Pipeline
// ---------------------------------------------------------------------------

function addTrace(trace, stage, detail, started) {
  const ms = Math.round((Date.now() - started) * 10) / 10;
  trace.push({ stage, step: stage, detail, ms, elapsed_ms: ms });
}

async function extract(env, schema, { documentText, inlineMime, inlineData, document }) {
  const started = Date.now();
  const trace = [];
  const source = documentText
    ? `${documentText.length} chars of text`
    : `inline ${inlineMime} file`;
  addTrace(trace, "parse",
    `Received ${source}; schema '${schema.id}' with ${schema.fields.length} fields.`,
    started);

  if (!credentialRoute(env)) {
    throw new ApiError(503, "Extraction engine not configured");
  }
  const model = env.GEMINI_MODEL || "gemini-2.5-flash";
  const rawFields = await geminiExtract(
    env, schema, documentText, inlineMime, inlineData, trace, started);
  addTrace(trace, "extract",
    `Gemini (${model}, ${credentialRoute(env)}) extracted ` +
    `${Object.keys(rawFields).length}/${schema.fields.length} fields.`, started);

  const fields = [];
  const values = {};
  for (const f of schema.fields) {
    const hit = rawFields[f.name] || { raw: null, confidence: 0, snippet: null };
    const value = normalizeValue(f, hit.raw);
    values[f.name] = value;
    fields.push({
      name: f.name,
      label: f.label,
      value,
      normalized: value,
      raw_value: hit.raw,
      confidence: value != null ? Math.round(hit.confidence * 1000) / 1000 : 0,
      evidence: hit.snippet,
      evidence_snippet: hit.snippet,
      source_snippet: hit.snippet,
      unit: f.unit,
    });
  }
  addTrace(trace, "normalize",
    "Multiplier-aware numeric, date and currency normalization applied.", started);

  const validation = validate(schema, values);
  addTrace(trace, "validate",
    `${validation.checks_run} checks, ${validation.errors.length} errors, ` +
    `${validation.warnings.length} warnings, score ${validation.score}.`, started);
  addTrace(trace, "output", "Structured data ready for downstream use.", started);

  return {
    schema_id: schema.id,
    mode: "gemini",
    model,
    cached: false,
    document: documentMetadata(document),
    fields,
    data: values,
    validation,
    quality_score: validation.score,
    trace,
    warnings: [],
    processing_ms: Math.round((Date.now() - started) * 10) / 10,
  };
}

// ---------------------------------------------------------------------------
// HTTP layer: CORS, rate limiting, routes
// ---------------------------------------------------------------------------

// Best-effort per-IP rate limiting. The map lives in one isolate's memory,
// so limits are approximate across Cloudflare's edge (a hard limit would
// need Durable Objects / KV); it still bounds abuse from a single client
// hitting a warm isolate, which is the realistic portfolio-traffic case.
const rateHits = new Map();

function checkRateLimit(bucket, ip) {
  const limit = RATE_LIMITS[bucket];
  const now = Date.now();
  const key = `${bucket}:${ip}`;
  const hits = (rateHits.get(key) || []).filter((t) => t > now - RATE_WINDOW_MS);
  if (hits.length >= limit) {
    rateHits.set(key, hits);
    throw new ApiError(429, "Rate limit exceeded. Please retry shortly.");
  }
  hits.push(now);
  rateHits.set(key, hits);
  if (rateHits.size > 10_000) rateHits.clear();
}

function corsHeaders(request, env) {
  const origin = request.headers.get("Origin") || "";
  const allowed = (env.CORS_ORIGINS || "https://umangpurwar03.github.io")
    .split(",").map((o) => o.trim()).filter(Boolean);
  const isLocalhost = /^https?:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/.test(origin);
  if (!allowed.includes(origin) && !isLocalhost) return {};
  return {
    "Access-Control-Allow-Origin": origin,
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
    "Vary": "Origin",
  };
}

function jsonResponse(request, env, status, body) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...corsHeaders(request, env) },
  });
}

async function handleExtractText(request, env) {
  checkRateLimit("text", request.headers.get("CF-Connecting-IP") || "unknown");
  let payload;
  try {
    payload = await request.json();
  } catch {
    throw new ApiError(422, "Request body must be JSON.");
  }
  const schema = resolveSchema(payload?.schema_id, payload?.custom_fields);
  const documentText = payload?.document_text;
  if (typeof documentText !== "string" || !documentText.length) {
    throw new ApiError(422, "document_text is required.");
  }
  if (documentText.length > MAX_DOCUMENT_CHARS) {
    throw new ApiError(413,
      `document_text exceeds ${MAX_DOCUMENT_CHARS} characters.`);
  }
  return extract(env, schema, { documentText });
}

async function handleExtractFile(request, env) {
  checkRateLimit("file", request.headers.get("CF-Connecting-IP") || "unknown");
  let form;
  try {
    form = await request.formData();
  } catch {
    throw new ApiError(422, "Request must be multipart form data.");
  }
  const file = form.get("file");
  if (!file || typeof file === "string") {
    throw new ApiError(422, "file is required.");
  }
  let customFields = null;
  const rawCustom = form.get("custom_fields");
  if (rawCustom) {
    try {
      customFields = JSON.parse(rawCustom);
      if (!Array.isArray(customFields)) {
        throw new Error("custom_fields must be a JSON array.");
      }
    } catch (err) {
      throw new ApiError(422, `Invalid custom_fields: ${err.message}`);
    }
  }
  const schema = resolveSchema(form.get("schema_id") || null, customFields);
  if (file.size > MAX_FILE_BYTES) {
    throw new ApiError(413,
      `File exceeds the ${MAX_FILE_BYTES / (1024 * 1024)} MB upload limit.`);
  }
  const bytes = new Uint8Array(await file.arrayBuffer());
  const document = await parseUpload(file.name || "document", bytes);
  let text = document.text;
  if (text && text.length > MAX_DOCUMENT_CHARS) {
    text = text.slice(0, MAX_DOCUMENT_CHARS);
  }
  return extract(env, schema, {
    documentText: text,
    inlineMime: document.inlineMime,
    inlineData: document.inlineData,
    document,
  });
}

async function handle(request, env) {
  const url = new URL(request.url);
  const path = url.pathname.replace(/\/+$/, "") || "/";
  if (request.method === "OPTIONS") {
    return new Response(null, { status: 204, headers: corsHeaders(request, env) });
  }
  try {
    if (path === "/health" && request.method === "GET") {
      return jsonResponse(request, env, 200, {
        status: "ok",
        service: "document-to-data-platform",
        engine_configured: Boolean(credentialRoute(env)),
        credential_route: credentialRoute(env),
        model: env.GEMINI_MODEL || "gemini-2.5-flash",
        demo_mode: false,
      });
    }
    if (path === "/schemas" && request.method === "GET") {
      return jsonResponse(request, env, 200, {
        schemas: Object.values(SCHEMAS).map(publicSchema),
      });
    }
    if (path === "/extract" && request.method === "POST") {
      return jsonResponse(request, env, 200, await handleExtractText(request, env));
    }
    if (path === "/extract/file" && request.method === "POST") {
      return jsonResponse(request, env, 200, await handleExtractFile(request, env));
    }
    if (["/health", "/schemas", "/extract", "/extract/file"].includes(path)) {
      throw new ApiError(405, "Method not allowed.");
    }
    throw new ApiError(404, "Not found.");
  } catch (err) {
    if (err instanceof ApiError) {
      return jsonResponse(request, env, err.status, { detail: err.detail });
    }
    return jsonResponse(request, env, 500, { detail: `Internal error: ${err.message}` });
  }
}

export default {
  fetch(request, env) {
    return handle(request, env);
  },
};

// Exported for the node unit test; harmless in the Worker runtime.
export {
  parseNumber, parseDate, parseCurrency, normalizeValue,
  validate, resolveSchema, SCHEMAS,
};
