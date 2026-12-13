"""Per-instance model providers.

Which model an instance uses is a property of that knowledge base, not of the
process. This module resolves it, with the environment as the fallback so an
existing deployment is unchanged until someone adds a row.

Two invariants:

* **The API key is a reference, never a value.** ``api_key_ref = "env:LLM_API_KEY"``
  names where the secret lives; the database holds no credential, so a dump of
  an instance is not a leak.
* **A dimension change is refused at save time.** Changing an embedding model to
  one with a different width would make every stored vector incomparable; the
  save fails naming both numbers rather than producing silently bad search.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models.sql.kb import KBInstance, KBModelProvider

log = logging.getLogger(__name__)

KINDS = ("embedding", "llm", "rerank")

_ENV_FALLBACK = {
    "embedding": {
        "base_url": lambda: os.getenv("EMBED_BASE_URL")
        or os.getenv("EMBEDDING_VLLM_URL")
        or "http://127.0.0.1:8002/v1",
        "model": lambda: os.getenv("EMBEDDING_MODEL") or "bge-m3",
        "dimensions": lambda: int(os.getenv("VECTOR_DIMENSIONS", "1024")),
    },
    "llm": {
        "base_url": lambda: os.getenv("LLM_BASE_URL")
        or os.getenv("OPENAI_API_BASE")
        or "http://127.0.0.1:8001/v1",
        "model": lambda: os.getenv("LLM_MODEL") or os.getenv("OPENAI_MODEL_NAME") or "qwen3-30b",
        "dimensions": lambda: None,
    },
    "rerank": {
        # :8006 is the cross-encoder on this host; :8003 was speech-to-text.
        "base_url": lambda: os.getenv("RERANK_BASE_URL") or "http://127.0.0.1:8006/v1",
        "model": lambda: os.getenv("RERANK_MODEL") or "bge-reranker-v2-m3",
        "dimensions": lambda: None,
    },
}


def env_provider(kind: str) -> Dict[str, Any]:
    spec = _ENV_FALLBACK.get(kind, _ENV_FALLBACK["llm"])
    return {
        "kind": kind,
        "name": f"env:{kind}",
        "base_url": spec["base_url"](),
        "model": spec["model"](),
        "dimensions": spec["dimensions"](),
        "api_key_ref": "env:LLM_API_KEY",
        "source": "environment",
    }


def list_providers(db: Session, instance_id: str) -> List[Dict[str, Any]]:
    rows = (
        db.query(KBModelProvider)
        .filter(KBModelProvider.instance_id == instance_id)
        .order_by(KBModelProvider.kind, KBModelProvider.name)
        .all()
    )
    return [{**row.as_dict(), "source": "instance"} for row in rows]


def resolve(db: Session, instance_id: str, kind: str) -> Dict[str, Any]:
    """The provider for ``kind``: the instance default, else the environment."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    row = (
        db.query(KBModelProvider)
        .filter(
            KBModelProvider.instance_id == instance_id,
            KBModelProvider.kind == kind,
            KBModelProvider.is_default.is_(True),
        )
        .first()
    ) or (
        db.query(KBModelProvider)
        .filter(KBModelProvider.instance_id == instance_id, KBModelProvider.kind == kind)
        .order_by(KBModelProvider.created_at)
        .first()
    )
    if row is None:
        return env_provider(kind)
    return {**row.as_dict(), "source": "instance"}


def _secret_for(provider: Dict[str, Any]) -> Optional[str]:
    ref = provider.get("api_key_ref") or ""
    if ref.startswith("env:"):
        return os.getenv(ref[4:])
    return None


def add_provider(
    db: Session,
    instance: KBInstance,
    *,
    kind: str,
    name: str,
    base_url: str,
    model: str,
    dimensions: Optional[int] = None,
    api_key_ref: Optional[str] = None,
    is_default: bool = True,
) -> Dict[str, Any]:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    if not (name and base_url and model):
        raise ValueError("name, base_url and model are required")
    if api_key_ref and not api_key_ref.startswith("env:"):
        raise ValueError(
            "api_key_ref must be 'env:VAR_NAME'; the key itself is never stored"
        )
    if kind == "embedding":
        dimensions = dimensions or env_provider("embedding")["dimensions"]
        existing = env_provider("embedding")["dimensions"]
        if dimensions != existing:
            raise ValueError(
                f"embedding dimensions {dimensions} do not match the vector index "
                f"width {existing}. Re-embedding at a different width requires a "
                "new index; add the provider after re-indexing."
            )

    if is_default:
        (
            db.query(KBModelProvider)
            .filter(
                KBModelProvider.instance_id == instance.id,
                KBModelProvider.kind == kind,
            )
            .update({"is_default": False})
        )
    row = KBModelProvider(
        instance_id=instance.id,
        kind=kind,
        name=name.strip(),
        base_url=base_url.strip().rstrip("/"),
        model=model.strip(),
        dimensions=dimensions,
        api_key_ref=api_key_ref,
        is_default=is_default,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {**row.as_dict(), "source": "instance"}


def delete_provider(db: Session, instance: KBInstance, provider_id: str) -> bool:
    row = db.get(KBModelProvider, provider_id)
    if row is None or row.instance_id != instance.id:
        return False
    db.delete(row)
    db.commit()
    return True


def model_for(instance_id: str, kind: str) -> Optional[str]:
    """Model name for an instance, or None to fall back to the environment.

    Opens its own short session: this is called from the LLM seam, which has no
    session of its own and must not borrow the caller's transaction.
    """
    try:
        from app.services.kb.session import instance_session

        with instance_session(instance_id) as (_local, db):
            provider = resolve(db, instance_id, kind)
            if provider.get("source") == "instance":
                return provider["model"]
    except Exception as exc:  # a missing table or instance must not break a call
        log.debug("provider lookup failed for %s/%s: %s", instance_id, kind, exc)
    return None
