import json

import pytest

from archimport import llm
from archimport.config import load_config
from fakes import FakeLLM, completion, sequence


def cfg(fake, **extra):
    return load_config({"LLM_BASE_URL": fake.base_url, "LLM_MODEL": "m", **extra})


def test_chat_sends_openai_request_with_json_mode():
    with FakeLLM(sequence(completion('{"ok": 1}'))) as fake:
        assert llm.chat([{"role": "user", "content": "hi"}], cfg(fake, LLM_API_KEY="tok")) == '{"ok": 1}'
    body = fake.requests[0]
    assert body["model"] == "m" and body["temperature"] == 0.0
    assert body["response_format"] == {"type": "json_object"}
    assert fake.headers[0]["Authorization"] == "Bearer tok"


def test_no_auth_header_without_key_and_json_mode_off():
    with FakeLLM(sequence(completion("x"))) as fake:
        llm.chat([], cfg(fake, LLM_JSON_MODE="false"))
    assert "Authorization" not in fake.headers[0]
    assert "response_format" not in fake.requests[0]


def test_falls_back_when_response_format_unsupported():
    unsupported = (400, json.dumps({"error": "response_format is not supported"}))
    with FakeLLM(sequence(unsupported, completion("a"), completion("b"))) as fake:
        c = cfg(fake)
        assert llm.chat([], c) == "a"
        assert llm.chat([], c) == "b"  # remembered: no second 400
    assert ["response_format" in r for r in fake.requests] == [True, False, False]


def test_retries_once_on_server_error():
    with FakeLLM(sequence((500, "boom"), completion("ok"))) as fake:
        assert llm.chat([], cfg(fake)) == "ok"
    assert fake.calls == 2


def test_gives_up_after_one_retry():
    with FakeLLM(sequence((503, "busy"))) as fake:
        with pytest.raises(llm.LLMError, match="503"):
            llm.chat([], cfg(fake))
    assert fake.calls == 2


def test_client_error_is_not_retried():
    with FakeLLM(sequence((401, "unauthorized"))) as fake:
        with pytest.raises(llm.LLMError, match="401"):
            llm.chat([], cfg(fake, LLM_API_KEY="s3cret"))
    assert fake.calls == 1


def test_unreachable_endpoint():
    c = load_config({"LLM_BASE_URL": "http://127.0.0.1:9/v1", "LLM_MODEL": "m", "LLM_TIMEOUT_S": "2",
                     "LLM_API_KEY": "s3cret"})
    with pytest.raises(llm.LLMError) as e:
        llm.chat([], c)
    assert e.value.unreachable
    assert "s3cret" not in str(e.value)


def test_malformed_server_response():
    with FakeLLM(sequence((200, '{"nope": true}'))) as fake:
        with pytest.raises(llm.LLMError, match="unexpected response"):
            llm.chat([], cfg(fake))
