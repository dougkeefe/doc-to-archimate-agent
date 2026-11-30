"""Regression tests for defects found in code review."""

import copy
import json
import urllib.error

import pytest
from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from archimport import llm
from archimport.__main__ import main
from archimport.config import ConfigError, load_config, redact_url
from archimport.extract import ShapeError, parse_reply
from archimport.load_docx import load_docx
from archimport.merge import merge
from archimport.records import REMOVED, Chunk
from archimport.validate import load_rules, validate_chunk, validate_model
from conftest import SAMPLES
from fakes import FakeLLM, completion, sequence


# ---- Word loader

def test_content_control_text_is_loaded(tmp_path):
    d = Document()
    d.add_heading("1 Scope", level=1)
    para = d.add_paragraph("Inside a content control.")
    sdt, content = OxmlElement("w:sdt"), OxmlElement("w:sdtContent")
    sdt.append(content)
    para._p.addprevious(sdt)
    content.append(para._p)  # moves the paragraph into the control
    path = tmp_path / "sdt.docx"
    d.save(str(path))
    [block] = load_docx(path).blocks
    assert block.location == "1 Scope" and block.text == "Inside a content control."


def test_malformed_table_fails_only_that_document(tmp_path):
    d = Document()
    table = d.add_table(rows=2, cols=1)
    table.cell(0, 0).text = "x"
    tc_pr = table.rows[0].cells[0]._tc.get_or_add_tcPr()
    tc_pr.append(OxmlElement("w:vMerge"))  # continuation merge on the first row: invalid
    bad = tmp_path / "docs" / "bad.docx"
    bad.parent.mkdir()
    d.save(str(bad))
    (bad.parent / "good.pdf").write_bytes((SAMPLES / "Billing Overview.pdf").read_bytes())
    assert main([str(bad.parent), "--dry-run"], env={}) == 2


def test_circular_style_inheritance_does_not_hang(tmp_path):
    d = Document()
    a = d.styles.add_style("Loop A", WD_STYLE_TYPE.PARAGRAPH)
    b = d.styles.add_style("Loop B", WD_STYLE_TYPE.PARAGRAPH)
    a.base_style, b.base_style = b, a
    d.add_paragraph("text", style="Loop A")
    path = tmp_path / "loop.docx"
    d.save(str(path))
    assert load_docx(path).blocks[0].text == "text"


# ---- validation

CHUNK = Chunk("d.docx", "0" * 64, 0, (("s", "Order Service calls Billing."),))


def element(ref, name, basis="extracted", rationale=None, excerpt="Order Service calls Billing."):
    return {"ref": ref, "type": "ApplicationComponent", "name": name, "confidence": 0.9,
            "provenance": {"location": "s", "excerpt": excerpt, "basis": basis, "rationale": rationale}}


def test_model_inferred_without_rationale_is_removed_even_if_excerpt_missing():
    _, _, [claim] = validate_chunk({"elements": [element("e1", "X", basis="inferred", excerpt="nope")]}, CHUNK)
    assert claim.status == REMOVED and "no_rationale" in claim.reasons


def test_self_loop_created_by_merge_is_removed():
    raw = {"elements": [element("e1", "Order Service"), element("e2", "Order-Service")],
           "relationships": [{"type": "Serving", "source": "e1", "target": "e2", "confidence": 0.9,
                              "provenance": {"location": "s", "excerpt": "Order Service calls Billing."}}]}
    els, rels, _ = validate_chunk(raw, CHUNK)
    model = merge([(els, rels)])
    [claim] = validate_model(model, load_rules())
    assert claim.reasons == ["self_relationship_after_merge"] and not model.relationships


# ---- reply parsing

@pytest.mark.parametrize("confidence", ["1" + "0" * 400, "NaN", "Infinity"])
def test_non_finite_confidence_rejected(confidence):
    with pytest.raises(ShapeError, match="confidence"):
        parse_reply('{"elements": [{"ref": "e1", "type": "Node", "name": "n", "confidence": %s}]}' % confidence)


def test_lone_surrogate_replaced():
    data = parse_reply('{"elements": [{"ref": "e1", "type": "Node", "name": "n\\ud83d", "confidence": 1}]}')
    data["elements"][0]["name"].encode("utf-8")  # must not raise


# ---- config

@pytest.mark.parametrize("url", ["http://localhost:11434x/v1", "http://localhost:99999/v1", "http:///v1"])
def test_invalid_base_url(url):
    with pytest.raises(ConfigError, match="LLM_BASE_URL"):
        load_config({"LLM_BASE_URL": url, "LLM_MODEL": "m"})


@pytest.mark.parametrize("name,value", [("LLM_TIMEOUT_S", "inf"), ("LLM_TEMPERATURE", "nan")])
def test_non_finite_numbers_rejected(name, value):
    with pytest.raises(ConfigError, match=name):
        load_config({"LLM_BASE_URL": "http://h/v1", "LLM_MODEL": "m", name: value})


