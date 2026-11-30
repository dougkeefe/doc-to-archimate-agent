"""Model location, name resolution, the claims ledger, and Archi-edit detection."""

import pytest

from archimport import store
from archimport.config import ConfigError
from archimport.records import ChunkFailure, Claim, Provenance


@pytest.mark.parametrize("name,slug", [("Order-to-Cash", "order-to-cash"), ("  Order to Cash (v2) ", "order-to-cash-v2"),
                                       ("Payments_2026", "payments-2026"), ("Été Ops", "été-ops"), ("--", "")])
def test_slugify(name, slug):
    assert store.slugify(name) == slug


def _make_model(home, slug):
    (home / f".{slug}").mkdir(parents=True)
    (home / f".{slug}" / "ledger.json").write_text("{}")


def test_resolve_model(tmp_path):
    assert store.resolve_model(tmp_path / "none", None).slug == "architecture"  # home doesn't exist yet
    assert store.resolve_model(tmp_path, "My Model").xml == tmp_path / "my-model.xml"
    _make_model(tmp_path, "order-to-cash")
    assert store.resolve_model(tmp_path, None).slug == "order-to-cash"
    _make_model(tmp_path, "billing")
    with pytest.raises(ConfigError, match="billing, order-to-cash"):
        store.resolve_model(tmp_path, None)
    with pytest.raises(ConfigError, match="no letters or digits"):
        store.resolve_model(tmp_path, "---")
    assert store.resolve_model(tmp_path, "order to cash").slug == "order-to-cash"


def test_paths(tmp_path):
    p = store.ModelPaths("m", tmp_path)
    assert (p.xml.name, p.review.name, p.ledger, p.run_json, p.cache_dir) == (
        "m.xml", "m.review.csv", tmp_path / ".m" / "ledger.json", tmp_path / ".m" / "run.json", tmp_path / ".m" / "cache")


def _claim(**kw):
    prov = Provenance("a.docx", "1 Intro", "Order Service exists", "extracted", None)
    return Claim(kind="element", type="ApplicationComponent", name="Order Service", documentation="",
                 properties={"owner": "Team"}, prov=prov, confidence=0.9, ref="e1", **kw)


def test_ledger_round_trip(tmp_path):
    paths = store.ModelPaths("m", tmp_path)
    ledger = store.load_ledger(paths, "M")
    assert ledger == store.new_ledger("M")
    rel = Claim(kind="relationship", type="Flow", name="", documentation="", properties={},
                prov=Provenance("a.docx", "1 Intro", "x", "inferred", "because"), confidence=0.5,
                source_ref="e1", target_ref="e1", reasons=["excerpt_not_found"], status="downgraded")
    groups = [([_claim()], [rel])]
    failures = [ChunkFailure("a.docx", 1, ("2 Body",), "boom")]
    ledger["documents"]["a.docx"] = store.document_entry("sha", groups, [_claim(status="removed")], failures, ["page 3"], "t")
    store.save_ledger(paths, ledger)

    loaded = store.load_ledger(paths, "ignored")
    assert loaded["model_name"] == "M"
    entry = loaded["documents"]["a.docx"]
    assert store.entry_groups(entry) == groups
    assert store.entry_removed(entry)[0].status == "removed"
    assert store.entry_failures(entry) == failures
    assert entry["skipped_pages"] == ["page 3"]
    assert not list(paths.state_dir.glob("*.tmp"))


def test_snapshot_is_independent_of_later_merging():
    groups = [([_claim()], [])]
    snap = store.snapshot(groups)
    groups[0][0][0].reasons.append("property_conflict:owner")
    groups[0][0][0].model_id = "id-x"
    assert snap[0][0][0].reasons == [] and snap[0][0][0].model_id == ""


def test_unreadable_ledger_stops_the_run(tmp_path):
    paths = store.ModelPaths("m", tmp_path)
    paths.state_dir.mkdir()
    paths.ledger.write_text("{not json")
    with pytest.raises(ConfigError, match="cannot read"):
        store.load_ledger(paths, "M")
    paths.ledger.write_text('{"version": 99, "documents": {}}')
    with pytest.raises(ConfigError, match="version 1"):
        store.load_ledger(paths, "M")


def test_guard_external_edit(tmp_path, caplog):
    paths = store.ModelPaths("m", tmp_path)
    ledger = store.new_ledger("M")
    assert store.guard_external_edit(paths, ledger) is None  # no model file yet

    paths.xml.write_text("<model/>")
    ledger["model_sha"] = store.file_sha(paths.xml)
    assert store.guard_external_edit(paths, ledger) is None  # unchanged since we wrote it

    paths.xml.write_text("<model>edited</model>")
    backup = store.guard_external_edit(paths, ledger)
    assert backup and backup.read_text() == "<model>edited</model>"
    assert "not merged back" in caplog.text


def test_model_file_without_ledger_is_backed_up(tmp_path):
    paths = store.ModelPaths("m", tmp_path)
    paths.xml.write_text("<model>someone else's</model>")
    assert store.guard_external_edit(paths, store.new_ledger("M")) is not None
