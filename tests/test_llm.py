import json

import pytest

from archimport import llm
from archimport.config import load_config
from fakes import FakeLLM, completion, message, sequence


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


def test_retries_on_server_error():
    with FakeLLM(sequence((500, "boom"), completion("ok"))) as fake:
        assert llm.chat([], cfg(fake)) == "ok"
    assert fake.calls == 2


def test_gives_up_after_max_retries(sleeps):
    with FakeLLM(sequence((503, "busy"))) as fake:
        with pytest.raises(llm.LLMError, match="503"):
            llm.chat([], cfg(fake))
    assert fake.calls == 1 + llm.MAX_RETRIES
    assert len(sleeps) == llm.MAX_RETRIES
    assert sleeps == sorted(sleeps)  # exponential backoff


def test_rate_limit_waits_for_retry_after(sleeps):
    with FakeLLM(sequence((429, "slow down", {"Retry-After": "7"}), completion("ok"))) as fake:
        assert llm.chat([], cfg(fake)) == "ok"
    assert sleeps == [7.0]


def test_retry_after_is_capped(sleeps):
    with FakeLLM(sequence((429, "slow down", {"Retry-After": "86400"}), completion("ok"))) as fake:
        llm.chat([], cfg(fake))
    assert sleeps == [llm.MAX_RETRY_WAIT_S]


def test_openai_temperature_rejected_is_dropped_and_remembered():
    rejected = (400, json.dumps({"error": {"message": "Unsupported value: 'temperature' does not support 0",
                                           "type": "invalid_request_error"}}))
    with FakeLLM(sequence(rejected, completion("a"), completion("b"))) as fake:
        c = cfg(fake)
        assert llm.chat([], c) == "a"
        assert llm.chat([], c) == "b"
    assert ["temperature" in r for r in fake.requests] == [True, False, False]
    assert all("response_format" in r for r in fake.requests)


def test_error_message_is_extracted_from_json_body():
    body = json.dumps({"error": {"type": "invalid_request_error", "message": "model not found"}})
    with FakeLLM(sequence((404, body))) as fake:
        with pytest.raises(llm.LLMError, match="HTTP 404: invalid_request_error: model not found"):
            llm.chat([], cfg(fake))


def test_client_error_is_not_retried():
    with FakeLLM(sequence((401, "unauthorized"))) as fake:
        with pytest.raises(llm.LLMError, match="401 \\(check the API key\\)") as e:
            llm.chat([], cfg(fake, LLM_API_KEY="s3cret"))
    assert fake.calls == 1
    assert "s3cret" not in str(e.value)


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


# ---------------------------------------------------------------- Anthropic Messages API

MESSAGES = [{"role": "system", "content": "You extract."}, {"role": "user", "content": "chunk"}]


def acfg(fake, **extra):
    return load_config({"LLM_PROVIDER": "anthropic", "LLM_BASE_URL": fake.base_url,
                        "ANTHROPIC_API_KEY": "sk-ant-s3cret", **extra})


def test_anthropic_request_shape():
    with FakeLLM(sequence(message('{"ok": 1}'))) as fake:
        assert llm.chat(MESSAGES, acfg(fake)) == '{"ok": 1}'
    assert fake.paths == ["/v1/messages"]
    body, headers = fake.requests[0], {k.lower(): v for k, v in fake.headers[0].items()}
    assert headers["x-api-key"] == "sk-ant-s3cret"
    assert headers["anthropic-version"] == llm.ANTHROPIC_VERSION
    assert headers["anthropic-beta"] == llm.FALLBACK_BETA
    assert "authorization" not in headers
    assert body["model"] == "claude-sonnet-5-5"
    assert body["max_tokens"] == 64000
    assert body["stream"] is True
    assert body["system"] == "You extract."
    assert body["messages"] == [{"role": "user", "content": "chunk"}]
    assert body["cache_control"] == {"type": "ephemeral"}
    assert body["fallbacks"] == "default"
    for absent in ("temperature", "response_format", "output_config", "thinking"):
        assert absent not in body


def test_anthropic_effort_max_tokens_and_ignored_temperature(caplog):
    with FakeLLM(sequence(message("x"))) as fake:
        llm.chat(MESSAGES, acfg(fake, LLM_EFFORT="low", LLM_MAX_TOKENS="2000", LLM_TEMPERATURE="0.3"))
    body = fake.requests[0]
    assert body["output_config"] == {"effort": "low"}
    assert body["max_tokens"] == 2000
    assert "temperature" not in body
    assert "LLM_TEMPERATURE is ignored" in caplog.text


