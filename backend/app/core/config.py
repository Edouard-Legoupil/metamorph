"""Application settings, with production-safety guards.

Design notes
------------
* **One source of truth.** Every knob is a field on :class:`Settings`, which
  Pydantic Settings populates from the environment (case-insensitive) and from
  ``.env``. Code reads ``settings.<field>``; it does not call ``os.getenv`` at
  module scope, because a value read at import cannot be changed by a test or a
  reload and its failure mode is an unexplained default.
* **Refuse unsafe defaults in production.** ``SECRET_KEY``, ``MCP_API_KEY`` and
  the session signing key ship with development placeholders so a local run
  works with no setup. In ``production`` those placeholders are a boot failure,
  not a warning: a deployment that accepts the sample key accepts anyone.
* **Parsing that cannot crash the app.** Comma-separated lists accept the shape
  operators actually write (``a, b`` / ``a b`` / JSON) and never raise at import.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Values that must never reach production.
_INSECURE_SECRETS = {
    "devsecret",
    "change-me",
    "changeme",
    "secret",
    "password",
    "test",
    "",
}

ENVIRONMENTS = ("development", "staging", "production")


def _split_list(value: Any) -> List[str]:
    """Accept a JSON array, a comma list, or whitespace-separated text."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        except json.JSONDecodeError:
            pass
    return [part.strip() for part in text.replace("\n", ",").split(",") if part.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        # Do not JSON-decode complex fields from the environment: the documented
        # shape is a comma list ("a,b"), and decoding runs before any validator,
        # so it would reject that shape outright. The list validators below
        # accept comma lists, JSON arrays, and whitespace-separated text.
        enable_decoding=False,
    )

    # -- identity of the deployment ---------------------------------------
    project_name: str = "Metamorph"
    environment: str = Field(default_factory=lambda: os.getenv("ENVIRONMENT", "development"))
    api_v1_str: str = "/api/v1"

    # -- security ----------------------------------------------------------
    secret_key: str = Field(default_factory=lambda: os.getenv("SECRET_KEY", "devsecret"))
    mcp_api_keys: List[str] = Field(
        default_factory=lambda: _split_list(os.getenv("MCP_API_KEY", "changeme"))
    )
    session_ttl_hours: int = Field(default_factory=lambda: int(os.getenv("SESSION_TTL_HOURS", "72")))
    session_cookie_name: str = "metamorph_session"

    # -- network policy ----------------------------------------------------
    allowed_hosts: List[str] = Field(default_factory=lambda: _split_list(os.getenv("ALLOWED_HOSTS", "*")))
    cors_origins: List[str] = Field(default_factory=lambda: _split_list(os.getenv("CORS_ORIGINS", "")))
    trusted_proxies: List[str] = Field(
        default_factory=lambda: _split_list(os.getenv("TRUSTED_PROXIES", ""))
    )
    # Private/loopback destinations the crawler may reach (see net_guard).
    outbound_allowed_cidrs: List[str] = Field(
        default_factory=lambda: _split_list(os.getenv("OUTBOUND_ALLOWED_CIDRS", ""))
    )

    # -- rate limiting -----------------------------------------------------
    rate_limit_enabled: bool = Field(
        default_factory=lambda: os.getenv("RATE_LIMIT_ENABLED", "true").lower()
        in {"1", "true", "yes", "on"}
    )
    rate_limit_per_minute: int = Field(
        default_factory=lambda: int(
            os.getenv("RATE_LIMIT_REQUESTS_PER_MINUTE")
            or os.getenv("RATE_LIMIT_PER_MINUTE")
            or "600"
        )
    )
    rate_limit_auth_per_minute: int = Field(
        default_factory=lambda: int(os.getenv("RATE_LIMIT_AUTH_PER_MINUTE", "60"))
    )

    @property
    def rate_limit_requests_per_minute(self) -> int:
        """Backwards-compatible alias used by the crawler settings screen."""
        return self.rate_limit_per_minute

    # -- storage -----------------------------------------------------------
    minio_access_key: str = Field(default_factory=lambda: os.getenv("MINIO_ACCESS_KEY", ""))
    minio_secret_key: str = Field(default_factory=lambda: os.getenv("MINIO_SECRET_KEY", ""))
    minio_endpoint: str = Field(default_factory=lambda: os.getenv("MINIO_ENDPOINT", ""))
    minio_bucket: str = Field(default_factory=lambda: os.getenv("MINIO_BUCKET", "metamorph"))

    # -- source discovery --------------------------------------------------
    cf_access_client_id: str = Field(default_factory=lambda: os.getenv("cfAccessClientId", ""))
    cf_access_client_secret: str = Field(
        default_factory=lambda: os.getenv("cfAccessClientSecret", "")
    )
    # Empty by default: a Cloudflare Access token endpoint belongs to the
    # deployment's own Access domain, so a global default cannot be correct.
    # A hardcoded one used to make a working service token look broken.
    cf_token_url: str = Field(default_factory=lambda: os.getenv("CF_TOKEN_URL", ""))

    # -- frontend ----------------------------------------------------------
    frontend_build_dir: str = Field(
        default_factory=lambda: os.getenv(
            "FRONTEND_BUILD_DIR",
            os.path.join(os.path.dirname(__file__), "../../../frontend/dist"),
        )
    )

    # Origin the SPA should call for the API, when it is not the same origin
    # that served the bundle. Empty means same origin (the normal deployment).
    # Do NOT include /api/v1: paths already carry their version prefix.
    api_public_base_url: str = Field(
        default_factory=lambda: os.getenv("API_PUBLIC_BASE_URL", "")
    )

    # -- database ----------------------------------------------------------
    sqlalchemy_database_url: str = Field(
        default_factory=lambda: os.getenv(
            "DATABASE_URL", "postgresql+psycopg2://postgres:postgres@localhost:5432/metamorph"
        )
    )

    # -- logging -----------------------------------------------------------
    log_level: str = Field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))
    log_format: str = Field(default_factory=lambda: os.getenv("LOG_FORMAT", "json"))

    # -- preview service ---------------------------------------------------
    preview_cache_dir: str = Field(default_factory=lambda: os.getenv("PREVIEW_CACHE_DIR", "/tmp/preview_cache"))
    max_preview_length: int = Field(default_factory=lambda: int(os.getenv("MAX_PREVIEW_LENGTH", "1000")))
    max_preview_file_size: int = Field(
        default_factory=lambda: int(os.getenv("MAX_PREVIEW_FILE_SIZE", "10485760"))
    )

    # -- crawler defaults (used by the legacy crawler settings screen) -----
    custom_user_agent: str = Field(
        default_factory=lambda: os.getenv("CRAWLER_USER_AGENT", "MetamorphBot/1.0 (+knowledge base)")
    )
    default_crawl_delay: float = Field(default_factory=lambda: float(os.getenv("CRAWL_DELAY", "1.0")))
    default_max_depth: int = Field(default_factory=lambda: int(os.getenv("CRAWL_MAX_DEPTH", "3")))
    default_max_pages: int = Field(default_factory=lambda: int(os.getenv("CRAWL_MAX_PAGES", "50")))
    default_respect_robots: bool = Field(default=True)
    default_same_domain_only: bool = Field(default=True)
    default_discover_files: bool = Field(default=True)
    default_file_types: List[str] = Field(
        default_factory=lambda: ["pdf", "docx", "xlsx", "pptx", "html"]
    )

    # -- knowledge base ----------------------------------------------------
    kb_extraction_mode: str = Field(default_factory=lambda: os.getenv("KB_EXTRACTION_MODE", "rules"))
    kb_extraction_on_ingest: bool = Field(
        default_factory=lambda: os.getenv("KB_EXTRACTION_ON_INGEST", "on").lower()
        not in {"off", "0", "false", "no"}
    )
    kb_docs_dir: Optional[str] = Field(default_factory=lambda: os.getenv("KB_DOCS_DIR") or None)

    # ------------------------------------------------------------------
    @field_validator("environment", mode="before")
    @classmethod
    def _normalise_environment(cls, value: Any) -> str:
        text = str(value or "development").strip().lower()
        return text if text in ENVIRONMENTS else "development"

    @field_validator(
        "allowed_hosts",
        "cors_origins",
        "trusted_proxies",
        "outbound_allowed_cidrs",
        "default_file_types",
        mode="before",
    )
    @classmethod
    def _lists(cls, value: Any) -> List[str]:
        # Pydantic Settings tries to JSON-decode a complex type before a
        # validator sees it, so a comma list in the environment ("a,b") would
        # fail to parse. Normalising here makes the documented shape -- a comma
        # list -- work, which is what operators write.
        return _split_list(value)

    @field_validator("mcp_api_keys", mode="before")
    @classmethod
    def _keys(cls, value: Any) -> List[str]:
        keys = _split_list(value)
        return keys or ["changeme"]

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    def insecure_secrets(self) -> List[str]:
        """Names of secrets still holding a development placeholder."""
        found = []
        if self.secret_key.strip().lower() in _INSECURE_SECRETS:
            found.append("SECRET_KEY")
        if all(key.strip().lower() in _INSECURE_SECRETS for key in self.mcp_api_keys):
            found.append("MCP_API_KEY")
        return found

    @model_validator(mode="after")
    def _guard_production(self) -> "Settings":
        if self.environment != "production":
            return self
        problems = self.insecure_secrets()
        if problems:
            raise ValueError(
                "refusing to start in production with development defaults for: "
                + ", ".join(problems)
                + ". Generate values (openssl rand -hex 32) before deploying."
            )
        if not self.cors_origins:
            raise ValueError(
                "CORS_ORIGINS must name explicit origins in production "
                "(wildcard origins cannot be combined with credentialed requests)."
            )
        return self

    def public_config(self) -> Dict[str, Any]:
        """Non-secret values the frontend may receive via /config.js.

        ``apiBaseUrl`` is an **origin**, not a path prefix. Every caller already
        builds ``/api/v1/...`` (``KB_BASE``, ``/api/v1/system/info``), so
        publishing ``/api/v1`` here produced ``/api/v1/api/v1/kb/instances`` —
        which the SPA mount answered with 404 (GET) and 405 (POST), because a
        static-files mount allows only GET and HEAD. Empty means same origin,
        which is the normal case: the backend serves the SPA.
        """
        return {
            "environment": self.environment,
            "apiBaseUrl": (self.api_public_base_url or "").rstrip("/"),
            "projectName": self.project_name,
        }


settings = Settings()
