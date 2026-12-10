"""The LLM seam: one place calls the model, and it records what it cost.

These tests do not reach a model server. They pin the contract the rest of the
code depends on: a missing server returns None (so callers degrade), a call is
recorded once, and an unparseable judge reply is a parse failure, not a zero.
"""

from __future__ import annotations

from app.services.kb import llm


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.content = b"x"

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, payload=None, exc=None, status=200):
        self._payload = payload or {}
        self._exc = exc
        self._status = status
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, headers=None):
        self.calls.append({"url": url, "json": json})
        if self._exc:
            raise self._exc
        return _FakeResponse(self._payload, self._status)


def _install(monkeypatch, client):
    monkeypatch.setattr(llm.httpx, "Client", lambda *a, **k: client)
    records = []
    monkeypatch.setattr(llm, "_record_usage", lambda **kw: records.append(kw))
    return records


def test_missing_server_returns_none_and_records_a_failure(monkeypatch):
    client = _FakeClient(exc=RuntimeError("connection refused"))
    records = _install(monkeypatch, client)
    out = llm.chat([{"role": "user", "content": "hi"}], operation="narrative",
                   instance_id="kbi_x")
    assert out is None
    assert records and records[0]["status"] == "failed"


def test_successful_call_reports_usage_from_the_server(monkeypatch):
    client = _FakeClient(
        {
            "choices": [{"message": {"content": "hello"}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7},
        }
    )
    records = _install(monkeypatch, client)
    out = llm.chat([{"role": "user", "content": "hi"}], operation="judge",
                   instance_id="kbi_x")
    assert out is not None and out.text == "hello"
    assert out.prompt_tokens == 11 and out.completion_tokens == 7
    assert out.estimated is False
    assert records[0]["status"] == "ok" and records[0]["prompt_tokens"] == 11


def test_usage_is_estimated_when_the_server_omits_it(monkeypatch):
    client = _FakeClient({"choices": [{"message": {"content": "x" * 370}}]})
    _install(monkeypatch, client)
    out = llm.chat([{"role": "user", "content": "hi"}], instance_id="kbi_x")
    assert out.estimated is True
    assert out.completion_tokens >= 90


def test_thinking_is_disabled_and_model_resolves(tmp_path, monkeypatch):
    client = _FakeClient({"choices": [{"message": {"content": "ok"}}], "usage": {}})
    _install(monkeypatch, client)
    llm.chat([{"role": "user", "content": "hi"}], model="my-model", instance_id="k")
    sent = client.calls[0]["json"]
    assert sent["model"] == "my-model"
    assert sent["chat_template_kwargs"] == {"enable_thinking": False}


def test_no_instance_id_means_no_usage_row(monkeypatch):
    """The recorder itself no-ops without an instance, so a call made outside a
    request (a script) does not write an unattributable row."""
    from app.services.kb import usage

    called = []
    monkeypatch.setattr(usage, "record", lambda **kw: called.append(kw))
    assert llm._record_usage(
        instance_id=None, operation="llm", model="m", prompt_tokens=1,
        completion_tokens=1, status="ok", actor=None, request_id=None,
        latency_ms=1, estimated=False,
    ) is None
    assert called == []


def test_parse_json_tolerates_prose_around_the_object():
    assert llm.parse_json('Sure: {"score": 1} thanks') == {"score": 1}
    assert llm.parse_json("not json at all") is None
    assert llm.parse_json('{"score": 0.5}') == {"score": 0.5}


def test_code_fences_are_stripped():
    assert llm._strip_fences('```json\n{"a":1}\n```') == '{"a":1}'