def test_anthropic_retry_turns_are_passed_through():
    turns = MESSAGES + [{"role": "assistant", "content": "oops"}, {"role": "user", "content": "again"}]
    with FakeLLM(sequence(message("x"))) as fake:
        llm.chat(turns, acfg(fake))
    assert [m["role"] for m in fake.requests[0]["messages"]] == ["user", "assistant", "user"]


def test_anthropic_joins_text_and_skips_thinking():
    reply = message("", thinking=True)
    data = json.loads(reply[1])
    data["content"] += [{"type": "text", "text": '{"a": '}, {"type": "text", "text": "1}"}]
    with FakeLLM(sequence((200, json.dumps(data)))) as fake:
        assert llm.chat(MESSAGES, acfg(fake)) == '{"a": 1}'


def test_anthropic_refusal_is_an_error():
    with FakeLLM(sequence(message("", "refusal", stop_details={"type": "refusal", "category": "cyber"}))) as fake:
        with pytest.raises(llm.LLMError, match="declined.*cyber"):
            llm.chat(MESSAGES, acfg(fake))


def test_anthropic_max_tokens_is_an_error():
    with FakeLLM(sequence(message('{"elements": [', "max_tokens"))) as fake:
        with pytest.raises(llm.LLMError, match="LLM_MAX_TOKENS"):
            llm.chat(MESSAGES, acfg(fake))


def test_anthropic_fallbacks_rejected_are_dropped_and_remembered():
    rejected = (400, json.dumps({"type": "error", "error": {
        "type": "invalid_request_error", "message": "fallbacks: not supported for this model"}}))
    with FakeLLM(sequence(rejected, message("a"), message("b"))) as fake:
        c = acfg(fake)
        assert llm.chat(MESSAGES, c) == "a"
        assert llm.chat(MESSAGES, c) == "b"
    assert ["fallbacks" in r for r in fake.requests] == [True, False, False]
    assert ["anthropic-beta" in {k.lower() for k in h} for h in fake.headers] == [True, False, False]


def test_anthropic_counts_fallback_replies():
    before = llm.stats["fallback_replies"]
    usage = {"input_tokens": 1, "output_tokens": 1,
             "iterations": [{"type": "message"}, {"type": "fallback_message"}]}
    with FakeLLM(sequence(message("x", usage=usage))) as fake:
        llm.chat(MESSAGES, acfg(fake))
    assert llm.stats["fallback_replies"] == before + 1


