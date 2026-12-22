"""Extraction pipeline: Parse -> Extract -> Normalize -> Validate -> Output.

The extraction engine is Google Gemini with structured JSON output,
reached through whichever credential route is configured:

- AI Studio API key (``GEMINI_API_KEY``) — generativelanguage REST API,
  key in the ``x-goog-api-key`` header.
- Service account (``GOOGLE_SERVICE_ACCOUNT_JSON``) — OAuth2 access token
  via google-auth, Vertex AI ``generateContent`` endpoint.

Uploaded PDFs/images are attached as inline multimodal data; parsed text
is included alongside when available. Malformed model JSON gets one
repair retry. If no credentials are configured the pipeline raises
:class:`EngineNotConfigured` (HTTP 503) — the product never fabricates
results. A deterministic alias/key-value extractor exists only behind
``ALLOW_DEMO_MODE=true`` for local development and tests, and is always
labelled ``mode="demo"``.

Every field carries a confidence score and the evidence snippet it came
from; normalization + validation are deterministic (see validation.py).
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field as dc_field
from typing import Any

import httpx

from .config import Settings, settings as default_settings
from .schemas import ExtractionSchema, Field
from .validation import normalize_value, validate

AI_STUDIO_ENDPOINT = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    "{model}:generateContent"
)
VERTEX_ENDPOINT = (
    "https://{host}/v1/projects/{project}/locations/{location}"
    "/publishers/google/models/{model}:generateContent"
)


class GeminiError(RuntimeError):
    """The model call failed (network, auth, quota, bad response)."""


class EngineNotConfigured(RuntimeError):
    """No Gemini credentials configured and demo mode not allowed."""


@dataclass
class ExtractedField:
    name: str
    label: str
    value: Any
    raw_value: Any
    confidence: float
    source_snippet: str | None
    unit: str | None = None

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "label": self.label,
            "value": self.value,
            "normalized": self.value,
            "raw_value": self.raw_value,
            "confidence": round(self.confidence, 3),
            "source_snippet": self.source_snippet,
            "evidence_snippet": self.source_snippet,
            "unit": self.unit,
        }


@dataclass
class ExtractionResult:
    schema_id: str
    mode: str  # "gemini" | "demo" (demo only when explicitly allowed)
    fields: list[ExtractedField]
    validation: dict
    model: str | None = None
    document: dict | None = None
    trace: list[dict] = dc_field(default_factory=list)
    warnings: list[str] = dc_field(default_factory=list)
    cached: bool = False
    processing_ms: float | None = None

    def to_dict(self) -> dict:
        return {
            "schema_id": self.schema_id,
            "mode": self.mode,
            "model": self.model,
            "cached": self.cached,
            "document": self.document,
            "fields": [f.to_dict() for f in self.fields],
            "data": {f.name: f.value for f in self.fields},
            "validation": self.validation,
            "quality_score": self.validation.get("score"),
            "trace": self.trace,
            "warnings": self.warnings,
            "processing_ms": self.processing_ms,
        }


def _trace(trace: list[dict], step: str, detail: str, started: float) -> None:
    trace.append({
        "step": step,
        "detail": detail,
        "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
    })


# --------------------------------------------------------------------------
# Deterministic extractor — LOCAL DEV / TESTS ONLY (ALLOW_DEMO_MODE=true)
# --------------------------------------------------------------------------

def _label_pattern(field: Field) -> re.Pattern:
    labels = sorted({field.label, *field.aliases}, key=len, reverse=True)
    alternation = "|".join(re.escape(label) for label in labels)
    return re.compile(
        rf"^\s*(?:{alternation})\s*[:\-–]\s*(.+?)\s*$",
        re.IGNORECASE | re.MULTILINE,
    )


def demo_extract(
    schema: ExtractionSchema, document_text: str
) -> dict[str, tuple[Any, float, str | None]]:
    """Return {field_name: (raw_value, confidence, source_snippet)}."""
    found: dict[str, tuple[Any, float, str | None]] = {}
    for field in schema.fields:
        match = _label_pattern(field).search(document_text)
        if match:
            raw = match.group(1).strip()
            exact = match.group(0).strip().lower().startswith(field.label.lower())
            found[field.name] = (raw, 0.95 if exact else 0.85, match.group(0).strip())
    return found


# --------------------------------------------------------------------------
# Gemini transport: AI Studio key OR Vertex AI service account
# --------------------------------------------------------------------------

_token_lock = threading.Lock()
_token_cache: dict[str, tuple[str, float]] = {}  # sa-hash -> (token, expiry)


def _vertex_access_token(settings: Settings) -> str:
    """OAuth2 access token from the service-account JSON, cached to expiry."""
    cache_id = hashlib.sha256(
        settings.google_service_account_json.encode("utf-8")
    ).hexdigest()
    now = time.time()
    with _token_lock:
        cached = _token_cache.get(cache_id)
        if cached and cached[1] - 60 > now:
            return cached[0]
    try:
        info = json.loads(settings.google_service_account_json)
    except json.JSONDecodeError as exc:
        raise GeminiError(
            "GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON."
        ) from exc
    try:
        from google.auth.transport.requests import Request as AuthRequest
        from google.oauth2 import service_account

        credentials = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        credentials.refresh(AuthRequest())
    except Exception as exc:  # auth library raises several error types
        raise GeminiError(f"Vertex AI authentication failed: {exc}") from exc
    expiry = credentials.expiry.timestamp() if credentials.expiry else now + 3000
    with _token_lock:
        _token_cache[cache_id] = (credentials.token, expiry)
    return credentials.token


def _gemini_request(
    settings: Settings,
) -> tuple[str, dict[str, str]]:
    """Endpoint URL + auth headers for the configured credential route."""
    if settings.credential_route == "vertex_service_account":
        project = settings.resolved_project
        if not project:
            raise GeminiError(
                "Vertex AI project unknown: set GOOGLE_CLOUD_PROJECT or use "
                "a service-account JSON containing project_id."
            )
        location = settings.google_cloud_location
        host = (
            "aiplatform.googleapis.com"
            if location == "global"
            else f"{location}-aiplatform.googleapis.com"
        )
        url = VERTEX_ENDPOINT.format(
            host=host, project=project, location=location,
            model=settings.gemini_model,
        )
        return url, {"Authorization": f"Bearer {_vertex_access_token(settings)}"}
    url = AI_STUDIO_ENDPOINT.format(model=settings.gemini_model)
    # Key travels in a header from server-side config, never in code,
    # never to the browser.
    return url, {"x-goog-api-key": settings.gemini_api_key}


def _call_gemini(
    schema: ExtractionSchema,
    parts: list[dict],
    settings: Settings,
) -> str:
    url, auth_headers = _gemini_request(settings)
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "temperature": 0,
            "maxOutputTokens": settings.max_output_tokens,
            "responseMimeType": "application/json",
            "responseSchema": schema.response_schema(),
        },
    }
    try:
        response = httpx.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json", **auth_headers},
            timeout=settings.request_timeout_seconds,
        )
        response.raise_for_status()
        body = response.json()
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text[:300] if exc.response is not None else ""
        raise GeminiError(
            f"Gemini request failed (HTTP {exc.response.status_code}): {detail}"
        ) from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise GeminiError(f"Gemini request failed: {exc}") from exc
    try:
        return "".join(
            part.get("text", "")
            for part in body["candidates"][0]["content"]["parts"]
        )
    except (KeyError, IndexError, TypeError) as exc:
        raise GeminiError("Unexpected Gemini response shape.") from exc


def _prompt(schema: ExtractionSchema, document_text: str | None) -> str:
    field_lines = "\n".join(
        f'- "{f.name}" ({f.type}'
        + (f", unit {f.unit}" if f.unit else "")
        + (", required" if f.required else "")
        + f"): {f.description or f.label}"
        for f in schema.fields
    )
    prompt = (
        "You are a document extraction engine. Extract the fields below "
        "from the attached document. For each field return the raw value "
        "exactly as written in the document (keep units and formatting, "
        "e.g. \"450 bps\", \"4.5x\", \"$12,500,000\"), a confidence between "
        "0 and 1, and a short exact source snippet as evidence. Use null "
        "value and null snippet when a field is absent. Do not invent "
        f"values.\n\nFields:\n{field_lines}"
    )
    if document_text:
        prompt += f"\n\nDocument text:\n\"\"\"\n{document_text}\n\"\"\""
    else:
        prompt += "\n\nThe document is attached as a file."
    return prompt


def _parse_model_json(text: str) -> dict:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?|```$", "", cleaned, flags=re.MULTILINE).strip()
    return json.loads(cleaned)


def gemini_extract(
    schema: ExtractionSchema,
    document_text: str | None,
    inline_mime: str | None,
    inline_data: bytes | None,
    settings: Settings,
    trace: list[dict],
    started: float,
) -> dict[str, tuple[Any, float, str | None]]:
    parts: list[dict] = [{"text": _prompt(schema, document_text)}]
    if inline_data is not None and inline_mime:
        parts.append({
            "inlineData": {
                "mimeType": inline_mime,
                "data": base64.b64encode(inline_data).decode("ascii"),
            }
        })
    text = _call_gemini(schema, parts, settings)
    try:
        parsed = _parse_model_json(text)
    except json.JSONDecodeError:
        # Repair retry: hand the malformed output back once for fixing.
        _trace(trace, "repair",
               "Model returned malformed JSON; requesting repair.", started)
        repair_parts = [{
            "text": (
                "The following was meant to be a single JSON object but is "
                "malformed. Return ONLY the corrected JSON object, no "
                "prose.\n\n" + text[:20_000]
            )
        }]
        parsed = _parse_model_json(_call_gemini(schema, repair_parts, settings))

    found: dict[str, tuple[Any, float, str | None]] = {}
    for field in schema.fields:
        entry = parsed.get(field.name)
        if isinstance(entry, dict):
            raw = entry.get("value")
            confidence = entry.get("confidence", 0.8)
            snippet = entry.get("source_snippet")
        else:  # tolerate flat {field: value} responses
            raw, confidence, snippet = entry, 0.8, None
        if raw is not None and str(raw).strip() != "":
            try:
                confidence = min(1.0, max(0.0, float(confidence)))
            except (TypeError, ValueError):
                confidence = 0.8
            found[field.name] = (raw, confidence, snippet)
    return found


# --------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------

def extract(
    schema: ExtractionSchema,
    document_text: str | None = None,
    settings: Settings = default_settings,
    inline_mime: str | None = None,
    inline_data: bytes | None = None,
    document: dict | None = None,
) -> ExtractionResult:
    started = time.monotonic()
    trace: list[dict] = []
    warnings: list[str] = []

    source = (
        f"{len(document_text)} chars of text" if document_text
        else f"inline {inline_mime} file"
    )
    _trace(trace, "parse",
           f"Received {source}; schema '{schema.id}' with "
           f"{len(schema.fields)} fields.", started)

    if settings.engine_configured:
        mode = "gemini"
        model: str | None = settings.gemini_model
        # No silent fallback: a model failure surfaces as an error so the
        # product never presents fabricated extraction as real.
        raw_fields = gemini_extract(
            schema, document_text, inline_mime, inline_data,
            settings, trace, started,
        )
        _trace(trace, "extract",
               f"Gemini ({model}, {settings.credential_route}) extracted "
               f"{len(raw_fields)}/{len(schema.fields)} fields.", started)
    elif settings.allow_demo_mode:
        mode = "demo"
        model = None
        if not document_text:
            raise EngineNotConfigured(
                "Demo mode (ALLOW_DEMO_MODE) supports text documents only; "
                "configure Gemini credentials for PDF/image extraction."
            )
        warnings.append(
            "ALLOW_DEMO_MODE is on: deterministic local extractor, not the "
            "Gemini engine. Never enable this in production."
        )
        raw_fields = demo_extract(schema, document_text)
        _trace(trace, "extract",
               f"Demo extractor matched {len(raw_fields)}/"
               f"{len(schema.fields)} fields.", started)
    else:
        raise EngineNotConfigured(
            "Extraction engine not configured: set GEMINI_API_KEY or "
            "GOOGLE_SERVICE_ACCOUNT_JSON on the backend."
        )

    fields: list[ExtractedField] = []
    values: dict[str, Any] = {}
    for field in schema.fields:
        raw, confidence, snippet = raw_fields.get(field.name, (None, 0.0, None))
        value = normalize_value(field, raw)
        values[field.name] = value
        fields.append(ExtractedField(
            name=field.name, label=field.label, value=value, raw_value=raw,
            confidence=confidence if value is not None else 0.0,
            source_snippet=snippet, unit=field.unit,
        ))
    _trace(trace, "normalize",
           "Multiplier-aware numeric, date and currency normalization applied.",
           started)

    report = validate(schema, values)
    _trace(trace, "validate",
           f"{report.checks_run} checks, {len(report.errors)} errors, "
           f"{len(report.warnings)} warnings, score {report.score}.", started)
    _trace(trace, "output", "Structured data ready for downstream use.", started)

    return ExtractionResult(
        schema_id=schema.id, mode=mode, fields=fields,
        validation=report.to_dict(), model=model, document=document,
        trace=trace, warnings=warnings,
        processing_ms=round((time.monotonic() - started) * 1000, 1),
    )
