import json

import pytest

from archimport.config import load_config
from archimport.extract import PROMPT_VERSION, ExtractError, Extractor, ShapeError, build_messages, cache_key, parse_reply
from archimport.records import Chunk

CFG = load_config({"LLM_BASE_URL": "http://unused/v1", "LLM_MODEL": "m"})
CHUNK = Chunk("a.docx", "f" * 64, 0, (("1 Intro", "Order Service calls Billing."),))
VALID = {"elements": [{"ref": "e1", "type": "ApplicationComponent", "name": "Order Service",
                       "provenance": {"location": "1 Intro", "excerpt": "Order Service"}, "confidence": 0.9}],
         "relationships": []}


class ScriptedChat:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.messages = []

    def __call__(self, messages, cfg):
        self.messages.append(messages)
        return self.replies.pop(0)


def test_prompt_contains_types_locations_and_text():
    system, user = build_messages(CHUNK)
    assert system["role"] == "system" and "word for word" in system["content"]
    assert "ApplicationComponent" in user["content"] and "Association" in user["content"]
    assert "- 1 Intro" in user["content"]
    assert "[1 Intro]\nOrder Service calls Billing." in user["content"]


def test_parse_reply_accepts_fences_and_surrounding_prose():
    assert parse_reply("```json\n" + json.dumps(VALID) + "\n```")["elements"][0]["name"] == "Order Service"
    assert parse_reply("Here you go: " + json.dumps(VALID) + " Done.")["relationships"] == []
    assert parse_reply("{}") == {"elements": [], "relationships": []}


@pytest.mark.parametrize("reply,message", [
    ("not json", "invalid JSON"),
    ("[]", "JSON object"),
    ('{"elements": {}}', "arrays"),
    ('{"elements": [{"ref": "e1", "type": "Node", "confidence": 1}]}', "name"),
    ('{"elements": [{"ref": "e1", "type": "Node", "name": "n"}]}', "confidence"),
    ('{"elements": [{"ref": "e1", "type": "Node", "name": "a", "confidence": 1},'
     ' {"ref": "e1", "type": "Node", "name": "b", "confidence": 1}]}', "more than one"),
    ('{"relationships": [{"type": "Flow", "source": "e1", "confidence": 1}]}', "target"),
])
def test_parse_reply_rejects_bad_shapes(reply, message):
    with pytest.raises(ShapeError, match=message):
        parse_reply(reply)


def test_integer_refs_are_accepted():
    data = parse_reply('{"elements": [{"ref": 1, "type": "Node", "name": "n", "confidence": 1}],'
                       ' "relationships": [{"type": "Flow", "source": 1, "target": 1, "confidence": 1}]}')
    assert data["elements"][0]["ref"] == "1" and data["relationships"][0]["source"] == "1"


def test_retry_once_with_parser_error(tmp_path):
    chat = ScriptedChat("oops", json.dumps(VALID))
    ex = Extractor(CFG, tmp_path, chat=chat)
    assert ex.extract(CHUNK)["elements"][0]["name"] == "Order Service"
    assert ex.llm_calls == 2
    retry = chat.messages[1]
    assert retry[-2] == {"role": "assistant", "content": "oops"}
    assert "invalid JSON" in retry[-1]["content"]


def test_failed_after_retry_is_not_cached(tmp_path):
    ex = Extractor(CFG, tmp_path, chat=ScriptedChat("oops", "still bad"))
    with pytest.raises(ExtractError, match="after retry"):
        ex.extract(CHUNK)
    assert list(tmp_path.glob("*.json")) == []


def test_cache_hit_skips_llm(tmp_path):
    Extractor(CFG, tmp_path, chat=ScriptedChat(json.dumps(VALID))).extract(CHUNK)
    ex = Extractor(CFG, tmp_path, chat=ScriptedChat())  # would raise IndexError if called
    assert ex.extract(CHUNK) == VALID
    assert (ex.cache_hits, ex.llm_calls) == (1, 0)


def test_no_cache_forces_call(tmp_path):
    Extractor(CFG, tmp_path, chat=ScriptedChat(json.dumps(VALID))).extract(CHUNK)
    ex = Extractor(CFG, tmp_path, use_cache=False, chat=ScriptedChat(json.dumps(VALID)))
    ex.extract(CHUNK)
    assert ex.llm_calls == 1


def test_cache_key_depends_on_file_text_model_and_prompt():
    base = cache_key(CHUNK, "m")
    assert cache_key(CHUNK, "m") == base
    assert cache_key(CHUNK, "other") != base
    assert cache_key(Chunk("a.docx", "e" * 64, 0, CHUNK.parts), "m") != base
    assert cache_key(Chunk("a.docx", "f" * 64, 0, (("1 Intro", "changed"),)), "m") != base
    assert PROMPT_VERSION == "extract_v1"