def test_anthropic_overloaded_is_retried():
    overloaded = (529, json.dumps({"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}))
    with FakeLLM(sequence(overloaded, message("ok"))) as fake:
        assert llm.chat(MESSAGES, acfg(fake)) == "ok"
    assert fake.calls == 2


def test_anthropic_auth_error_never_shows_key():
    body = json.dumps({"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}})
    with FakeLLM(sequence((401, body))) as fake:
        with pytest.raises(llm.LLMError, match="check the API key.*authentication_error") as e:
            llm.chat(MESSAGES, acfg(fake))
    assert "sk-ant-s3cret" not in str(e.value)
    assert fake.calls == 1


def test_anthropic_malformed_response():
    with FakeLLM(sequence((200, '{"nope": true}'))) as fake:
        with pytest.raises(llm.LLMError, match="unexpected response"):
            llm.chat(MESSAGES, acfg(fake))


# ---------------------------------------------------------------- streaming, truncation, model listing


def ocfg(fake, **extra):
    return load_config({"LLM_PROVIDER": "openai", "LLM_BASE_URL": fake.base_url, "OPENAI_API_KEY": "sk-oa", **extra})


def test_openai_streams_and_joins_deltas():
    with FakeLLM(sequence(completion('{"elements": [], "relationships": []}'))) as fake:
        assert llm.chat(MESSAGES, ocfg(fake)) == '{"elements": [], "relationships": []}'
    body = fake.requests[0]
    assert body["stream"] is True and body["model"] == "gpt-6.1-sol"
    assert {k.lower(): v for k, v in fake.headers[0].items()}["authorization"] == "Bearer sk-oa"


def test_local_server_is_not_streamed():
    with FakeLLM(sequence(completion("x"))) as fake:
        llm.chat(MESSAGES, cfg(fake))
    assert "stream" not in fake.requests[0]


def test_openai_length_finish_is_truncated():
    cut = (200, json.dumps({"choices": [{"message": {"content": '{"elements": ['}, "finish_reason": "length"}]}))
    with FakeLLM(sequence(cut)) as fake:
        with pytest.raises(llm.LLMError) as e:
            llm.chat(MESSAGES, ocfg(fake))
    assert e.value.truncated and not e.value.unreachable


def test_anthropic_max_tokens_is_truncated():
    with FakeLLM(sequence(message('{"elements": [', "max_tokens"))) as fake:
        with pytest.raises(llm.LLMError) as e:
            llm.chat(MESSAGES, acfg(fake))
    assert e.value.truncated


def test_sse_parsing():
    text = "event: a\ndata: one\n\n: comment\ndata: two\ndata: lines\n\ndata:[DONE]\n"
    assert llm._sse_data(text) == ["one", "two\nlines", "[DONE]"]


def test_openai_stream_error_event():
    stream = 'data: {"choices": [{"delta": {"content": "x"}}]}\n\ndata: {"error": {"message": "server overloaded"}}\n\n'
    with FakeLLM(sequence((200, stream))) as fake:
        with pytest.raises(llm.LLMError, match="server overloaded"):
            llm.chat(MESSAGES, ocfg(fake))


def test_anthropic_stream_error_event():
    stream = ('event: message_start\ndata: {"type": "message_start", "message": {"model": "m", "usage": {}}}\n\n'
              'event: error\ndata: {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}\n\n')
    with FakeLLM(sequence((200, stream))) as fake:
        with pytest.raises(llm.LLMError, match="overloaded_error: Overloaded"):
            llm.chat(MESSAGES, acfg(fake))


def test_anthropic_stream_refusal_and_fallback_usage():
    before = llm.stats["fallback_replies"]
    usage = {"output_tokens": 3, "iterations": [{"type": "message"}, {"type": "fallback_message"}]}
    with FakeLLM(sequence(message("ok", usage=usage))) as fake:
        assert llm.chat(MESSAGES, acfg(fake)) == "ok"
    assert llm.stats["fallback_replies"] == before + 1
    refusal = message("", "refusal", stop_details={"type": "refusal", "category": "bio"})
    with FakeLLM(sequence(refusal)) as fake:
        with pytest.raises(llm.LLMError, match="declined.*bio"):
            llm.chat(MESSAGES, acfg(fake))


def test_unstreamed_reply_to_a_streamed_request_is_accepted(monkeypatch):
    # Some gateways ignore "stream" and answer with one JSON body; it is used as is.
    plain_openai = json.dumps({"choices": [{"message": {"content": "whole"}, "finish_reason": "stop"}]})
    plain_anthropic = message("whole")[1]
    c = load_config({"OPENAI_API_KEY": "k"})
    monkeypatch.setattr(llm, "_send", lambda url, body, headers, cfg: (200, plain_openai))
    assert llm.chat(MESSAGES, c) == "whole"
    monkeypatch.setattr(llm, "_send", lambda url, body, headers, cfg: (200, plain_anthropic))
    assert llm.chat(MESSAGES, load_config({"ANTHROPIC_API_KEY": "k"})) == "whole"


def test_list_models():
    with FakeLLM(sequence(completion("x"))) as fake:
        fake.models = ["b-model", "a-model"]
        assert llm.list_models(cfg(fake)) == ["a-model", "b-model"]
    assert fake.paths == ["/v1/models"]


def test_transient_stream_error_is_retried(sleeps):
    broken = ('event: message_start\ndata: {"type": "message_start", "message": {"model": "m", "usage": {}}}\n\n'
              'event: error\ndata: {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}\n\n')
    with FakeLLM(sequence((200, broken), message("ok"))) as fake:
        assert llm.chat(MESSAGES, acfg(fake)) == "ok"
    assert fake.calls == 2 and len(sleeps) == 1


def test_transient_stream_error_gives_up_after_max_retries():
    broken = 'data: {"error": {"type": "server_error", "message": "boom"}}\n\n'
    with FakeLLM(sequence((200, broken))) as fake:
        with pytest.raises(llm.LLMError, match="boom"):
            llm.chat(MESSAGES, ocfg(fake))
    assert fake.calls == 1 + llm.MAX_RETRIES


def test_permanent_stream_error_is_not_retried():
    broken = 'event: error\ndata: {"type": "error", "error": {"type": "invalid_request_error", "message": "bad"}}\n\n'
    with FakeLLM(sequence((200, broken))) as fake:
        with pytest.raises(llm.LLMError, match="bad"):
            llm.chat(MESSAGES, acfg(fake))
    assert fake.calls == 1
