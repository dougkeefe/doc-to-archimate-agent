"""End-to-end: the CLI against the sample documents and a fake LLM server (OpenAI and Anthropic APIs)."""

import csv
import json
import shutil

import pytest
from lxml import etree

from archimport.__main__ import main
from conftest import SAMPLES, XSD
from fakes import DOCX_REPLY, FakeLLM, completion, sample_responder, sequence

NS = {"a": "http://www.opengroup.org/xsd/archimate/3.0/", "xsi": "http://www.w3.org/2001/XMLSchema-instance"}
XSI_TYPE = "{http://www.w3.org/2001/XMLSchema-instance}type"


DOCX = SAMPLES / "OTC Integration Architecture.docx"
PDF = SAMPLES / "Billing Overview.pdf"


@pytest.fixture
def fake():
    with FakeLLM(sample_responder) as f:
        yield f


def env_for(fake, **extra):
    return {"LLM_BASE_URL": fake.base_url, "LLM_MODEL": "fake-model", **extra}


def run_cli(fake, home, *args, env=None):
    """archimport ARGS --home HOME (default input: the samples folder into "Order-to-Cash")."""
    args = args or (str(SAMPLES), "Order-to-Cash")
    return main([*args, "--home", str(home)], env=env or env_for(fake))


def model_xml(home, slug="order-to-cash"):
    return home / f"{slug}.xml"


def read_run(home, slug="order-to-cash"):
    return json.loads((home / f".{slug}" / "run.json").read_text())