def test_redact_url():
    assert redact_url("https://user:pw@gw.example:8443/v1?k=1") == "https://gw.example:8443/v1"


# ---- LLM client

def test_redirect_not_followed_and_key_not_forwarded():
    with FakeLLM(sequence(completion("{}"))) as other:
        def redirect(_body):
            return 302, ""
        with FakeLLM(redirect) as gateway:
            original = gateway.server.RequestHandlerClass.send_header

            def send_header(handler, key, value, _orig=original):
                _orig(handler, key, value)
                if key == "Content-Type":
                    _orig(handler, "Location", other.base_url + "/chat/completions")

            gateway.server.RequestHandlerClass.send_header = send_header
            cfg = load_config({"LLM_BASE_URL": gateway.base_url, "LLM_MODEL": "m", "LLM_API_KEY": "s3cret"})
            with pytest.raises(llm.LLMError, match="redirect"):
                llm.chat([], cfg)
    assert other.calls == 0


def test_timeout_is_not_reported_as_unreachable(monkeypatch):
    def slow(*_args):
        raise urllib.error.URLError(TimeoutError("timed out"))

    monkeypatch.setattr(llm, "_post", slow)
    with pytest.raises(llm.LLMError) as e:
        llm.chat([], load_config({"LLM_BASE_URL": "http://h/v1", "LLM_MODEL": "m"}))
    assert not e.value.unreachable and "timed out" in str(e.value)


# ---- CLI

def test_document_without_text_counts_as_failed(tmp_path):
    from make_fixtures import write_pdf

    blank = tmp_path / "docs" / "scan.pdf"
    blank.parent.mkdir()
    write_pdf(blank, [""])
    (blank.parent / "good.pdf").write_bytes((SAMPLES / "Billing Overview.pdf").read_bytes())
    with FakeLLM(sequence(completion('{"elements": [], "relationships": []}'))) as fake:
        env = {"LLM_BASE_URL": fake.base_url, "LLM_MODEL": "m"}
        assert main([str(blank.parent), "M", "--home", str(tmp_path / "out")], env=env) == 2
    run = json.loads((tmp_path / "out" / ".m" / "run.json").read_text())
    scan = next(f for f in run["files"] if f["file"] == "scan.pdf")
    assert scan["status"] == "failed" and scan["error"] == "no extractable text"


def test_unexpected_error_in_one_chunk_does_not_stop_run(tmp_path, monkeypatch):
    import archimport.__main__ as cli

    real = cli.validate_chunk

    def flaky(raw, chunk):
        if chunk.file.endswith(".docx"):
            raise RuntimeError("boom")
        return real(raw, chunk)

    monkeypatch.setattr(cli, "validate_chunk", flaky)
    with FakeLLM(sequence(completion('{"elements": [], "relationships": []}'))) as fake:
        env = {"LLM_BASE_URL": fake.base_url, "LLM_MODEL": "m"}
        assert main([str(SAMPLES), "M", "--home", str(tmp_path)], env=env) == 2
    run = json.loads((tmp_path / ".m" / "run.json").read_text())
    assert run["failed_chunks"][0]["error"] == "unexpected error: RuntimeError: boom"


# ---------------------------------------------------------------- hosted-provider review fixes


def test_interrupt_cancels_queued_chunks_when_concurrent():
    """Ctrl-C during a parallel run must not keep sending (and paying for) every queued chunk.

    Guards behaviour rather than a reproduced bug: CPython's Executor.map already cancels pending
    futures when interrupted; _extract_all also cancels explicitly so it doesn't rely on that.
    """
    import threading
    import time

    from archimport.__main__ import _extract_all

    calls = []
    lock = threading.Lock()

    class Interrupting:
        def extract(self, chunk):
            with lock:
                calls.append(chunk)
            if chunk == 0:
                raise KeyboardInterrupt
            time.sleep(0.05)
            return {"elements": [], "relationships": []}

    with pytest.raises(KeyboardInterrupt):
        _extract_all(Interrupting(), list(range(40)), 2, label=str)
    assert len(calls) < 10, f"{len(calls)} of 40 chunks were still sent after the interrupt"


def test_non_finite_retry_after_falls_back_to_backoff():
    from archimport import llm

    assert llm._retry_after({"Retry-After": "nan"}) is None
    assert llm._retry_after({"Retry-After": "inf"}) is None
    assert llm._retry_after({"retry-after": "3"}) == 3.0


@pytest.mark.parametrize("url,provider,key_var", [
    ("https://api.anthropic.com/v1", "anthropic", "ANTHROPIC_API_KEY"),
    ("https://API.OpenAI.com/v1/", "openai", "OPENAI_API_KEY"),
])
def test_base_url_on_hosted_api_host_infers_that_provider(url, provider, key_var):
    """LLM_BASE_URL pointed at Anthropic's API used to be sent OpenAI-format requests without a key."""
    from archimport.config import load_config

    cfg = load_config({"LLM_BASE_URL": url, key_var: "k", "LLM_MODEL": "m"})
    assert (cfg.provider, cfg.api_key) == (provider, "k")
