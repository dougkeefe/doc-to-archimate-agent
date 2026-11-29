from lxml import etree

from archimport.records import Element, Model, Relationship
from archimport.write_xml import _custom_def_id, build_tree, write_model_xml
from conftest import XSD

NS = {"a": "http://www.opengroup.org/xsd/archimate/3.0/"}
XSI_TYPE = "{http://www.w3.org/2001/XMLSchema-instance}type"
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"


def element(id_, name, type_="ApplicationComponent", basis="extracted", rationale=None, properties=None,
            documentation="", sources=("a.docx#3.2 Events",)):
    return Element(id=id_, type=type_, name=name, norm=name.lower(), documentation=documentation,
                   properties=dict(properties or {}), basis=basis, confidence=0.876, sources=list(sources),
                   excerpt=f"{name} excerpt", rationale=rationale, claims=[])


def relationship(id_, src, tgt, type_="Flow", name="", properties=None, basis="extracted", rationale=None):
    return Relationship(id=id_, type=type_, source_id=src, target_id=tgt, name=name, documentation="",
                        properties=dict(properties or {}), basis=basis, confidence=0.5, sources=["b.pdf#page 1"],
                        excerpt="rel excerpt", rationale=rationale, claims=[])


def model(*items):
    return Model(elements={i.id: i for i in items if isinstance(i, Element)},
                 relationships={i.id: i for i in items if isinstance(i, Relationship)})


def write(tmp_path, m, name="Test model"):
    path = tmp_path / "model.xml"
    write_model_xml(m, path, name)
    return path, etree.parse(str(path))


def props(node, doc):
    defs = {d.get("identifier"): d.findtext("a:name", namespaces=NS)
            for d in doc.findall("a:propertyDefinitions/a:propertyDefinition", NS)}
    return {defs[p.get("propertyDefinitionRef")]: p.findtext("a:value", namespaces=NS)
            for p in node.findall("a:properties/a:property", NS)}


def validate(doc):
    etree.XMLSchema(etree.parse(str(XSD))).assertValid(doc)


def test_elements_relationships_and_provenance(tmp_path):
    m = model(
        element("id-b", "Billing Service", documentation="Bills customers.",
                sources=("a.docx#3.2 Events", "b.pdf#page 1")),
        element("id-a", "Order Service", type_="Node", basis="inferred", rationale="Because."),
        relationship("id-r", "id-a", "id-b", name="orders"),
    )
    _, doc = write(tmp_path, m, "Order-to-Cash")
    validate(doc)
    root = doc.getroot()
    assert root.get("identifier") == "id-model"
    assert root.findtext("a:name", namespaces=NS) == "Order-to-Cash"

    elements = doc.findall("a:elements/a:element", NS)
    assert [e.get("identifier") for e in elements] == ["id-a", "id-b"]  # sorted by id
    a, b = elements
    assert a.get(XSI_TYPE) == "Node"
    assert b.findtext("a:documentation", namespaces=NS) == "Bills customers."
    assert props(b, doc) == {"status": "proposed", "basis": "extracted", "confidence": "0.88",
                             "source": "a.docx#3.2 Events;b.pdf#page 1", "excerpt": "Billing Service excerpt"}
    assert props(a, doc)["basis"] == "inferred" and props(a, doc)["rationale"] == "Because."

    [rel] = doc.findall("a:relationships/a:relationship", NS)
    assert (rel.get(XSI_TYPE), rel.get("source"), rel.get("target")) == ("Flow", "id-a", "id-b")
    assert rel.findtext("a:name", namespaces=NS) == "orders"
    assert props(rel, doc)["status"] == "proposed"


def test_rationale_only_written_for_inferred(tmp_path):
    _, doc = write(tmp_path, model(element("id-a", "A", basis="extracted", rationale="ignored")))
    [el] = doc.findall("a:elements/a:element", NS)
    assert "rationale" not in props(el, doc)


def test_every_text_node_has_lang(tmp_path):
    m = model(element("id-a", "A", documentation="doc", properties={"owner": "Team"}),
              element("id-b", "B"), relationship("id-r", "id-a", "id-b", name="n"))
    _, doc = write(tmp_path, m)
    ns = NS["a"]
    for tag in ("name", "documentation", "value"):
        for node in doc.iter(f"{{{ns}}}{tag}"):
            assert node.get(XML_LANG) == "en", tag


def test_document_properties_get_their_own_definitions(tmp_path):
    m = model(element("id-a", "A", properties={"owner": "Team A", "status": "live", "Cost centre": "42"}),
              element("id-b", "B"), relationship("id-r", "id-a", "id-b", properties={"protocol": "Kafka"}))
    _, doc = write(tmp_path, m)
    validate(doc)
    names = [d.findtext("a:name", namespaces=NS) for d in doc.findall("a:propertyDefinitions/a:propertyDefinition", NS)]
    assert names[:6] == ["status", "basis", "confidence", "source", "excerpt", "rationale"]
    assert {"owner", "status (document)", "Cost centre", "protocol"} <= set(names)
    assert len(names) == len(set(names))
    a = next(e for e in doc.findall("a:elements/a:element", NS) if e.get("identifier") == "id-a")
    p = props(a, doc)
    assert p["status"] == "proposed" and p["status (document)"] == "live"  # provenance never shadowed
    assert p["Cost centre"] == "42"


def test_custom_definition_ids_are_valid_and_stable():
    first = _custom_def_id("Cost centre / owner")
    assert first == _custom_def_id("Cost centre / owner")
    assert first.startswith("pd-x-cost-centre-owner-")
    assert _custom_def_id("owner") != _custom_def_id("Owner")
    assert _custom_def_id("§§§").startswith("pd-x-prop-")


def test_invalid_xml_characters_are_removed(tmp_path):
    _, doc = write(tmp_path, model(element("id-a", "Bad\x00\x07 name", documentation="tab\tok\x1f")))
    validate(doc)
    [el] = doc.findall("a:elements/a:element", NS)
    assert el.findtext("a:name", namespaces=NS) == "Bad name"
    assert el.findtext("a:documentation", namespaces=NS) == "tab\tok"


def test_unicode_and_markup_characters_round_trip(tmp_path):
    _, doc = write(tmp_path, model(element("id-a", "Café <Order> & “Billing” 🚀")))
    assert doc.find("a:elements/a:element", NS).findtext("a:name", namespaces=NS) == "Café <Order> & “Billing” 🚀"


def test_empty_model_is_valid(tmp_path):
    _, doc = write(tmp_path, model())
    validate(doc)
    assert doc.find("a:elements", NS) is None and doc.find("a:relationships", NS) is None


def test_output_is_byte_identical_for_the_same_model(tmp_path):
    def build():
        return model(element("id-b", "B", properties={"z": "1", "a": "2"}), element("id-a", "A"),
                     relationship("id-r", "id-a", "id-b"))

    first, _ = write(tmp_path, build())
    data = first.read_bytes()
    second = tmp_path / "again.xml"
    write_model_xml(build(), second, "Test model")
    assert second.read_bytes() == data
    assert data.startswith(b"<?xml version='1.0' encoding='UTF-8'?>")


def test_build_tree_does_not_write(tmp_path):
    tree = build_tree(model(element("id-a", "A")), "M")
    assert tree.getroot().tag.endswith("model")
    assert list(tmp_path.iterdir()) == []
