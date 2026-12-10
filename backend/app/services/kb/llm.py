"""The single seam through which every LLM call goes.

Before this module, ``kb/narrative.py`` and ``kb/extraction.py`` each built their
own httpx request to the OpenAI-compatible endpoint. Two call sites is already
enough for them to drift on the model name, the timeout and the thinking switch;
three would guarantee it. More importantly, neither recorded *anything*, so an
operator could not answer "what did this knowledge base cost to build".

Every call therefore goes through :func:`chat`, which:

* resolves the model from the instance's provider registry (falling back to the
  environment, so an existing deployment is unchanged),
* sends a plain ``/chat/completions`` request with thinking disabled,
* records a ``kb_llm_usage`` row — success **and** failure — with token counts
  (from the response when the server reports them, otherwise estimated),
* returns the same shape it always did, so callers change by one line.

Failure is reported, not raised: callers degrade, and the existing ``degraded``
contract in search and narrative keeps working.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import httpx

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "180"))
# Rough characters-per-token for mixed English/French prose. Only used when the
# provider does not report usage; the row says ``estimated: true``.
_CHARS_PER_TOKEN = 3.7


def base_url() -> str:
    return (
        os.getenv("LLM_BASE_URL")
        or os.getenv("OPENAI_API_BASE")
        or "http://127.0.0.1:8001/v1"
    ).rstrip("/")


def default_model() -> str:
    return os.getenv("LLM_MODEL") or os.getenv("OPENAI_MODEL_NAME") or "qwen3-30b"


def api_key() -> str:
    return os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY") or "local"


def available() -> bool:
    """Whether an LLM endpoint is configured at all."""
    return bool(base_url())


def estimate_tokens(text: str) -> int:
    return max(1, int(len(text or "") / _CHARS_PER_TOKEN))


@dataclass
class Completion:
    text: str
    model: str
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    estimated: bool
    latency_ms: int
    raw: Dict[str, Any]


def _strip_fences(text: str) -> str:
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip(), flags=re.M).strip()


def chat(
    messages: List[Dict[str, str]],
    *,
    model: Optional[str] = None,
    temperature: float = 0.0,
    timeout: Optional[float] = None,
    max_tokens: Optional[int] = None,
    json_mode: bool = False,
    operation: str = "llm",
    instance_id: Optional[str] = None,
    actor: Optional[str] = None,
    request_id: Optional[str] = None,
    resolve_model: Optional[Any] = None,
    record: bool = True,
) -> Optional[Completion]:
    """Send one chat completion. Returns None when the endpoint is unreachable.

    ``resolve_model`` is a zero-argument callable returning a configured model
    name (the provider registry); ``model`` wins when both are given. ``record``
    is False only for the usage-recorder's own recursion guard — nothing in the
    application should pass it.
    """
    if model is None and instance_id:
        # A provider row for this instance wins over the process-wide default,
        # so two knowledge bases can run different models.
        from app.services.kb import providers

        model = providers.model_for(instance_id, "llm")
    chosen = model or (resolve_model() if resolve_model else None) or default_model()
    started = time.perf_counter()
    payload: Dict[str, Any] = {
        "model": chosen,
        "messages": messages,
        "temperature": temperature,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    url = f"{base_url()}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key()}",
    }
    body: Dict[str, Any] = {}
    try:
        with httpx.Client(timeout=timeout or DEFAULT_TIMEOUT) as client:
            response = client.post(url, json=payload, headers=headers)
        body = response.json() if response.content else {}
        ok = response.status_code == 200
    except Exception as exc:  # network, timeout, malformed body
        ok = False
        body = {}
        log.warning("LLM call failed (%s): %s: %s", operation, type(exc).__name__, exc)

    latency_ms = int((time.perf_counter() - started) * 1000)

    if not ok:
        if record:
            _record_usage(
                instance_id=instance_id,
                operation=operation,
                model=chosen,
                prompt_tokens=estimate_tokens(json.dumps(messages)),
                completion_tokens=0,
                status="failed",
                actor=actor,
                request_id=request_id,
                latency_ms=latency_ms,
                estimated=True,
            )
        return None

    try:
        content = (body.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    except (AttributeError, IndexError, TypeError):
        content = ""

    usage = body.get("usage") or {}
    prompt_tokens = usage.get("prompt_tokens")
    completion_tokens = usage.get("completion_tokens")
    estimated = prompt_tokens is None or completion_tokens is None
    if prompt_tokens is None:
        prompt_tokens = estimate_tokens(json.dumps(messages))
    if completion_tokens is None:
        completion_tokens = estimate_tokens(content)

    if record:
        _record_usage(
            instance_id=instance_id,
            operation=operation,
            model=chosen,
            prompt_tokens=int(prompt_tokens),
            completion_tokens=int(completion_tokens),
            status="ok",
            actor=actor,
            request_id=request_id,
            latency_ms=latency_ms,
            estimated=estimated,
        )

    return Completion(
        text=_strip_fences(content),
        model=chosen,
        prompt_tokens=int(prompt_tokens),
        completion_tokens=int(completion_tokens),
        estimated=estimated,
        latency_ms=latency_ms,
        raw=body,
    )


def parse_json(text: str) -> Optional[Dict[str, Any]]:
    """Parse a JSON object out of a model reply, or None.

    A model that wraps its JSON in prose is common; taking the outermost braces
    is more forgiving than requiring a clean body, and returning None (rather
    than raising) is what lets a caller record "the judge failed to parse".
    """
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _record_usage(
    *,
    instance_id: Optional[str],
    operation: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    status: str,
    actor: Optional[str],
    request_id: Optional[str],
    latency_ms: int,
    estimated: bool,
) -> None:
    """Write one usage row. Never raises: accounting must not break a call."""
    if not instance_id:
        return
    try:
        from app.services.kb import usage

        usage.record(
            instance_id=instance_id,
            operation=operation,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            status=status,
            actor=actor,
            request_id=request_id,
            latency_ms=latency_ms,
            estimated=estimated,
        )
    except Exception as exc:  # a missing table must not fail the LLM call
        log.warning("LLM usage not recorded: %s", exc)
