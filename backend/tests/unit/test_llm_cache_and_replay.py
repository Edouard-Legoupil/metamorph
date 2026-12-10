"""The LLM seam's two test-facing properties: a cache hint, and replay.

Prompt caching is an optimisation the operator chooses a dialect for; guessing
wrong makes a strict server reject the request, so each dialect's payload is
pinned. Replay exists so a prompt change is visible: a miss must fail, never fall
back to a live model.
"""

from __future__ import annotations

import json

import httpx
import pytest

from app.services.kb import llm

MESSAGES = [
    {"role": "system", "content": "The report text, identical on every call."},
    {"role": "user", "content": "Score these components."},
]


class FakeResponse:
    status_code = 200

    def __init__(self, content='"ok"'):
        self._content = content
        self.content = b"{}"

    def json(self):
        return {"choices": [{"message": {"content": self._content}}], "usage": {}}


@pytest.fixture()
def capture(monkeypatch):
    captured = {}
    response = FakeResponse()

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            captured["payload"] = json
            return response

    monkeypatch.setattr(httpx, "Client", Client)
    monkeypatch.delenv("KB_LLM_REPLAY_DIR", raising=False)
    monkeypatch.delenv("KB_LLM_RECORD_DIR", raising=False)
    monkeypatch.delenv("KB_LLM_CACHE_DIALECT", raising=False)
    return captured


def test_the_openai_dialect_sends_the_prefix_caching_switch(capture):
    llm.chat(MESSAGES, model="m", cache_prefix=True)
    assert capture["payload"]["prefix_caching"] is True


def test_no_hint_is_sent_without_cache_prefix(capture):
    llm.chat(MESSAGES, model="m")
    assert "prefix_caching" not in capture["payload"]


def test_the_off_dialect_sends_neither_hint(capture, monkeypatch):
    monkeypatch.setenv("KB_LLM_CACHE_DIALECT", "off")
    llm.chat(MESSAGES, model="m", cache_prefix=True)
    assert "prefix_caching" not in capture["payload"]
    assert isinstance(capture["payload"]["messages"][0]["content"], str)


def test_the_anthropic_dialect_marks_the_first_block(capture, monkeypatch):
    monkeypatch.setenv("KB_LLM_CACHE_DIALECT", "anthropic")
    llm.chat(MESSAGES, model="m", cache_prefix=True)
    first = capture["payload"]["messages"][0]
    assert isinstance(first["content"], list)
    assert first["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert first["content"][0]["text"] == MESSAGES[0]["content"]


def test_json_mode_sets_the_response_format(capture):
    llm.chat(MESSAGES, model="m", json_mode=True)
    assert capture["payload"]["response_format"] == {"type": "json_object"}


def test_a_replay_miss_fails_instead_of_calling_out(capture, tmp_path, monkeypatch):
    monkeypatch.setenv("KB_LLM_REPLAY_DIR", str(tmp_path))
    with pytest.raises(llm.ReplayMiss, match="no recorded LLM response"):
        llm.chat(MESSAGES, model="m")
    assert "payload" not in capture, "a miss must not reach the network"


def test_a_recorded_response_is_returned_without_a_call(capture, tmp_path, monkeypatch):
    key = llm.replay_key(model="m", messages=MESSAGES)
    (tmp_path / f"{key}.json").write_text(
        json.dumps({"text": "recorded answer", "model": "m", "prompt_tokens": 3,
                    "completion_tokens": 2})
    )
    monkeypatch.setenv("KB_LLM_REPLAY_DIR", str(tmp_path))

    completion = llm.chat(MESSAGES, model="m")

    assert completion.text == "recorded answer"
    assert completion.raw.get("replay") is True
    assert "payload" not in capture


def test_recording_then_replaying_round_trips(capture, tmp_path, monkeypatch):
    monkeypatch.setenv("KB_LLM_RECORD_DIR", str(tmp_path / "recordings"))
    monkeypatch.setattr(
        "app.services.kb.llm._strip_fences", lambda text: text
    )
    first = llm.chat(MESSAGES, model="m")

    recordings = list((tmp_path / "recordings").glob("*.json"))
    assert len(recordings) == 1

    # A changed prompt is a different request and therefore a different key: the
    # point of the mechanism is that this fails rather than silently reusing.
    changed = [{"role": "system", "content": "different"}, *MESSAGES[1:]]
    monkeypatch.delenv("KB_LLM_RECORD_DIR")
    monkeypatch.setenv("KB_LLM_REPLAY_DIR", str(tmp_path / "recordings"))
    with pytest.raises(llm.ReplayMiss):
        llm.chat(changed, model="m")

    replayed = llm.chat(MESSAGES, model="m")
    assert replayed.text == first.text


def test_the_replay_key_is_stable_and_parameter_sensitive():
    base = llm.replay_key(model="m", messages=MESSAGES)
    assert base == llm.replay_key(model="m", messages=MESSAGES)
    assert base != llm.replay_key(model="other", messages=MESSAGES)
    assert base != llm.replay_key(model="m", messages=MESSAGES, temperature=0.7)
    assert base != llm.replay_key(model="m", messages=MESSAGES, cache_prefix=True)
