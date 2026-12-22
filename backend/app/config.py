"""Runtime configuration, read from environment variables only.

Credentials are injected by the deployment platform (Render) as
environment variables / secrets. They are never read from files in this
repository and never sent to the frontend. Two credential routes are
supported and auto-detected:

- ``GEMINI_API_KEY`` — Google AI Studio API key (REST, ``x-goog-api-key``).
- ``GOOGLE_SERVICE_ACCOUNT_JSON`` — full service-account JSON string;
  exchanged for an OAuth2 access token and used against Vertex AI.
- ``GOOGLE_SERVICE_ACCOUNT_FILE`` — path to a mounted secret file with
  the service-account JSON (Render Secret Files mount at
  ``/etc/secrets/<filename>``); used when the env string is unset.

If neither is configured the extraction endpoints return HTTP 503
("Extraction engine not configured") instead of faking results. A
deterministic extractor exists only for local development and tests,
behind the explicit ``ALLOW_DEMO_MODE=true`` opt-in.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def _service_account_json() -> str:
    """SA JSON from env string, else from a mounted secret file."""
    raw = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if raw:
        return raw
    path = os.getenv(
        "GOOGLE_SERVICE_ACCOUNT_FILE", "/etc/secrets/gemini-key.json"
    ).strip()
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    # --- Gemini credentials (exactly one route is needed) -----------------
    gemini_api_key: str = field(
        default_factory=lambda: os.getenv("GEMINI_API_KEY", "").strip()
    )
    google_service_account_json: str = field(default_factory=_service_account_json)
    google_cloud_project: str = field(
        default_factory=lambda: os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
    )
    google_cloud_location: str = field(
        default_factory=lambda: os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1").strip()
        or "us-central1"
    )
    gemini_model: str = field(
        default_factory=lambda: os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
        or "gemini-2.5-flash"
    )

    # Local-dev/tests only: deterministic extractor, never in production.
    allow_demo_mode: bool = field(default_factory=lambda: _bool("ALLOW_DEMO_MODE"))

    # --- Pipeline guardrails, mirroring production LLM hardening ----------
    max_document_chars: int = field(
        default_factory=lambda: _int("MAX_DOCUMENT_CHARS", 100_000)
    )
    max_file_bytes: int = field(
        default_factory=lambda: _int("MAX_FILE_BYTES", 10 * 1024 * 1024)  # 10 MB
    )
    request_timeout_seconds: float = field(
        default_factory=lambda: _float("REQUEST_TIMEOUT_SECONDS", 60.0)
    )
    max_output_tokens: int = field(
        default_factory=lambda: _int("MAX_OUTPUT_TOKENS", 4096)
    )

    # --- Response cache ----------------------------------------------------
    cache_max_entries: int = field(default_factory=lambda: _int("CACHE_MAX_ENTRIES", 256))
    cache_ttl_seconds: float = field(
        default_factory=lambda: _float("CACHE_TTL_SECONDS", 3600.0)
    )

    # --- Rate limiting (per client IP, sliding window) ---------------------
    rate_limit_requests: int = field(default_factory=lambda: _int("RATE_LIMIT_REQUESTS", 30))
    file_rate_limit_requests: int = field(
        default_factory=lambda: _int("FILE_RATE_LIMIT_REQUESTS", 10)
    )
    rate_limit_window_seconds: float = field(
        default_factory=lambda: _float("RATE_LIMIT_WINDOW_SECONDS", 60.0)
    )

    # --- CORS: GitHub Pages frontend origin, plus local dev ----------------
    cors_origins: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            o.strip()
            for o in os.getenv(
                "CORS_ORIGINS",
                "https://umangpurwar03.github.io,"
                "http://localhost:8000,http://127.0.0.1:8000,"
                "http://localhost:5500,http://127.0.0.1:5500",
            ).split(",")
            if o.strip()
        )
    )

    @property
    def credential_route(self) -> str | None:
        """Which Gemini credential route is configured, if any."""
        if self.google_service_account_json:
            return "vertex_service_account"
        if self.gemini_api_key:
            return "ai_studio_api_key"
        return None

    @property
    def engine_configured(self) -> bool:
        return self.credential_route is not None

    # Backwards-compatible alias used by older code/tests.
    @property
    def gemini_enabled(self) -> bool:
        return self.engine_configured

    @property
    def resolved_project(self) -> str:
        """Vertex project: explicit env var, else the SA JSON's project_id."""
        if self.google_cloud_project:
            return self.google_cloud_project
        if self.google_service_account_json:
            try:
                info = json.loads(self.google_service_account_json)
            except (json.JSONDecodeError, TypeError):
                return ""
            return str(info.get("project_id") or "")
        return ""


settings = Settings()
