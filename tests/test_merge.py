from archimport.merge import element_id, load_aliases, merge, normalize, relationship_id
from archimport.records import Chunk
from archimport.validate import validate_chunk


def chunk(file, location, text):
    return Chunk(file, file.ljust(64, "0"), 0, ((location, text),))


def element(ref, name, excerpt, location, type_="ApplicationComponent", confidence=0.8, properties=None,
            documentation=""):
    return {"ref": ref, "type": type_, "name": name, "documentation": documentation,
            "properties": properties or {},
            "provenance": {"location": location, "excerpt": excerpt, "basis": "extracted", "rationale": None},
            "confidence": confidence}


def claims(c, elements, relationships=()):
    els, rels, _ = validate_chunk({"elements": elements, "relationships": list(relationships)}, c)
    return els, rels


def test_normalize():
    assert normalize("  Order-Service ") == "order service"
    assert normalize("ORDER   service.") == "order service"
    assert normalize("Ｏrder Service") == "order service"  # NFKC
    assert normalize("Order Service") != normalize("OrderService")


def test_load_aliases(tmp_path):
    path = tmp_path / "aliases.csv"
    path.write_text("alias,canonical\nCustMaster,Customer MDM\n# comment\n\nOrder Svc , Order-Service\n")
    assert load_aliases(path) == {"custmaster": "customer mdm", "order svc": "order service"}


def test_ids_are_deterministic_and_valid():
    eid = element_id("ApplicationComponent", "order service")
    assert eid == element_id("ApplicationComponent", "order service")
    assert eid != element_id("Node", "order service")
    assert eid.startswith("id-") and len(eid) == 15
    assert relationship_id("Flow", "id-a", "id-b") != relationship_id("Flow", "id-b", "id-a")


def test_merge_across_documents_keeps_all_provenance():
    a = chunk("a.docx", "3.2 Events", "Order Service publishes events.")
    b = chunk("b.pdf", "page 4", "The order-service is owned by Team B.")
    model = merge([
        claims(a, [element("e1", "Order Service", "Order Service publishes events.", "3.2 Events",
                           properties={"owner": "Team A"}, documentation="Publishes events.")]),
        claims(b, [element("x", "order-service", "The order-service is owned by Team B.", "page 4",
                           confidence=0.95, properties={"owner": "Team B", "language": "Java"})]),
    ])
    [merged] = model.elements.values()
    assert merged.name == "Order Service"
    assert merged.sources == ["a.docx#3.2 Events", "b.pdf#page 4"]
    assert merged.confidence == 0.95
    assert merged.documentation == "Publishes events."
    assert merged.properties == {"owner": "Team A", "language": "Java"}
    assert merged.excerpt == "Order Service publishes events."
    assert [c.model_id for c in merged.claims] == [merged.id, merged.id]
    assert merged.claims[1].reasons == ["property_conflict:owner"]


def test_same_name_different_type_does_not_merge():
    a = chunk("a.docx", "s", "Billing is a process and a component.")
    model = merge([claims(a, [element("e1", "Billing", "Billing", "s"),
                              element("e2", "Billing", "Billing", "s", type_="BusinessProcess")])])
    assert len(model.elements) == 2


def test_aliases_applied_when_merging():
    a = chunk("a.docx", "s", "CustMaster feeds Customer MDM.")
    model = merge([claims(a, [element("e1", "CustMaster", "CustMaster", "s"),
                              element("e2", "Customer MDM", "Customer MDM", "s")])],
                  aliases={"custmaster": "customer mdm"})
    [merged] = model.elements.values()
    assert merged.name == "CustMaster" and len(merged.claims) == 2


def test_extracted_claim_wins_excerpt_after_downgrade():
    a = chunk("a.docx", "s", "Order Service exists.")
    b = chunk("b.docx", "s", "Order Service is real.")
    model = merge([
        claims(a, [element("e1", "Order Service", "not in the text", "s")]),  # downgraded
        claims(b, [element("e1", "Order Service", "Order Service is real.", "s")]),
    ])
    [merged] = model.elements.values()
    assert merged.basis == "extracted"
    assert merged.excerpt == "Order Service is real." and merged.rationale is None


def test_relationships_merge_on_type_source_target():
    a = chunk("a.docx", "s", "A calls B.")
    b = chunk("b.docx", "s", "A calls B again.")
    rel = {"type": "Flow", "source": "e1", "target": "e2", "name": "calls", "properties": {},
           "provenance": {"location": "s", "excerpt": "A calls B", "basis": "extracted", "rationale": None},
           "confidence": 0.7}
    els = [element("e1", "A", "A", "s"), element("e2", "B", "B", "s")]
    model = merge([claims(a, els, [rel]), claims(b, els, [rel])])
    [merged] = model.relationships.values()
    assert merged.sources == ["a.docx#s", "b.docx#s"] and len(merged.claims) == 2
    assert merged.source_id == element_id("ApplicationComponent", "a")
    assert merged.claims[0].source_name == "A"