def read_review(home, slug="order-to-cash"):
    with open(home / f"{slug}.review.csv", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def props(node, defs):
    return {defs[p.get("propertyDefinitionRef")]: p.findtext("a:value", namespaces=NS)
            for p in node.findall("a:properties/a:property", NS)}


def test_full_run(fake, tmp_path):
    assert run_cli(fake, tmp_path) == 0
    assert fake.calls == 2

    # model.xml validates against the Open Group exchange-format XSD
    doc = etree.parse(str(model_xml(tmp_path)))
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

    run = read_run(tmp_path)
    assert run["exit_code"] == 0 and run["prompt_version"] == "extract_v1"
    assert run["llm_model"] == "fake-model" and run["model_name"] == "Order-to-Cash"
    assert run["llm_provider"] == "openai-compatible" and run["concurrency"] == 1
    assert run["totals"]["llm_calls"] == 2 and run["totals"]["chunks"] == 2
    assert run["documents_in_model"] == ["Billing Overview.pdf", "OTC Integration Architecture.docx"]
    assert run["totals"]["skipped_pages"] == 1
    pdf = next(f for f in run["files"] if f["file"] == "Billing Overview.pdf")
    assert pdf["skipped_pages"] == ["page 3"]


def test_rerun_is_identical_and_uses_cache(fake, tmp_path):
    assert run_cli(fake, tmp_path) == 0
    first = model_xml(tmp_path).read_bytes()
    calls = fake.calls
    assert run_cli(fake, tmp_path) == 0
    assert fake.calls == calls  # no LLM calls
    assert model_xml(tmp_path).read_bytes() == first
    totals = read_run(tmp_path)["totals"]
    assert (totals["llm_calls"], totals["cache_hits"]) == (0, 2)
    assert not list(tmp_path.glob("*.edited-*.xml"))  # our own file is not mistaken for an Archi edit


def test_no_cache_calls_again(fake, tmp_path):
    run_cli(fake, tmp_path)
    run_cli(fake, tmp_path, str(SAMPLES), "Order-to-Cash", "--no-cache")
    assert fake.calls == 4


def test_aliases_from_home_folder(fake, tmp_path):
    (tmp_path / "aliases.csv").write_text("Order Svc,Order Service\n")
    assert run_cli(fake, tmp_path) == 0
    doc = etree.parse(str(model_xml(tmp_path)))
    names = [e.findtext("a:name", namespaces=NS) for e in doc.findall("a:elements/a:element", NS)]
    assert "Order Svc" in names and "Order Service" not in names  # merged; first name kept


# ---------------------------------------------------------------- incremental imports


def test_imports_build_on_the_same_model(fake, tmp_path):
    assert run_cli(fake, tmp_path, str(DOCX), "Order-to-Cash") == 0
    first = etree.parse(str(model_xml(tmp_path)))
    first_ids = {e.get("identifier") for e in first.findall("a:elements/a:element", NS)}

    assert run_cli(fake, tmp_path, str(PDF), "order to cash") == 0  # same model: names fold to the same slug
    doc = etree.parse(str(model_xml(tmp_path)))
    etree.XMLSchema(etree.parse(str(XSD))).assertValid(doc)
    assert doc.getroot().findtext("a:name", namespaces=NS) == "Order-to-Cash"  # first-given display name kept
    ids = {e.get("identifier") for e in doc.findall("a:elements/a:element", NS)}
    assert first_ids < ids  # everything from the first import is still there, plus more

    defs = {d.get("identifier"): d.findtext("a:name", namespaces=NS)
            for d in doc.findall("a:propertyDefinitions/a:propertyDefinition", NS)}
    billing = next(e for e in doc.findall("a:elements/a:element", NS)
                   if e.findtext("a:name", namespaces=NS) == "billing-service")
    assert props(billing, defs)["source"].count(";") == 1  # merged across the two documents
    assert {r["file"] for r in read_review(tmp_path)} == {DOCX.name, PDF.name}


def test_import_order_does_not_change_the_model(fake, tmp_path):
    outputs = []
    for order in ([DOCX, PDF], [PDF, DOCX]):
        home = tmp_path / "-".join(p.suffix for p in order)
        for doc in order:
            assert run_cli(fake, home, str(doc), "M") == 0
        outputs.append(model_xml(home, "m").read_bytes())
    assert run_cli(fake, tmp_path / "both", str(SAMPLES), "M") == 0
    outputs.append(model_xml(tmp_path / "both", "m").read_bytes())
    assert outputs[0] == outputs[1] == outputs[2]


def test_reimport_replaces_that_documents_contribution(fake, tmp_path):
    assert run_cli(fake, tmp_path) == 0
    names = lambda: {e.findtext("a:name", namespaces=NS)
                     for e in etree.parse(str(model_xml(tmp_path))).findall("a:elements/a:element", NS)}
    assert "Order Platform Team" in names()

    # A new version of the docx that no longer mentions the owning team
    from docx import Document
    newer = tmp_path / "in" / DOCX.name
    newer.parent.mkdir()
    d = Document()
    d.add_heading("3 Application Architecture", level=1)
    d.add_heading("3.2 Events", level=2)
    d.add_paragraph("The Order Service publishes OrderPlaced events to the Billing Service over Kafka.")
    d.save(newer)

    reply = {"elements": [e for e in DOCX_REPLY["elements"] if e["name"] in ("Order Service", "Billing Service")],
             "relationships": [DOCX_REPLY["relationships"][0]]}

    def responder(body):
        if "OrderPlaced" in body["messages"][-1]["content"]:
            return completion(json.dumps(reply))
        return sample_responder(body)

    with FakeLLM(responder) as newer_fake:
        assert run_cli(newer_fake, tmp_path, str(newer), "Order-to-Cash") == 0
    assert "Order Platform Team" not in names()  # only the old docx supported it
    assert {"Order Service", "billing-service", "Invoice Customer"} <= names()  # pdf content untouched
    assert read_run(tmp_path)["documents_in_model"] == [PDF.name, DOCX.name]


def test_failed_reimport_keeps_the_previous_import(fake, tmp_path):
    assert run_cli(fake, tmp_path) == 0
    before = model_xml(tmp_path).read_bytes()
    with FakeLLM(lambda body: completion("I cannot do that.")) as broken:
        assert run_cli(broken, tmp_path, str(DOCX), "Order-to-Cash", "--no-cache") == 3
    assert model_xml(tmp_path).read_bytes() == before
    rec = read_run(tmp_path)["files"][0]
    assert rec["status"] == "failed" and rec["kept_previous_import"]


def test_name_defaults(fake, tmp_path):
    assert run_cli(fake, tmp_path, str(DOCX)) == 0  # no models yet: "Architecture"
    assert model_xml(tmp_path, "architecture").exists()
    assert run_cli(fake, tmp_path, str(PDF)) == 0  # the only model
    assert read_run(tmp_path, "architecture")["documents_in_model"] == [PDF.name, DOCX.name]
    assert run_cli(fake, tmp_path, str(PDF), "Other") == 0
    assert run_cli(fake, tmp_path, str(PDF)) == 1  # two models: must name one


def test_home_from_environment(fake, tmp_path):
    env = env_for(fake, ARCHIMPORT_HOME=str(tmp_path / "models"))
    assert main([str(DOCX), "X"], env=env) == 0
    assert (tmp_path / "models" / "x.xml").exists()


def test_archi_edit_is_backed_up(fake, tmp_path):
    assert run_cli(fake, tmp_path) == 0
    edited = model_xml(tmp_path).read_text(encoding="utf-8").replace("Order-to-Cash", "Edited in Archi")
    model_xml(tmp_path).write_text(edited, encoding="utf-8")
    assert run_cli(fake, tmp_path) == 0
    backups = list(tmp_path.glob("order-to-cash.edited-*.xml"))
    assert len(backups) == 1 and "Edited in Archi" in backups[0].read_text(encoding="utf-8")
    assert "Edited in Archi" not in model_xml(tmp_path).read_text(encoding="utf-8")


def test_truncated_reply_is_retried_in_smaller_parts(tmp_path):
    """A cut-off reply splits the document; the retry must never resend an identical request."""
    from docx import Document

    doc_path = tmp_path / "in" / "big.docx"
    doc_path.parent.mkdir()
    d = Document()
    for i in range(6):
        d.add_heading(f"{i + 1} Section", level=1)
        d.add_paragraph(f"Section {i + 1} describes the Order Service in detail. " * 8)
    d.save(doc_path)

    seen = []

    def responder(body):
        seen.append(body["messages"][-1]["content"])
        if len(seen) == 1:  # the whole document at once: cut off at the output limit
            return 200, json.dumps({"choices": [{"message": {"content": '{"elements": ['},
                                                 "finish_reason": "length"}]})
        return completion('{"elements": [], "relationships": []}')

    with FakeLLM(responder) as f:  # default CHUNK_CHARS (12000) is far larger than the document
        assert main([str(doc_path), "T", "--home", str(tmp_path / "home")], env=env_for(f)) == 0
    assert len(seen) >= 3
    assert seen[0] not in seen[1:]  # no identical (paid-for-twice) retry
    assert max(map(len, seen[1:])) < len(seen[0])
    assert read_run(tmp_path / "home", "t")["files"][0]["chunks"] >= 2


# ---------------------------------------------------------------- failures


def test_failing_document_does_not_stop_the_others(fake, tmp_path):
    docs = tmp_path / "docs"
    shutil.copytree(SAMPLES, docs)
    (docs / "broken.docx").write_bytes(b"not a word file")
    assert run_cli(fake, tmp_path / "home", str(docs), "M") == 2
    run = read_run(tmp_path / "home", "m")
    statuses = {f["file"]: f["status"] for f in run["files"]}
    assert statuses == {"Billing Overview.pdf": "ok", "OTC Integration Architecture.docx": "ok", "broken.docx": "failed"}
    assert model_xml(tmp_path / "home", "m").exists()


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
    assert read_run(tmp_path)["failed_chunks"][0]["error"].startswith("invalid reply after retry")


def test_nothing_processed_exits_3(tmp_path):
    with FakeLLM(sequence((200, json.dumps({"choices": []})))) as fake:
        assert run_cli(fake, tmp_path) == 3
    assert (tmp_path / ".order-to-cash" / "run.json").exists()


def test_unreachable_server_stops_sending(tmp_path, monkeypatch):
    monkeypatch.setattr("archimport.__main__.MAX_UNREACHABLE", 1)
    env = {"LLM_BASE_URL": "http://127.0.0.1:9/v1", "LLM_MODEL": "m", "LLM_TIMEOUT_S": "2"}
    assert main([str(SAMPLES), "M", "--home", str(tmp_path)], env=env) == 3
    assert read_run(tmp_path, "m")["failed_chunks"][1]["error"] == "not sent: LLM endpoint unreachable"


def test_dry_run_needs_no_llm_and_makes_no_calls(tmp_path, capsys):
    assert main([str(SAMPLES), "--home", str(tmp_path / "home"), "--dry-run"], env={}) == 0
    out = capsys.readouterr().out
    assert "Billing Overview.pdf: 3 blocks, 1 chunks" in out
    assert "skipped page 3" in out
    assert "architecture.xml" in out
    assert not (tmp_path / "home").exists()


def test_api_key_not_written(fake, tmp_path):
    main([str(SAMPLES), "M", "--home", str(tmp_path)], env=env_for(fake, LLM_API_KEY="s3cret-token"))
    for f in tmp_path.rglob("*"):
        if f.is_file():
            assert b"s3cret-token" not in f.read_bytes(), f


def test_local_server_model_is_discovered(fake, tmp_path):
    env = {"LLM_BASE_URL": fake.base_url}
    assert main([str(DOCX), "M", "--home", str(tmp_path)], env=env) == 0
    assert read_run(tmp_path, "m")["llm_model"] == "fake-model"
    fake.models = ["a", "b"]
    assert main([str(DOCX), "M", "--home", str(tmp_path)], env=env) == 1


# ---------------------------------------------------------------- hosted providers and concurrency


def test_anthropic_provider_full_run(fake, tmp_path):
    env = {"LLM_PROVIDER": "anthropic", "LLM_BASE_URL": fake.base_url, "ANTHROPIC_API_KEY": "sk-ant-s3cret"}
    assert main([str(SAMPLES), "M", "--home", str(tmp_path)], env=env) == 0
    assert fake.paths == ["/v1/messages", "/v1/messages"]
    assert all(r["stream"] for r in fake.requests)
    etree.XMLSchema(etree.parse(str(XSD))).assertValid(etree.parse(str(model_xml(tmp_path, "m"))))
    run = read_run(tmp_path, "m")
    assert (run["llm_provider"], run["llm_model"]) == ("anthropic", "claude-sonnet-5-5")
    assert (run["chunk_chars"], run["concurrency"]) == (600_000, 4)
    assert run["totals"]["chunks"] == 2 and run["totals"]["fallback_replies"] == 0
    for f in tmp_path.rglob("*"):
        if f.is_file():
            assert b"sk-ant-s3cret" not in f.read_bytes(), f


def test_openai_provider_streams(fake, tmp_path):
    env = {"LLM_PROVIDER": "openai", "LLM_BASE_URL": fake.base_url, "OPENAI_API_KEY": "sk-oa"}
    assert main([str(SAMPLES), "M", "--home", str(tmp_path)], env=env) == 0
    assert all(r["stream"] and r["model"] == "gpt-6.1-sol" for r in fake.requests)
    assert read_run(tmp_path, "m")["totals"]["elements"] > 0


def _many_docs(root):
    """Four copies of each sample (8 chunks; copies share cache keys, so writes collide)."""
    for i in range(4):
        shutil.copytree(SAMPLES, root / f"set{i}")
    return root


def test_concurrency_gives_identical_output(fake, tmp_path):
    docs = _many_docs(tmp_path / "docs")
    outputs = []
    for n in ("1", "4"):
        home = tmp_path / f"home{n}"
        assert main([str(docs), "M", "--home", str(home)], env=env_for(fake, LLM_CONCURRENCY=n)) == 0
        outputs.append((model_xml(home, "m").read_bytes(), (home / "m.review.csv").read_bytes()))
        totals = read_run(home, "m")["totals"]
        assert totals["chunks"] == 8 and totals["llm_calls"] + totals["cache_hits"] == 8
        assert not list((home / ".m" / "cache").glob("*.tmp"))
    assert outputs[0] == outputs[1]


def test_unreachable_server_stops_sending_with_concurrency(tmp_path, monkeypatch):
    monkeypatch.setattr("archimport.__main__.MAX_UNREACHABLE", 1)
    docs = _many_docs(tmp_path / "docs")
    env = {"LLM_BASE_URL": "http://127.0.0.1:9/v1", "LLM_MODEL": "m", "LLM_TIMEOUT_S": "2", "LLM_CONCURRENCY": "2"}
    assert main([str(docs), "M", "--home", str(tmp_path / "home")], env=env) == 3
    errors = [f["error"] for f in read_run(tmp_path / "home", "m")["failed_chunks"]]
    assert len(errors) == 8
    assert errors.count("not sent: LLM endpoint unreachable") >= 5


# ---------------------------------------------------------------- entry points


@pytest.mark.parametrize("command", [
    ["-m", "archimport"],  # python -m archimport
    ["archimport"],        # python archimport (the folder, from the repo root)
])
def test_entry_points_run(command, tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parent.parent
    result = subprocess.run([sys.executable, *command, str(PDF), "Demo", "--home", str(tmp_path), "--dry-run"],
                            cwd=repo, capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"}, timeout=60)
    assert result.returncode == 0, result.stderr
    assert "model: Demo" in result.stdout and "Billing Overview.pdf: 3 blocks, 1 chunks" in result.stdout


# ---------------------------------------------------------------- review fixes (shipped with the incremental model)


def test_failed_reimport_failures_are_in_the_review(fake, tmp_path):
    """E10: a re-import that failed (old version kept) must still show its failure in the review CSV."""
    assert run_cli(fake, tmp_path) == 0
    with FakeLLM(lambda body: completion("I cannot do that.")) as broken:
        run_cli(broken, tmp_path, str(DOCX), "Order-to-Cash", "--no-cache")
    failed = [r for r in read_review(tmp_path) if r["status"] == "chunk_failed"]
    assert [r["file"] for r in failed] == [DOCX.name]


def test_same_name_different_document_warns(fake, tmp_path, caplog):
    other = tmp_path / "elsewhere" / DOCX.name
    other.parent.mkdir()
    from docx import Document
    d = Document()
    d.add_paragraph("A completely different design document.")
    d.save(other)
    assert run_cli(fake, tmp_path, str(DOCX), "M") == 0
    caplog.clear()
    assert run_cli(fake, tmp_path, str(other), "M") == 0
    assert "replaces the different document of the same name" in caplog.text
    assert str(DOCX.resolve()) in caplog.text  # names the document it replaces


def test_failed_reimport_under_the_same_name_does_not_claim_to_replace(fake, tmp_path, caplog):
    from docx import Document

    other = tmp_path / "elsewhere" / DOCX.name
    other.parent.mkdir()
    d = Document()
    d.add_paragraph("A completely different design document.")
    d.save(other)
    assert run_cli(fake, tmp_path, str(DOCX), "M") == 0
    caplog.clear()
    with FakeLLM(lambda body: completion("I cannot do that.")) as broken:
        assert run_cli(broken, tmp_path, str(other), "M") == 3
    assert "replaces the different document" not in caplog.text
    assert "keeping the previous import" in caplog.text
