"""The catalogue of every setting, and how it is documented in the database.

Settings in Metamorph come from two places:

* **Deployment settings** — environment variables read by the backend at startup
  (``KB_*`` extraction, discovery, uploads, models, security…). They are
  documented here and seeded into the control database's ``app_settings`` table
  so an operator can query *what* a knob does, its default, its type and whether
  it is secret without grepping the source.
* **Instance settings** — per-knowledge-base values stored in each instance
  database's ``kb_instance_settings`` row (search and governance) and edited
  through the instance settings API. Their defaults are documented here with
  scope ``instance``.

The catalogue is the one source of truth for documentation. ``seed_app_settings``
upserts every entry into ``app_settings``; the migration runner calls it once
(``0025_settings_catalog``, control scope), and the unit test
``test_settings_catalog`` asserts that every environment variable the backend
reads has an entry, so a new setting cannot ship undocumented.

Every setting is editable from the administration screen: the UI writes an
override into ``app_settings.override_value`` (never into ``value``, which stays
the documented default). Effective precedence is:

    admin override  >  environment  >  catalog default

A setting marked ``restart_required`` is applied to the process environment at
the next start; the rest are applied live ("hot") to the running workers.

Secrets are documented but never returned: ``value`` is NULL, the metadata marks
``secret: true`` and the default is omitted. An override for a secret is stored
write-only and reported only as ``has_override`` / ``configured``.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine


@dataclass(frozen=True)
class SettingSpec:
    """One documented setting."""

    key: str
    default: Optional[str]
    description: str
    category: str
    type: str = "string"
    secret: bool = False
    # "deployment" = environment variable read at boot; "instance" = stored per
    # knowledge base in kb_instance_settings and editable through the API.
    scope: str = "deployment"
    editable: bool = True

    def metadata(self) -> Dict[str, Any]:
        low, high = NUMBER_RANGES.get(self.key, (None, None))
        choices = ENUM_CHOICES.get(self.key)
        return {
            "type": self.type,
            "default": None if self.secret else self.default,
            "secret": self.secret,
            "scope": self.scope,
            "source": "environment" if self.scope == "deployment" else "kb_instance_settings",
            "editable": self.editable,
            "restart_required": self.key in RESTART_REQUIRED,
            "choices": list(choices) if choices else None,
            "min": low,
            "max": high,
        }


def _s(
    key: str,
    default: Optional[str],
    category: str,
    type_: str,
    description: str,
    *,
    secret: bool = False,
    scope: str = "deployment",
    editable: bool = True,
) -> SettingSpec:
    return SettingSpec(
        key=key,
        default=default,
        description=description,
        category=category,
        type=type_,
        secret=secret,
        scope=scope,
        editable=editable,
    )


# ----------------------------------------------------------------------
# Constraints and applicability
# ----------------------------------------------------------------------
# Settings whose value is read when the process starts (middleware chains, the
# engine, logging, thread pools, pgvector columns). An override for one of these
# is persisted and reported, and is applied to the environment on the next start;
# it is not hot-applied to a running worker.
RESTART_REQUIRED: FrozenSet[str] = frozenset({
    "ENVIRONMENT",
    "DATABASE_URL",
    "POSTGRES_DB",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "ALLOWED_HOSTS",
    "CORS_ORIGINS",
    "TRUSTED_PROXIES",
    "RATE_LIMIT_ENABLED",
    "RATE_LIMIT_REQUESTS_PER_MINUTE",
    "RATE_LIMIT_AUTH_PER_MINUTE",
    "LOG_LEVEL",
    "LOG_FORMAT",
    "FRONTEND_BUILD_DIR",
    "KB_DISCOVERY_SCHEDULER",
    "KB_DISCOVERY_TICK_SECONDS",
    "KB_JOB_WORKERS",
    "KB_DISCOVERY_JOB_WORKERS",
    "VECTOR_DIMENSIONS",
    "KB_TEST_DATABASE_URL",
    "REDIS_URL",
})

# Enumerated values: validated on save and rendered as a select in the UI.
ENUM_CHOICES: Dict[str, Tuple[str, ...]] = {
    "ENVIRONMENT": ("development", "staging", "production"),
    "KB_EXTRACTION_MODE": ("auto", "rules", "llm"),
    "KB_EXTRACTION_EVIDENCE_POLICY": ("off", "verify", "require"),
    "KB_JOB_BACKEND": ("thread", "celery"),
    "KB_LLM_CACHE_DIALECT": ("openai", "anthropic", "off"),
    "KB_VECTOR_ITERATIVE_SCAN": ("off", "relaxed_order", "strict_order"),
    "instance.search.mode": ("hybrid", "lexical", "semantic"),
    "instance.search.rerank": ("off", "auto", "local"),
}

# Numeric bounds. Every count/size/timeout must be non-negative; the entries
# below add the tighter bounds that actually matter.
NUMBER_RANGES: Dict[str, Tuple[Optional[float], Optional[float]]] = {
    "SESSION_TTL_HOURS": (1, None),
    "AUTH_MIN_PASSWORD_LENGTH": (1, None),
    "AUTH_PASSWORD_HISTORY": (0, None),
    "AUTH_LOCKOUT_THRESHOLD": (1, None),
    "AUTH_LOCKOUT_MINUTES": (1, None),
    "RATE_LIMIT_REQUESTS_PER_MINUTE": (0, None),
    "RATE_LIMIT_AUTH_PER_MINUTE": (0, None),
    "KB_EXTRACTION_LLM_MAX_CHUNKS": (0, None),
    "KB_EXTRACTION_LLM_CHUNK_TOKENS": (1, None),
    "KB_EXTRACTION_LLM_BUDGET_SECONDS": (0, None),
    "KB_EXTRACTION_LLM_AUTO_BUDGET_CAP_SECONDS": (1, None),
    "KB_EXTRACTION_TIMEOUT": (1, None),
    "KB_EXTRACTION_MAX_CHARS": (1, None),
    "KB_EXTRACTION_MAX_TOKENS": (1, None),
    "KB_CHUNK_MAX_TOKENS": (1, None),
    "RERANK_MAX_CANDIDATES": (1, None),
    "RERANK_TIMEOUT": (1, None),
    "LLM_TIMEOUT": (1, None),
    "KB_NARRATIVE_TIMEOUT": (1, None),
    "KB_NARRATIVE_ATTEMPTS": (1, None),
    "KB_CONTRADICTION_SCAN_CAP": (0, None),
    "VECTOR_DIMENSIONS": (1, None),
    "KB_VECTOR_EF_SEARCH": (1, None),
    "instance.search.lexical_weight": (0, 1),
    "instance.search.semantic_weight": (0, 1),
    "instance.search.recency_weight": (0, 1),
    "instance.search.field_boost": (0, 1),
    "instance.search.min_score_percentile": (0, 0.9),
    "instance.search.rrf_k": (1, None),
}


class SettingValueError(ValueError):
    """A value that cannot be stored for a setting, with the reason why."""


_BYTES_UNITS = {
    "": 1, "B": 1,
    "K": 1024, "KB": 1024, "KIB": 1024,
    "M": 1024 ** 2, "MB": 1024 ** 2, "MIB": 1024 ** 2,
    "G": 1024 ** 3, "GB": 1024 ** 3, "GIB": 1024 ** 3,
    "T": 1024 ** 4, "TB": 1024 ** 4, "TIB": 1024 ** 4,
}


def _clean_text(key: str, raw: Any) -> str:
    text_value = "" if raw is None else str(raw)
    if any(ch in text_value for ch in ("\x00", "\n", "\r")):
        raise SettingValueError(f"{key}: a single-line value is required")
    return text_value.strip()


def normalise_value(key: str, raw: Any) -> Optional[str]:
    """Validate and normalise a UI value for ``key``.

    Returns the value to store as the override, or ``None`` to clear one.
    Raises :class:`SettingValueError` with an operator-readable reason.
    """
    spec = BY_KEY.get(key)
    if spec is None:
        raise SettingValueError(f"unknown setting: {key}")
    if raw is None:
        return None

    kind = spec.type
    if kind == "secret" or spec.secret:
        text_value = _clean_text(key, raw)
        if not text_value:
            raise SettingValueError(
                f"{key}: a secret cannot be set to an empty string; clear the override instead"
            )
        return text_value

    if kind == "bool":
        if isinstance(raw, bool):
            return "true" if raw else "false"
        text_value = _clean_text(key, raw).lower()
        if text_value in {"1", "true", "yes", "on"}:
            return "true"
        if text_value in {"0", "false", "no", "off"}:
            return "false"
        raise SettingValueError(f"{key}: must be true or false")

    if kind == "int":
        if isinstance(raw, bool):
            raise SettingValueError(f"{key}: must be an integer")
        if isinstance(raw, int):
            value: int = raw
        else:
            text_value = _clean_text(key, raw)
            if not re.fullmatch(r"[+-]?\d+", text_value):
                raise SettingValueError(f"{key}: must be an integer")
            value = int(text_value)
        low, high = NUMBER_RANGES.get(key, (0, None))
        if low is not None and value < low:
            raise SettingValueError(f"{key}: must be at least {int(low)}")
        if high is not None and value > high:
            raise SettingValueError(f"{key}: must be at most {int(high)}")
        return str(value)

    if kind == "float":
        if isinstance(raw, bool):
            raise SettingValueError(f"{key}: must be a number")
        try:
            number = float(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise SettingValueError(f"{key}: must be a number") from exc
        if not math.isfinite(number):
            raise SettingValueError(f"{key}: must be a finite number")
        low, high = NUMBER_RANGES.get(key, (0.0, None))
        if low is not None and number < low:
            raise SettingValueError(f"{key}: must be at least {low:g}")
        if high is not None and number > high:
            raise SettingValueError(f"{key}: must be at most {high:g}")
        return f"{number:g}"

    if kind == "bytes":
        if isinstance(raw, bool):
            raise SettingValueError(f"{key}: must be a byte count")
        text_value = _clean_text(key, raw).upper().replace(" ", "")
        match = re.fullmatch(r"(\d+(?:\.\d+)?)([A-Z]+)?", text_value)
        if not match or match.group(2) not in _BYTES_UNITS:
            raise SettingValueError(
                f"{key}: must be a byte count such as 1048576, 10MB or 2GB"
            )
        amount = int(float(match.group(1)) * _BYTES_UNITS[match.group(2) or ""])
        low, high = NUMBER_RANGES.get(key, (0, None))
        if low is not None and amount < low:
            raise SettingValueError(f"{key}: must be at least {int(low)}")
        if high is not None and amount > high:
            raise SettingValueError(f"{key}: must be at most {int(high)}")
        return str(amount)

    if kind == "list":
        if isinstance(raw, (list, tuple)):
            parts = [str(part).strip() for part in raw if str(part).strip()]
        else:
            text_value = _clean_text(key, raw)
            parts = [part.strip() for part in text_value.split(",") if part.strip()]
        return ",".join(parts)

    if kind == "json":
        text_value = "" if raw is None else str(raw).strip()
        if not text_value:
            return ""
        try:
            parsed = json.loads(text_value)
        except ValueError as exc:
            raise SettingValueError(f"{key}: must be valid JSON") from exc
        return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))

    # string / path
    text_value = _clean_text(key, raw)
    choices = ENUM_CHOICES.get(key)
    if choices:
        for option in choices:
            if text_value == option or text_value.lower() == option.lower():
                return option
        raise SettingValueError(f"{key}: must be one of {', '.join(choices)}")
    return text_value


# ----------------------------------------------------------------------
# The catalogue
# ----------------------------------------------------------------------
CATALOG: Tuple[SettingSpec, ...] = (
    # -- platform ---------------------------------------------------------
    _s("ENVIRONMENT", "development", "platform", "string",
       "Deployment environment: development, staging or production. Production "
       "refuses development placeholder secrets and requires explicit CORS origins."),
    _s("API_PUBLIC_BASE_URL", "", "platform", "string",
       "Public origin of the API, used when building absolute URLs for external "
       "clients. Empty means same origin."),
    _s("LOG_LEVEL", "INFO", "platform", "string",
       "Root logging level (DEBUG, INFO, WARNING, ERROR)."),
    _s("LOG_FORMAT", "json", "platform", "string",
       "Log output format: json for structured logs or text for local reading."),
    _s("FRONTEND_BUILD_DIR", None, "platform", "path",
       "Directory holding the built SPA that the backend serves; defaults to the "
       "frontend build directory shipped with the image."),
    _s("DATABASE_URL", "postgresql+psycopg2://postgres:postgres@localhost:5432/metamorph",
       "database", "string",
       "SQLAlchemy URL of the control database. Each knowledge base gets its own "
       "database derived from this connection.", secret=True),
    _s("POSTGRES_DB", "metamorph", "database", "string",
       "Database name created by the PostgreSQL container; used by the compose "
       "deployment, not read by the application."),
    _s("POSTGRES_USER", "metamorph", "database", "string",
       "Database superuser created by the PostgreSQL container; used by compose."),
    _s("POSTGRES_PASSWORD", None, "database", "secret",
       "Password for the PostgreSQL container user; used by compose.", secret=True),

    # -- knowledge-base files ----------------------------------------------
    _s("KB_INSTANCES_DIR", None, "storage", "path",
       "Directory holding per-instance generated files (MCP configs, uploads). "
       "Defaults to /app/instances when it exists, else the checkout's instances/."),
    _s("KB_ORIGINALS_DIR", "/app/uploads", "storage", "path",
       "Directory holding the original bytes of uploaded documents, one folder "
       "per instance, content-addressed by hash."),
    _s("KB_DOCS_DIR", None, "storage", "path",
       "Directory containing ontology/ and guide/ documents used to build the "
       "ontology presets and card templates."),
    _s("KB_UPLOAD_STAGING_DIR", "/tmp/metamorph-uploads", "storage", "path",
       "Staging directory where uploaded files wait between the request and the "
       "import job. Must be mounted at the same path in API and worker processes."),
    _s("KB_LLM_PRICES", None, "storage", "path",
       "Optional JSON file mapping a model prefix to input_per_1k/output_per_1k "
       "prices. Without it calls are counted as unpriced, never as free."),
    _s("KB_FOOTPRINT_COEFFICIENTS", None, "storage", "path",
       "Optional JSON file of model energy/carbon coefficients used when the "
       "ecologits library is unavailable or does not know the model."),
    _s("KB_ELECTRICITY_MIX_ZONE", "", "storage", "string",
       "Electricity mix zone code passed to EcoLogits (e.g. FR) for footprint "
       "estimates."),

    # -- model endpoints ---------------------------------------------------
    _s("LLM_BASE_URL", None, "models", "string",
       "OpenAI-compatible base URL of the reasoning model (extraction, narrative, "
       "card generation). Preferred over OPENAI_API_BASE."),
    _s("OPENAI_API_BASE", None, "models", "string",
       "Alternative name for LLM_BASE_URL, read when LLM_BASE_URL is unset."),
    _s("LLM_MODEL", None, "models", "string",
       "Model name sent to the reasoning endpoint. Defaults to the provider's "
       "configured model or qwen3-30b."),
    _s("OPENAI_MODEL_NAME", None, "models", "string",
       "Alternative name for LLM_MODEL, read when LLM_MODEL is unset."),
    _s("LLM_API_KEY", "local", "models", "secret",
       "Bearer token for the reasoning endpoint. A local vLLM server accepts any "
       "value.", secret=True),
    _s("OPENAI_API_KEY", None, "models", "secret",
       "Alternative name for LLM_API_KEY, read when LLM_API_KEY is unset.", secret=True),
    _s("LLM_TIMEOUT", "180", "models", "float",
       "Default HTTP timeout in seconds for a reasoning-model call."),
    _s("EMBED_BASE_URL", None, "models", "string",
       "Base URL of the OpenAI-compatible embedding endpoint."),
    _s("EMBEDDING_VLLM_URL", None, "models", "string",
       "Alternative name for EMBED_BASE_URL, read when EMBED_BASE_URL is unset."),
    _s("EMBEDDING_MODEL", "bge-m3", "models", "string",
       "Embedding model name sent to the embedding endpoint."),
    _s("RERANK_BASE_URL", None, "models", "string",
       "Base URL of the local cross-encoder reranker. Search reranking is skipped "
       "when unset (the instance setting rerank defaults to auto)."),
    _s("RERANK_MODEL", "bge-reranker-v2-m3", "models", "string",
       "Model name sent to the reranker endpoint."),
    _s("RERANK_TIMEOUT", "20", "models", "float",
       "HTTP timeout in seconds for one rerank call."),
    _s("RERANK_MAX_CANDIDATES", "30", "models", "int",
       "How many top search hits are sent to the reranker."),
    _s("VECTOR_DIMENSIONS", "1024", "models", "int",
       "Width of each knowledge base's pgvector embedding column. Must match the "
       "embedding model; changing it requires rebuilding the embedding tables."),
    _s("KB_VECTOR_EF_SEARCH", "100", "models", "int",
       "pgvector HNSW dynamic candidate list size (hnsw.ef_search) for semantic "
       "search. Higher improves recall at some speed cost; the pgvector default is 40."),
    _s("KB_VECTOR_ITERATIVE_SCAN", "relaxed_order", "models", "string",
       "pgvector HNSW iterative scan mode (off, relaxed_order, strict_order): when "
       "approximate search would return fewer rows than the limit it continues "
       "scanning instead of silently truncating."),

    # -- extraction --------------------------------------------------------
    _s("KB_EXTRACTION_MODE", "auto", "extraction", "string",
       "Extraction strategy: rules (deterministic only), llm (model only) or auto "
       "(rules first, model when rules found no fact). Default auto: prose "
       "documents need the model to produce triples and properties."),
    _s("KB_LLM_CHUNK_CACHE", "on", "extraction", "bool",
       "Cache each model extraction chunk response by its prompt hash in "
       "kb_llm_cache so a re-extraction after raising the chunk ceiling or time "
       "budget reuses chunks already read."),
    _s("KB_EXTRACTION_EVIDENCE_POLICY", "verify", "extraction", "string",
       "How model-extracted facts' evidence quotes are checked against the chunk: "
       "verify checks supplied quotes and keeps missing ones flagged, require also "
       "holds facts without a quote, off disables the check. A quote not found in "
       "the source text always holds the fact."),
    _s("KB_EXTRACTION_ON_INGEST", "on", "extraction", "bool",
       "Whether documents are extracted into the graph automatically on ingest. "
       "Off leaves them ingested but not in the graph until re-extraction."),
    _s("KB_EXTRACTION_TIMEOUT", "600", "extraction", "float",
       "HTTP timeout in seconds for one extraction model request."),
    _s("KB_EXTRACTION_MAX_CHARS", "400000", "extraction", "int",
       "Maximum characters of a document the extraction pipeline reads."),
    _s("KB_EXTRACTION_PROSE_RELATIONS", "off", "extraction", "bool",
       "Enable regex prose-relation extraction. Off by default: measured on a real "
       "corpus it produced mostly false edges; turn on only for regular prose."),
    _s("KB_EXTRACTION_LLM_CHARS", "8000", "extraction", "int",
       "Bounded excerpt length sent when a document has no chunks (single-chunk "
       "fallback) or is shorter than one chunk."),
    _s("KB_EXTRACTION_MAX_TOKENS", "2400", "extraction", "int",
       "Maximum reply tokens requested from the model for one extraction call."),
    _s("KB_EXTRACTION_LLM_CHUNK_TOKENS", "450", "extraction", "int",
       "Token budget per chunk read by the model pass; chunks come from the same "
       "chunker the embedding index uses."),
    _s("KB_EXTRACTION_LLM_MAX_CHUNKS", "0", "extraction", "int",
       "Maximum chunks the model pass reads per document, prioritised by likely "
       "fact density. 0 = auto: read every chunk the document has, limited only "
       "by the time budget. An explicit positive value is a hard ceiling."),
    _s("KB_EXTRACTION_LLM_BUDGET_SECONDS", "0", "extraction", "float",
       "Wall-clock ceiling in seconds for the model pass over one document. "
       "0 = auto: derived per document from its chunk count and the measured "
       "median latency of recent extraction calls (~45 s per fresh chunk on the "
       "reference deployment), with 25% headroom and capped by "
       "KB_EXTRACTION_LLM_AUTO_BUDGET_CAP_SECONDS. When it expires the pass "
       "stops and records stopped_for_time in coverage."),
    _s("KB_EXTRACTION_LLM_AUTO_BUDGET_CAP_SECONDS", "7200", "extraction", "float",
       "Hard ceiling in seconds on the auto-derived model time budget for one "
       "document, so a pathological document cannot occupy the single-lane "
       "model queue indefinitely. 7,200 s covers a ~120-chunk handbook at the "
       "measured latency with margin."),
    _s("KB_EXTRACTION_CHUNK_ENTITIES", "6", "extraction", "int",
       "Maximum entities requested per chunk from the model."),
    _s("KB_EXTRACTION_CHUNK_TRIPLES", "4", "extraction", "int",
       "Maximum triples/relationships requested per chunk from the model."),
    _s("KB_EXTRACTION_CHUNK_PROPERTIES", "5", "extraction", "int",
       "Maximum property facts requested per chunk from the model."),
    _s("KB_EXTRACTION_ENTITY_BUDGET", "20", "extraction", "int",
       "Whole-document entity budget used when the document is read as a single "
       "excerpt rather than chunk by chunk."),
    _s("KB_EXTRACTION_TRIPLE_BUDGET", "12", "extraction", "int",
       "Whole-document triple budget used for a single-chunk/excerpt call."),
    _s("KB_EXTRACTION_PROPERTY_BUDGET", "8", "extraction", "int",
       "Whole-document property budget used for a single-chunk/excerpt call."),
    _s("KB_EXTRACTION_RULES_MIN_TRIPLES", "5", "extraction", "int",
       "In auto mode, how many triples the rules pass must find before the model "
       "pass is skipped. Names alone do not count."),
    _s("KB_EXTRACTION_LANGUAGES", "en,fr,es", "extraction", "list",
       "Comma-separated languages the pipeline expects. Documents outside the set "
       "are flagged in extraction metadata rather than silently yielding nothing."),
    _s("KB_GAZETTEER_DISCOVERY", "on", "extraction", "bool",
       "Discover known names (countries, agencies, donors) in unstructured text "
       "as 'mentioned' entities. Searchable, not card-eligible until promoted."),

    # -- chunking and section typing --------------------------------------
    _s("KB_CHUNK_MAX_TOKENS", "450", "chunking", "int",
       "Token budget per embedding chunk produced by the chunker."),
    _s("KB_SECTION_TYPING", "on", "chunking", "bool",
       "Label chunks by document section (findings, methodology, …) using heading "
       "rules during ingest."),
    _s("KB_SECTION_TYPING_LLM", "off", "chunking", "bool",
       "Allow the model to label headings the rules miss. Costs one call per "
       "ambiguous heading; off keeps ingest deterministic."),

    # -- contradictions and cards -----------------------------------------
    _s("KB_CONTRADICTION_SCAN_CAP", "50", "contradictions", "int",
       "Maximum contradiction suggestions one scan may queue. Suppressed counts "
       "are recorded so 'capped' is distinguishable from 'nothing to review'."),
    _s("KB_MERGE_REVIEW", "true", "contradictions", "bool",
       "Require a second model turn to confirm a similarity-based merge candidate "
       "before it enters the queue (merge / distinct / uncertain). A candidate "
       "the model does not confirm is withheld and audited as "
       "merge_proposal_withheld; off reverts to similarity-only proposals."),
    _s("KB_NARRATIVE_TIMEOUT", "120", "cards", "float",
       "HTTP timeout in seconds for one narrative (card section prose) call."),
    _s("KB_NARRATIVE_MIN_WORDS", "30", "cards", "int",
       "Minimum grounded words a model-written section must retain; below it the "
       "deterministic evidence rendering is used instead."),
    _s("KB_NARRATIVE_ATTEMPTS", "2", "cards", "int",
       "How many times a card-section narrative call is attempted before falling "
       "back to evidence rendering."),

    # -- discovery ---------------------------------------------------------
    _s("KB_DISCOVERY_PAGE_TIMEOUT", "8", "discovery", "float",
       "Per-request timeout in seconds for discovery fetches."),
    _s("KB_DISCOVERY_MAX_LINKS", "400", "discovery", "int",
       "Maximum links extracted from one page."),
    _s("KB_DISCOVERY_MAX_FETCHES", "150", "discovery", "int",
       "Maximum documents/pages fetched per discovery chunk."),
    _s("KB_DISCOVERY_WORKERS", "4", "discovery", "int",
       "Concurrent fetch workers within a discovery run."),
    _s("KB_DISCOVERY_MIN_INTERVAL", "0.15", "discovery", "float",
       "Minimum seconds between request starts before any robots.txt Crawl-delay."),
    _s("KB_DISCOVERY_RATE_LIMIT_RETRIES", "1", "discovery", "int",
       "How many times a rate-limited (429) request is retried."),
    _s("KB_DISCOVERY_MAX_RETRY_WAIT", "20", "discovery", "float",
       "Maximum seconds to wait before retrying a rate-limited request."),
    _s("KB_DISCOVERY_MAX_INTERVAL", "1.5", "discovery", "float",
       "Ceiling in seconds for the adaptive request interval after rate limiting."),
    _s("KB_DISCOVERY_TIME_BUDGET", "120", "discovery", "float",
       "Wall-clock budget in seconds for one synchronous discovery run chunk."),
    _s("KB_DISCOVERY_MAX_DEPTH", "2", "discovery", "int",
       "Link-following depth: 0 = seed page only, 1 = its links, 2 = links of links."),
    _s("KB_DISCOVERY_MAX_SITEMAPS", "5", "discovery", "int",
       "Maximum sitemaps consulted per site."),
    _s("KB_DISCOVERY_MAX_SITEMAP_URLS", "200", "discovery", "int",
       "Maximum URLs taken from sitemaps per run."),
    _s("KB_DISCOVERY_RESPECT_ROBOTS", "true", "discovery", "bool",
       "Honour robots.txt. Setting false is a legal and ethical decision, not a "
       "performance toggle."),
    _s("KB_DISCOVERY_MAX_TEXT_CHARS", "200000", "discovery", "int",
       "Maximum characters of prose kept from one fetched page or document."),
    _s("KB_DISCOVERY_MAX_STRUCTURED_CHARS", "12000000", "discovery", "int",
       "Maximum characters kept from structured records (XML/IATI), which carry "
       "many distinct facts per file."),
    _s("KB_DISCOVERY_CHUNK_SECONDS", "45", "discovery", "float",
       "Time budget in seconds for one chunk of an asynchronous discovery job; "
       "the crawl frontier is carried to the next chunk."),
    _s("KB_DISCOVERY_MAX_CHUNKS", "40", "discovery", "int",
       "Maximum chunks one asynchronous discovery job may run before the curator "
       "must start another."),
    _s("KB_DISCOVERY_JOB_WORKERS", "2", "discovery", "int",
       "Concurrent sites crawled by the asynchronous discovery job executor."),
    _s("KB_DISCOVERY_SCHEDULER", "on", "discovery", "bool",
       "Run the in-process recurring-discovery scheduler; a per-site advisory "
       "lock prevents duplicate crawls across workers."),
    _s("KB_DISCOVERY_TICK_SECONDS", "60", "discovery", "int",
       "How often the discovery scheduler wakes to look for due sites."),
    _s("KB_OCR_MAX_PAGES", "15", "discovery", "int",
       "Maximum pages OCR'd for a scanned PDF with no text layer."),
    _s("KB_OCR_DPI", "200", "discovery", "int",
       "Rasterization DPI used when OCR'ing a scanned PDF."),
    _s("KB_AGGRESSIVE_TIMEOUT", "20", "discovery", "float",
       "Floor in seconds for request timeout under the aggressive fetch profile."),
    _s("KB_AGGRESSIVE_WORKERS", "6", "discovery", "int",
       "Floor worker count under the aggressive fetch profile."),

    # -- uploads -----------------------------------------------------------
    _s("KB_UPLOAD_MAX_MEMBERS", "5000", "uploads", "int",
       "Maximum members expanded from one uploaded zip archive."),
    _s("KB_UPLOAD_MAX_TOTAL_BYTES", "8589934592", "uploads", "bytes",
       "Maximum combined bytes accepted by one upload request (8 GiB)."),
    _s("KB_UPLOAD_MAX_FILE_BYTES", "8589934592", "uploads", "bytes",
       "Maximum size of one uploaded file as the browser sends it, zip included "
       "(8 GiB)."),
    _s("KB_UPLOAD_MAX_MEMBER_BYTES", "2147483648", "uploads", "bytes",
       "Maximum size of one document extracted from an uploaded archive (2 GiB)."),

    # -- jobs --------------------------------------------------------------
    _s("KB_JOB_BACKEND", "thread", "jobs", "string",
       "Background job backend: thread (in-process executor) or celery (Redis "
       "broker and worker containers). The job row is the progress record either way."),
    _s("KB_JOB_WORKERS", "2", "jobs", "int",
       "Concurrent pipeline/upload jobs in the thread backend."),
    _s("REDIS_URL", None, "jobs", "string",
       "Redis URL used as the Celery broker when KB_JOB_BACKEND=celery."),

    # -- MCP ---------------------------------------------------------------
    _s("KB_MCP_REQUIRE_TOKEN", "off", "mcp", "bool",
       "Require a per-instance bearer token on each knowledge-base MCP server "
       "beyond loopback. The token is an HMAC of the instance slug under SECRET_KEY."),
    _s("MCP_API_KEY", "changeme", "mcp", "secret",
       "API key required by the platform API (X-API-Key header) and the instance "
       "gateway.", secret=True),
    _s("MCP_RESOURCE_URI", None, "mcp", "string",
       "Public resource URI advertised by the OAuth protected-resource metadata "
       "endpoint."),
    _s("MCP_OAUTH_ISSUER_URL", None, "mcp", "string",
       "Public HTTPS issuer origin that enables the MCP OAuth 2.1 authorization "
       "server. Unset disables OAuth discovery."),
    _s("MCP_OAUTH_SIGNING_KEY", None, "mcp", "secret",
       "Signing key for MCP OAuth tokens; falls back to SECRET_KEY.", secret=True),
    _s("MCP_OAUTH_TOKEN_TTL", "3600", "mcp", "int",
       "Lifetime in seconds of an issued MCP OAuth access token."),
    _s("MCP_OAUTH_CODE_TTL", "300", "mcp", "int",
       "Lifetime in seconds of an MCP OAuth authorization code."),
    _s("MCP_OAUTH_MAX_CLIENTS", "200", "mcp", "int",
       "Maximum registered MCP OAuth clients kept."),

    # -- security ----------------------------------------------------------
    _s("SECRET_KEY", "devsecret", "security", "secret",
       "Deployment signing secret for sessions, MCP instance tokens and OAuth. "
       "Production refuses the development placeholder.", secret=True),
    _s("SESSION_TTL_HOURS", "72", "security", "int",
       "Lifetime in hours of a browser session."),
    _s("AUTH_MIN_PASSWORD_LENGTH", "12", "security", "int",
       "Minimum length of a local account password."),
    _s("AUTH_PASSWORD_HISTORY", "5", "security", "int",
       "How many previous password hashes are remembered and refused on change."),
    _s("AUTH_LOCKOUT_THRESHOLD", "5", "security", "int",
       "Failed login attempts before an account is temporarily locked."),
    _s("AUTH_LOCKOUT_MINUTES", "15", "security", "int",
       "Duration in minutes of a login lockout."),
    _s("BOOTSTRAP_ADMIN_EMAIL", None, "security", "string",
       "Email of the bootstrap administrator created at first boot when the users "
       "table is empty."),
    _s("BOOTSTRAP_ADMIN_PASSWORD", None, "security", "secret",
       "Password of the bootstrap administrator. Change it after first login.",
       secret=True),
    _s("ALLOWED_HOSTS", "*", "security", "list",
       "Comma-separated Host header values accepted by the API."),
    _s("CORS_ORIGINS", "", "security", "list",
       "Comma-separated browser origins allowed to make credentialed requests. "
       "Required and must be explicit in production."),
    _s("TRUSTED_PROXIES", "", "security", "list",
       "Comma-separated proxy addresses trusted for X-Forwarded-* headers."),
    _s("OUTBOUND_ALLOWED_CIDRS", "", "security", "list",
       "Comma-separated private/loopback CIDRs the crawler may reach; the outbound "
       "guard refuses them by default."),
    _s("cfAccessClientId", "", "security", "string",
       "Deployment-wide Cloudflare Access service-token client id, used by a "
       "reference site that carries no credential of its own."),
    _s("cfAccessClientSecret", "", "security", "secret",
       "Deployment-wide Cloudflare Access service-token client secret, used by a "
       "reference site that carries no credential of its own.", secret=True),
    _s("CF_TOKEN_URL", "", "security", "string",
       "Optional Cloudflare Access token URL used to mint a bearer token in "
       "addition to service-token headers."),

    # -- rate limiting -----------------------------------------------------
    _s("RATE_LIMIT_ENABLED", "true", "rate_limiting", "bool",
       "Enable the API rate limiter."),
    _s("RATE_LIMIT_REQUESTS_PER_MINUTE", "600", "rate_limiting", "int",
       "Authenticated request budget per minute."),
    _s("RATE_LIMIT_AUTH_PER_MINUTE", "60", "rate_limiting", "int",
       "Request budget per minute for authentication endpoints."),

    # -- LLM diagnostics ---------------------------------------------------
    _s("KB_LLM_CACHE_DIALECT", "openai", "llm_diagnostics", "string",
       "Prefix-cache request dialect: openai (prefix_caching), anthropic "
       "(cache_control) or off (send neither)."),
    _s("KB_LLM_REPLAY_DIR", None, "llm_diagnostics", "path",
       "Directory of recorded model responses for tests. A miss fails loudly "
       "instead of calling out."),
    _s("KB_LLM_RECORD_DIR", None, "llm_diagnostics", "path",
       "Directory where live model calls are recorded for replay."),

    # -- per-instance settings stored in kb_instance_settings ---------------
    _s("instance.search.mode", "hybrid", "instance_search", "string",
       "Search mode per knowledge base: hybrid, lexical or semantic.",
       scope="instance", editable=True),
    _s("instance.search.lexical_weight", "0.4", "instance_search", "float",
       "Weight of the lexical (full-text) score in hybrid search, 0–1.",
       scope="instance", editable=True),
    _s("instance.search.semantic_weight", "0.6", "instance_search", "float",
       "Weight of the semantic (embedding) score in hybrid search, 0–1.",
       scope="instance", editable=True),
    _s("instance.search.rrf_k", "60", "instance_search", "int",
       "Reciprocal-rank-fusion k constant used to merge lexical and semantic ranks.",
       scope="instance", editable=True),
    _s("instance.search.recency_weight", "0.0", "instance_search", "float",
       "Recency boost weight, 0–1. Off by default so ordering changes deliberately.",
       scope="instance", editable=True),
    _s("instance.search.field_boost", "0.0", "instance_search", "float",
       "Field-match boost weight, 0–1 (1.0 is a hard filter).",
       scope="instance", editable=True),
    _s("instance.search.min_score_percentile", "0.0", "instance_search", "float",
       "Minimum score percentile a hit must reach, 0–0.9.",
       scope="instance", editable=True),
    _s("instance.search.rerank", "auto", "instance_search", "string",
       "Reranking mode: off, auto (use the configured cross-encoder when set) or "
       "local.", scope="instance", editable=True),
    _s("instance.governance.verify_citations", "false", "instance_governance", "bool",
       "Verify that each cited passage supports the sentence citing it. Off by "
       "default because it costs one judge call per citation.",
       scope="instance", editable=True),

    # -- testing -----------------------------------------------------------
    _s("KB_TEST_DATABASE_URL", None, "testing", "string",
       "PostgreSQL URL the integration test suite uses for scratch databases. "
       "Never needed in production.", secret=True),
)


BY_KEY: Dict[str, SettingSpec] = {spec.key: spec for spec in CATALOG}


def document(spec: SettingSpec) -> Dict[str, Any]:
    """The row document for one setting, as stored in control.app_settings."""
    return {
        "key": spec.key,
        "value": None if spec.secret else spec.default,
        "json_value": spec.metadata(),
        "description": spec.description,
        "category": spec.category,
        "is_required": False,
        "is_editable": spec.editable,
    }


_INSERT = text(
    """
    INSERT INTO app_settings
        (key, value, json_value, description, category, is_required, is_editable)
    VALUES
        (:key, :value, CAST(:json_value AS JSON), :description, :category,
         :is_required, :is_editable)
    ON CONFLICT (key) DO UPDATE SET
        value = EXCLUDED.value,
        json_value = EXCLUDED.json_value,
        description = EXCLUDED.description,
        category = EXCLUDED.category,
        is_required = EXCLUDED.is_required,
        is_editable = EXCLUDED.is_editable,
        updated_at = NOW()
    """
)


_DELETE_MISSING = text(
    "DELETE FROM app_settings WHERE key NOT IN :keys"
).bindparams(bindparam("keys", expanding=True))


def seed_app_settings(engine: Engine) -> int:
    """Upsert every catalogue entry into the control database's ``app_settings``.

    Idempotent and self-healing: the table is created if absent (using the model
    definition) and rows are upserted by key, so a re-run never duplicates or
    loses documentation. ``override_value`` (the administrator's value) is NEVER
    touched here. Called by the ``0025_settings_catalog`` migration and on every
    boot so the documentation stays in step with the code.
    """
    import app.models.sql.settings  # noqa: F401  (registers app_settings)
    from app.models.sql.base import Base

    table = Base.metadata.tables["app_settings"]
    table.create(bind=engine, checkfirst=True)

    rows = [document(spec) for spec in CATALOG]
    with engine.begin() as conn:
        for row in rows:
            conn.execute(
                _INSERT,
                {**row, "json_value": json.dumps(row["json_value"])},
            )
        # Drop rows that document a setting no longer in the catalogue (a
        # retired setting and its override must not linger after the code that
        # read it is gone).
        conn.execute(
            _DELETE_MISSING,
            {"keys": [spec.key for spec in CATALOG]},
        )
    return len(rows)
