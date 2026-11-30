import pytest

from archimport.merge import merge
from archimport.records import DOWNGRADED, KEPT, REMOVED, Chunk
from archimport.validate import SYSTEM_RATIONALE, is_permitted, load_rules, normalize_text, validate_chunk, validate_model

CHUNK = Chunk("doc.docx", "0" * 64, 0, (
    ("3 Apps > 3.2 Events", "The Order Service publishes “OrderPlaced”   events\nto Billing."),
    ("table 1", "Component | Owner\nOrder Service | Team A"),
))
EXCERPT = 'The Order Service publishes "OrderPlaced" events to Billing.'


def el(ref="e1", type_="ApplicationComponent", name="Order Service", location="3 Apps > 3.2 Events",
       excerpt=EXCERPT, basis="extracted", rationale=None, confidence=0.9):
    return {"ref": ref, "type": type_, "name": name, "properties": {},
            "provenance": {"location": location, "excerpt": excerpt, "basis": basis, "rationale": rationale},
            "confidence": confidence}


def rel(type_="Flow", source="e1", target="e2", **prov):
    item = el(**prov)
    item.update(type=type_, source=source, target=target)
    del item["ref"]
    return item


def run(elements=(), relationships=()):
    return validate_chunk({"elements": list(elements), "relationships": list(relationships)}, CHUNK)


def test_normalize_text_folds_quotes_and_whitespace():
    assert normalize_text("a “b”\n\t c’s") == 'a "b" c\'s'


def test_valid_claim_is_kept_unchanged():
    [claim], _, removed = run([el()])
    assert claim.status == KEPT and claim.reasons == [] and removed == []
    assert claim.prov.basis == "extracted" and claim.confidence == 0.9
    assert claim.prov.file == "doc.docx"


def test_type_not_allowed():
    kept, _, [claim] = run([el(type_="Microservice")])
    assert kept == [] and claim.status == REMOVED and claim.reasons == ["type_not_allowed"]


@pytest.mark.parametrize("field", ["location", "excerpt"])
def test_no_provenance(field):
    _, _, [claim] = run([el(**{field: ""})])
    assert claim.reasons == ["no_provenance"]


def test_missing_provenance_object():
    item = el()
    del item["provenance"]
    _, _, [claim] = run([item])
    assert claim.reasons == ["no_provenance"]


def test_excerpt_not_found_downgrades():
    [claim], _, _ = run([el(excerpt="Order Service is written in Go.", confidence=0.95)])
    assert claim.status == DOWNGRADED and claim.reasons == ["excerpt_not_found"]
    assert claim.prov.basis == "inferred" and claim.confidence == 0.5
    assert claim.prov.rationale == SYSTEM_RATIONALE


def test_excerpt_not_found_keeps_model_rationale():
    [claim], _, _ = run([el(excerpt="nowhere", basis="inferred", rationale="Because.")])
    assert claim.prov.rationale == "Because."


def test_unknown_location_is_corrected_to_block_containing_excerpt():
    [claim], _, _ = run([el(location="Events", excerpt="Order Service | Team A")])
    assert claim.status == KEPT and claim.reasons == ["location_corrected"]
    assert claim.prov.location == "table 1"


def test_unknown_location_without_excerpt_match_uses_first_location():
    [claim], _, _ = run([el(location="nope", excerpt="nowhere")])
    assert claim.prov.location == "3 Apps > 3.2 Events"
    assert claim.reasons == ["excerpt_not_found", "location_corrected"]


def test_location_match_ignores_case_and_spacing():
    [claim], _, _ = run([el(location="3 apps >  3.2 events")])
    assert claim.reasons == [] and claim.prov.location == "3 Apps > 3.2 Events"


def test_inferred_without_rationale_is_removed():
    _, _, [claim] = run([el(basis="inferred")])
    assert claim.reasons == ["no_rationale"]


def test_inferred_with_rationale_is_kept():
    [claim], _, _ = run([el(basis="inferred", rationale="Publishing implies a flow.")])
    assert claim.status == KEPT and claim.prov.basis == "inferred"


@pytest.mark.parametrize("value,expected", [(1.7, 1.0), (-0.2, 0.0)])
def test_confidence_clamped(value, expected):
    [claim], _, _ = run([el(confidence=value)])
    assert claim.confidence == expected and "confidence_clamped" in claim.reasons


def test_long_excerpt_truncated_to_300():
    long_text = "word " * 100
    chunk = Chunk("d.pdf", "0" * 64, 0, (("page 1", long_text),))
    [claim], _, _ = validate_chunk({"elements": [el(location="page 1", excerpt=long_text)]}, chunk)
    assert len(claim.prov.excerpt) <= 300 and claim.status == KEPT
    assert claim.prov.excerpt in long_text  # still verbatim


def test_relationship_endpoints():
    elements = [el("e1"), el("e2", name="Billing")]
    _, [kept], removed = run(elements, [rel(source="e1", target="e2"), rel(source="e1", target="e9")])
    assert (kept.source_ref, kept.target_ref) == ("e1", "e2")
    [dangling] = removed
    assert dangling.reasons == ["dangling_relationship"] and dangling.target_name == "e9"


def test_relationship_to_removed_element_is_dangling():
    elements = [el("e1"), el("e2", type_="Microservice", name="Kafka")]
    _, rels, removed = run(elements, [rel(source="e1", target="e2")])
    assert rels == []
    assert [c.reasons for c in removed] == [["type_not_allowed"], ["dangling_relationship"]]
    assert removed[1].target_name == "Kafka"


def test_relationship_endpoint_by_name_is_resolved():
    _, [kept], _ = run([el("e1"), el("e2", name="Billing")], [rel(source="Order Service", target="billing")])
    assert (kept.source_ref, kept.target_ref) == ("e1", "e2")


def test_relationship_type_not_allowed():
    _, rels, [claim] = run([el("e1"), el("e2", name="B")], [rel(type_="Uses")])
    assert rels == [] and claim.reasons == ["type_not_allowed"]


def test_rules_and_model_level_check():
    rules = load_rules()
    assert is_permitted(rules, "ApplicationComponent", "Serving", "BusinessProcess")
    assert not is_permitted(rules, "Node", "Composition", "BusinessActor")
    assert is_permitted(rules, "Node", "Association", "Goal")  # association always allowed

    elements = [el("e1", type_="Node", name="Cluster"), el("e2", type_="BusinessActor", name="Team")]
    els, rels, _ = run(elements, [rel(type_="Composition"), rel(type_="Association")])
    model = merge([(els, rels)])
    removed = validate_model(model, rules)
    assert [c.reasons for c in removed] == [["relationship_not_permitted"]]
    assert removed[0].status == REMOVED and removed[0].model_id == ""
    assert [r.type for r in model.relationships.values()] == ["Association"]
