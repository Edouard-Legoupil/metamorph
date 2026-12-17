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

import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import httpx

from app.core import runtime_settings

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "180"))


def _refresh_settings() -> None:
    global DEFAULT_TIMEOUT
    DEFAULT_TIMEOUT = runtime_settings.get_float("LLM_TIMEOUT", 180.0)


runtime_settings.register(_refresh_settings)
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


class ReplayMiss(RuntimeError):
    """A replay was requested for a request that was never recorded.

    Deliberately fatal for the test: falling back to a live call would make the
    suite depend on an endpoint and hide the fact that a prompt changed.
    """


# The fields that define a request's identity for replay. Everything the model
# sees, and the parameters that change its output, nothing else.
_KEY_FIELDS = (
    "model",
    "messages",
    "temperature",
    "max_tokens",
    "response_format",
    "prefix_caching",
    "chat_template_kwargs",
)


def _replay_key(payload: Dict[str, Any]) -> str:
    material = {field: payload.get(field) for field in _KEY_FIELDS}
    encoded = json.dumps(material, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]


def replay_key(
    *, model: str, messages: List[Dict[str, str]], temperature: float = 0.0,
    max_tokens: Optional[int] = None, json_mode: bool = False,
    cache_prefix: bool = False,
) -> str:
    """The key a recorded response for this request would be stored under.

    Exposed so a recording can be written by a test without reimplementing the
    request payload.
    """
    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    if cache_prefix:
        payload["prefix_caching"] = True
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    return _replay_key(payload)


def _replay(directory: str, key: str) -> Completion:
    path = os.path.join(directory, f"{key}.json")
    if not os.path.isfile(path):
        raise ReplayMiss(
            f"no recorded LLM response for {key} in {directory}: the prompt, model "
            "or parameters changed, or the case was never recorded"
        )
    with open(path, encoding="utf-8") as handle:
        stored = json.load(handle)
    return Completion(
        text=stored.get("text") or "",
        model=stored.get("model") or "replay",
        prompt_tokens=stored.get("prompt_tokens"),
        completion_tokens=stored.get("completion_tokens"),
        estimated=bool(stored.get("estimated", True)),
        latency_ms=0,
        raw={"replay": True},
    )


def _record(directory: str, key: str, completion: Completion) -> None:
    os.makedirs(directory, exist_ok=True)
    payload = {
        "text": completion.text,
        "model": completion.model,
        "prompt_tokens": completion.prompt_tokens,
        "completion_tokens": completion.completion_tokens,
        "estimated": completion.estimated,
    }
    with open(os.path.join(directory, f"{key}.json"), "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)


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
    cache_prefix: bool = False,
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

    ``cache_prefix`` asks the server to cache the leading context (the first
    message) across calls. A mapping run sends the same report text as the system
    prompt for every component set, so caching it pays for the report once. Where
    the server does not support prefix caching the field is simply ignored — it is
    an optimisation hint, never a correctness dependency.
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
    if cache_prefix and messages:
        # The dialects differ and guessing wrong can make a strict server reject
        # the request, so the operator names the dialect rather than the code
        # trying to satisfy both:
        #   openai (default) — the vLLM/OpenAI ``prefix_caching`` switch, which an
        #                      endpoint without support simply ignores;
        #   anthropic        — ``cache_control`` on the first content block;
        #   off              — send neither.
        dialect = (os.getenv("KB_LLM_CACHE_DIALECT") or "openai").strip().lower()
        if dialect == "openai":
            payload["prefix_caching"] = True
        elif dialect == "anthropic":
            first = messages[0]
            content = first.get("content")
            if isinstance(content, str):
                payload["messages"] = [
                    {
                        "role": first.get("role", "system"),
                        "content": [
                            {
                                "type": "text",
                                "text": content,
                                "cache_control": {"type": "ephemeral"},
                            }
                        ],
                    },
                    *messages[1:],
                ]
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    # Record/replay is a test seam, not a cache: when a replay directory is set,
    # a miss raises instead of calling out, so a changed prompt fails the suite
    # loudly rather than depending on whatever model happens to be running.
    replay_dir = os.getenv("KB_LLM_REPLAY_DIR")
    if replay_dir:
        return _replay(replay_dir, _replay_key(payload))
    record_dir = os.getenv("KB_LLM_RECORD_DIR")

    url = f"{base_url()}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key()}",
    }
    body: Dict[str, Any] = {}
    try:
        with httpx.Client(timeout=timeout or DEFAULT_TIMEOUT) as client:
            response = client.post(url, json=payload, headers=headers)
        # Read the body through ``json()`` rather than gating on
        # ``response.content``: a test double or a minimal HTTP adapter may
        # expose only ``json()``, and a missing attribute there used to turn a
        # successful reply into "network failure".
        try:
            body = response.json()
        except Exception:
            body = {}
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

    completion = Completion(
        text=_strip_fences(content),
        model=chosen,
        prompt_tokens=int(prompt_tokens),
        completion_tokens=int(completion_tokens),
        estimated=estimated,
        latency_ms=latency_ms,
        raw=body,
    )
    if record_dir:
        try:
            _record(record_dir, _replay_key(payload), completion)
        except OSError as exc:  # a read-only checkout must not fail the call
            log.warning("LLM response not recorded: %s", exc)
    return completion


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
