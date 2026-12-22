"""Document to Data Platform API.

Endpoints:
  GET  /health        status, engine_configured, model, cache stats
  GET  /schemas       available extraction schemas
  POST /extract       {document_text, schema_id, custom_fields?}
  POST /extract/file  multipart: file + schema_id + custom_fields? (JSON)

Extraction runs on Google Gemini (AI Studio key or Vertex AI service
account, auto-detected from env). Without credentials the extraction
endpoints return 503 — results are never faked.

Run locally:  uvicorn app.main:app --reload --port 8000   (from backend/)
Interactive docs: http://localhost:8000/docs
"""
from __future__ import annotations

import json
import threading
import time
from collections import defaultdict, deque

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .cache import TTLCache, cache_key
from .config import settings
from .documents import DocumentError, parse_upload
from .extractor import EngineNotConfigured, GeminiError, extract
from .schemas import SCHEMAS, SchemaError, resolve_schema

app = FastAPI(
    title="Document to Data Platform",
    description=(
        "Upload a document (PDF, DOCX, TXT, CSV, image) and extract "
        "structured, validated data with Gemini + agentic validation. "
        "Built by Umang Purwar."
    ),
    version="2.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.cors_origins),
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

_cache = TTLCache(
    max_entries=settings.cache_max_entries,
    ttl_seconds=settings.cache_ttl_seconds,
)

# Per-IP sliding-window rate limiting; file uploads are stricter because
# each one costs a multimodal model call.
_rate_lock = threading.Lock()
_rate_hits: dict[str, deque[float]] = defaultdict(deque)


def _check_rate_limit(bucket: str, client_ip: str, limit: int) -> None:
    now = time.monotonic()
    window_start = now - settings.rate_limit_window_seconds
    with _rate_lock:
        hits = _rate_hits[f"{bucket}:{client_ip}"]
        while hits and hits[0] < window_start:
            hits.popleft()
        if len(hits) >= limit:
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded. Please retry shortly.",
            )
        hits.append(now)


def _client_ip(request: Request) -> str:
    # Behind Render's proxy the real client is first in X-Forwarded-For.
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _resolve(schema_id: str | None, custom_fields: list[dict] | None):
    try:
        return resolve_schema(schema_id, custom_fields)
    except SchemaError as exc:
        status = 404 if str(exc).startswith("Unknown schema_id") else 422
        raise HTTPException(status_code=status, detail=str(exc)) from exc


def _run_extraction(schema, payload: bytes, **kwargs) -> dict:
    mode = "gemini" if settings.engine_configured else "demo"
    key = cache_key(schema.signature, payload, mode)
    cached = _cache.get(key)
    if cached is not None:
        return {**cached, "cached": True}
    try:
        result = extract(schema, settings=settings, **kwargs).to_dict()
    except EngineNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except GeminiError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    _cache.set(key, result)
    return result


class ExtractRequest(BaseModel):
    document_text: str = Field(..., min_length=1, description="Raw document text.")
    schema_id: str | None = Field(
        None, description="One of GET /schemas ids, or 'custom'."
    )
    custom_fields: list[dict] | None = Field(
        None,
        description="[{name, label?, type?, required?, description?}] — "
        "extends the chosen schema, or defines it when schema_id is "
        "'custom'/omitted.",
    )


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "service": "document-to-data-platform",
        "engine_configured": settings.engine_configured,
        "credential_route": settings.credential_route,
        "model": settings.gemini_model if settings.engine_configured else None,
        "demo_mode": settings.allow_demo_mode and not settings.engine_configured,
        "cache": _cache.stats(),
    }


@app.get("/schemas")
def list_schemas() -> dict:
    return {"schemas": [s.to_public_dict() for s in SCHEMAS.values()]}


@app.post("/extract")
def extract_document(payload: ExtractRequest, request: Request) -> dict:
    _check_rate_limit("text", _client_ip(request), settings.rate_limit_requests)
    schema = _resolve(payload.schema_id, payload.custom_fields)
    if len(payload.document_text) > settings.max_document_chars:
        raise HTTPException(
            status_code=413,
            detail=f"document_text exceeds {settings.max_document_chars} characters.",
        )
    return _run_extraction(
        schema,
        payload.document_text.encode("utf-8"),
        document_text=payload.document_text,
    )


@app.post("/extract/file")
async def extract_file(
    request: Request,
    file: UploadFile = File(...),
    schema_id: str | None = Form(None),
    custom_fields: str | None = Form(
        None, description="JSON array of custom field definitions."
    ),
) -> dict:
    _check_rate_limit("file", _client_ip(request), settings.file_rate_limit_requests)
    parsed_custom: list[dict] | None = None
    if custom_fields:
        try:
            parsed_custom = json.loads(custom_fields)
            if not isinstance(parsed_custom, list):
                raise ValueError("custom_fields must be a JSON array.")
        except (json.JSONDecodeError, ValueError) as exc:
            raise HTTPException(
                status_code=422, detail=f"Invalid custom_fields: {exc}"
            ) from exc
    schema = _resolve(schema_id, parsed_custom)

    data = await file.read(settings.max_file_bytes + 1)
    if len(data) > settings.max_file_bytes:
        raise HTTPException(
            status_code=413,
            detail=(
                f"File exceeds the {settings.max_file_bytes // (1024 * 1024)} MB "
                "upload limit."
            ),
        )
    try:
        document = parse_upload(file.filename or "document", data)
    except DocumentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    text = document.text
    if text and len(text) > settings.max_document_chars:
        # Long documents: the model still sees the inline file (PDF/image);
        # cap the text copy to bound prompt size and cost.
        text = text[: settings.max_document_chars]

    return await run_in_threadpool(
        _run_extraction,
        schema,
        data,
        document_text=text,
        inline_mime=document.inline_mime,
        inline_data=document.inline_data,
        document=document.metadata(),
    )
