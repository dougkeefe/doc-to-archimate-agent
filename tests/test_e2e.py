"""End-to-end: the CLI against the sample documents and a fake LLM server (OpenAI and Anthropic APIs)."""

import csv
import json
import shutil

import pytest
from lxml import etree

from archimport.__main__ import main
from conftest import SAMPLES, XSD
from fakes import FakeLLM, completion, sample_responder, sequence

NS = {"a": "http://www.opengroup.org/xsd/archimate/3.0/", "xsi": "http://www.w3.org/2001/XMLSchema-instance"}
XSI_TYPE = "{http://www.w3.org/2001/XMLSchema-instance}type"


@pytest.fixture
def fake():
    with FakeLLM(sample_responder) as f:
        yield f


def env_for(fake, **extra):
    return {"LLM_BASE_URL": fake.base_url, "LLM_MODEL": "fake-model", **extra}


def run_cli(fake, out, *extra, inputs=(str(SAMPLES),)):
    return main([*inputs, "--out", str(out), "--model-name", "Order-to-Cash", *extra], env=env_for(fake))


def read_review(out):
    with open(out / "review.csv", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def props(node, defs):
    return {defs[p.get("propertyDefinitionRef")]: p.findtext("a:value", namespaces=NS)
            for p in node.findall("a:properties/a:property", NS)}


def test_full_run(fake, tmp_path):
    assert run_cli(fake, tmp_path) == 0
    assert fake.calls == 2

    # model.xml validates against the Open Group exchange-format XSD
    doc = etree.parse(str(tmp_path / "model.xml"))
    etree.XMLSchema(etree.parse(str(XSD))).assertValid(doc)
    assert doc.getroot().findtext("a:name", namespaces=NS) == "Order-to-Cash"

    defs = {d.get("identifier"): d.findtext("a:name", namespaces=NS)
            for d in doc.findall("a:propertyDefinitions/a:propertyDefinition", NS)}
    elements = doc.findall("a:elements/a:element", NS)
    relationships = doc.findall("a:relationships/a:relationship", NS)
    assert elements and relationships

    # every element and relationship carries the provenance properties
    for node in [*elements, *relationships]:
        p = props(node, defs)
        assert p["status"] == "proposed"
        assert p["basis"] in ("extracted", "inferred")
        assert 0 <= float(p["confidence"]) <= 1
        assert p["source"] and p["excerpt"]
        if p["basis"] == "inferred":
            assert p["rationale"]

    by_name = {e.findtext("a:name", namespaces=NS): e for e in elements}
    billing = props(by_name["billing-service"], defs)  # merged across the two documents
    assert billing["source"] == ("Billing Overview.pdf#page 1;"
                                 "OTC Integration Architecture.docx#3 Application Architecture > 3.2 Events")
    assert billing["owner"] == "Billing Team"  # first document wins; conflict noted in review.csv
    assert "Microservice" not in {e.get(XSI_TYPE) for e in elements}
    flow = next(r for r in relationships if r.get(XSI_TYPE) == "Flow")
    assert props(flow, defs)["protocol"] == "Kafka"
    assert "Composition" not in {r.get(XSI_TYPE) for r in relationships}

    # review.csv: every removed / downgraded claim with its reason
    rows = read_review(tmp_path)
    reasons = {(r["status"], r["reason"]) for r in rows}
    for expected in [
        ("removed", "type_not_allowed"),
        ("removed", "no_rationale"),
        ("removed", "dangling_relationship"),
        ("removed", "relationship_not_permitted"),
        ("downgraded", "excerpt_not_found"),
        ("kept", "location_corrected"),
        ("kept", "property_conflict:owner"),
    ]:
        assert expected in reasons
    assert all(r["reason"] for r in rows if r["status"] != "kept")
    ids = {e.get("identifier") for e in [*elements, *relationships]}
    assert {r["model_id"] for r in rows if r["status"] != "removed"} == ids

    # every excerpt marked extracted is in the source text
    texts = {
        "Billing Overview.pdf": "Billing Service serves the Invoice Customer business process. "
                                "Billing Service runs on the Billing Cluster node. Order Service | Order Cluster",
        "OTC Integration Architecture.docx": "The Order Service publishes OrderPlaced events to the Billing Service "
                                             'over Kafka. The Order Service is owned by the "Order Platform Team".',
    }
    for r in rows:
        if r["status"] != "removed" and r["basis"] == "extracted":
            assert r["excerpt"] in texts[r["file"]]

    run = json.loads((tmp_path / "run.json").read_text())
    assert run["exit_code"] == 0 and run["prompt_version"] == "extract_v1"
    assert run["llm_model"] == "fake-model" and run["model_name"] == "Order-to-Cash"
    assert run["llm_provider"] == "openai-compatible" and run["concurrency"] == 1
    assert run["totals"]["llm_calls"] == 2 and run["totals"]["chunks"] == 2
    assert run["totals"]["skipped_pages"] == 1
    pdf = next(f for f in run["files"] if f["file"] == "Billing Overview.pdf")
    assert pdf["skipped_pages"] == ["page 3"]


def test_rerun_is_identical_and_uses_cache(fake, tmp_path, capsys):
    assert run_cli(fake, tmp_path) == 0
    first = (tmp_path / "model.xml").read_bytes()
    calls = fake.calls
    assert run_cli(fake, tmp_path, "--resume") == 0
    assert fake.calls == calls  # no LLM calls
    assert (tmp_path / "model.xml").read_bytes() == first
    assert "2 of 2 chunks cached" in capsys.readouterr().out
    totals = json.loads((tmp_path / "run.json").read_text())["totals"]
    assert (totals["llm_calls"], totals["cache_hits"]) == (0, 2)


def test_no_cache_calls_again(fake, tmp_path):
    run_cli(fake, tmp_path)
    run_cli(fake, tmp_path, "--no-cache")
    assert fake.calls == 4


def test_aliases(fake, tmp_path):
    aliases = tmp_path / "aliases.csv"
    aliases.write_text("Order Svc,Order Service\n")
    assert run_cli(fake, tmp_path / "out", "--aliases", str(aliases)) == 0
    doc = etree.parse(str(tmp_path / "out" / "model.xml"))
    names = [e.findtext("a:name", namespaces=NS) for e in doc.findall("a:elements/a:element", NS)]
    assert "Order Svc" in names and "Order Service" not in names  # merged; first name kept


def test_failing_document_does_not_stop_the_others(fake, tmp_path):
    docs = tmp_path / "docs"
    shutil.copytree(SAMPLES, docs)
    (docs / "broken.docx").write_bytes(b"not a word file")
    assert run_cli(fake, tmp_path / "out", inputs=(str(docs),)) == 2
    run = json.loads((tmp_path / "out" / "run.json").read_text())
    statuses = {f["file"]: f["status"] for f in run["files"]}
    assert statuses == {"Billing Overview.pdf": "ok", "OTC Integration Architecture.docx": "ok", "broken.docx": "failed"}
    assert (tmp_path / "out" / "model.xml").exists()


def test_failed_chunk_gives_exit_2_and_review_row(tmp_path):
    def responder(body):
        if "OrderPlaced" in body["messages"][1]["content"]:
            return completion("I cannot do that.")
        return sample_responder(body)

    with FakeLLM(responder) as fake:
        assert run_cli(fake, tmp_path) == 2
        assert fake.calls == 3  # one chunk ok, one chunk tried twice
    failed = [r for r in read_review(tmp_path) if r["status"] == "chunk_failed"]
    assert len(failed) == 1 and failed[0]["file"] == "OTC Integration Architecture.docx"
    run = json.loads((tmp_path / "run.json").read_text())
    assert run["failed_chunks"][0]["error"].startswith("invalid reply after retry")


def test_nothing_processed_exits_3(tmp_path):
    with FakeLLM(sequence((200, json.dumps({"choices": []})))) as fake:
        assert run_cli(fake, tmp_path) == 3
    assert (tmp_path / "run.json").exists()


def test_unreachable_server_stops_sending(tmp_path, monkeypatch):
    monkeypatch.setattr("archimport.__main__.MAX_UNREACHABLE", 1)
    env = {"LLM_BASE_URL": "http://127.0.0.1:9/v1", "LLM_MODEL": "m", "LLM_TIMEOUT_S": "2"}
    assert main([str(SAMPLES), "--out", str(tmp_path)], env=env) == 3
    run = json.loads((tmp_path / "run.json").read_text())
    assert run["failed_chunks"][1]["error"] == "not sent: LLM endpoint unreachable"


def test_dry_run_needs_no_llm_and_makes_no_calls(tmp_path, capsys):
    assert main([str(SAMPLES), "--out", str(tmp_path / "out"), "--dry-run"], env={}) == 0
    out = capsys.readouterr().out
    assert "Billing Overview.pdf: 3 blocks, 1 chunks" in out
    assert "skipped page 3" in out
    assert not (tmp_path / "out").exists()


def test_api_key_not_written(fake, tmp_path):
    main([str(SAMPLES), "--out", str(tmp_path)], env=env_for(fake, LLM_API_KEY="s3cret-token"))
    for f in tmp_path.rglob("*"):
        if f.is_file():
            assert b"s3cret-token" not in f.read_bytes(), f


def test_anthropic_provider_full_run(fake, tmp_path):
    env = {"LLM_PROVIDER": "anthropic", "LLM_BASE_URL": fake.base_url, "ANTHROPIC_API_KEY": "sk-ant-s3cret"}
    assert main([str(SAMPLES), "--out", str(tmp_path)], env=env) == 0
    assert fake.paths == ["/v1/messages", "/v1/messages"]
    etree.XMLSchema(etree.parse(str(XSD))).assertValid(etree.parse(str(tmp_path / "model.xml")))
    run = json.loads((tmp_path / "run.json").read_text())
    assert (run["llm_provider"], run["llm_model"]) == ("anthropic", "claude-sonnet-5-5")
    assert run["totals"]["chunks_ok"] == 2 and run["totals"]["fallback_replies"] == 0
    for f in tmp_path.rglob("*"):
        if f.is_file():
            assert b"sk-ant-s3cret" not in f.read_bytes(), f


def _many_docs(root):
    """Four copies of each sample (8 chunks; copies share cache keys, so writes collide)."""
    for i in range(4):
        shutil.copytree(SAMPLES, root / f"set{i}")
    return root


def test_concurrency_gives_identical_output(fake, tmp_path):
    docs = _many_docs(tmp_path / "docs")
    outputs = []
    for n in ("1", "4"):
        out = tmp_path / f"out{n}"
        env = env_for(fake, LLM_CONCURRENCY=n)
        assert main([str(docs), "--out", str(out), "--model-name", "M"], env=env) == 0
        outputs.append(((out / "model.xml").read_bytes(), (out / "review.csv").read_bytes()))
        totals = json.loads((out / "run.json").read_text())["totals"]
        assert totals["chunks_ok"] == 8 and totals["llm_calls"] + totals["cache_hits"] == 8
        assert not list((out / ".cache").glob("*.tmp"))
    assert outputs[0] == outputs[1]


def test_unreachable_server_stops_sending_with_concurrency(tmp_path, monkeypatch):
    monkeypatch.setattr("archimport.__main__.MAX_UNREACHABLE", 1)
    docs = _many_docs(tmp_path / "docs")
    env = {"LLM_BASE_URL": "http://127.0.0.1:9/v1", "LLM_MODEL": "m", "LLM_TIMEOUT_S": "2", "LLM_CONCURRENCY": "2"}
    assert main([str(docs), "--out", str(tmp_path / "out")], env=env) == 3
    errors = [f["error"] for f in json.loads((tmp_path / "out" / "run.json").read_text())["failed_chunks"]]
    assert len(errors) == 8
    assert errors.count("not sent: LLM endpoint unreachable") >= 5
