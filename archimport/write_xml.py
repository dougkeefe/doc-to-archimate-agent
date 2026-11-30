"""Open Group ArchiMate exchange-format XML via xml.etree (elements and relationships, no views)."""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from .records import Element, Model, Relationship

NS = "http://www.opengroup.org/xsd/archimate/3.0/"
XSI = "http://www.w3.org/2001/XMLSchema-instance"
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
SCHEMA_LOCATION = f"{NS} http://www.opengroup.org/xsd/archimate/3.1/archimate3_Model.xsd"

ET.register_namespace("", NS)
ET.register_namespace("xsi", XSI)

# Provenance properties, in the order they are written.
PROVENANCE_PROPS = ("status", "basis", "confidence", "source", "excerpt", "rationale")
STATUS = "proposed"

# Characters not allowed in XML 1.0 (control chars other than tab/newline/CR)
_INVALID_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")


def _q(tag: str) -> str:
    return f"{{{NS}}}{tag}"


def _clean(text: str) -> str:
    return _INVALID_XML.sub("", text)


def _lang_child(parent: ET.Element, tag: str, text: str) -> ET.Element:
    child = ET.SubElement(parent, _q(tag), {XML_LANG: "en"})
    child.text = _clean(text)
    return child


def _custom_def_id(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower()[:40] or "prop"
    return f"pd-x-{slug}-{hashlib.sha256(name.encode('utf-8')).hexdigest()[:6]}"


def _custom_name(key: str) -> str:
    """Document-supplied property names must not shadow the provenance properties."""
    return f"{key} (document)" if key.strip().lower() in PROVENANCE_PROPS else key


def _provenance_values(item: Element | Relationship) -> list[tuple[str, str]]:
    values = [
        ("status", STATUS),
        ("basis", item.basis),
        ("confidence", f"{item.confidence:.2f}"),
        ("source", ";".join(item.sources)),
        ("excerpt", item.excerpt),
    ]
    if item.basis == "inferred" and item.rationale:
        values.append(("rationale", item.rationale))
    return values


def _write_concept(parent, item, defs: dict[str, str]) -> None:
    if item.documentation:
        _lang_child(parent, "documentation", item.documentation)
    props = ET.SubElement(parent, _q("properties"))
    pairs = [(f"pd-{k}", v) for k, v in _provenance_values(item)]
    pairs += [(defs[_custom_name(k)], v) for k, v in sorted(item.properties.items())]
    for def_id, value in pairs:
        if not value:
            continue
        prop = ET.SubElement(props, _q("property"), {"propertyDefinitionRef": def_id})
        _lang_child(prop, "value", value)


def build_tree(model: Model, model_name: str) -> ET.ElementTree:
    # Custom (document-supplied) property definitions, deterministic ids
    defs: dict[str, str] = {}
    for item in [*model.elements.values(), *model.relationships.values()]:
        for key in item.properties:
            name = _custom_name(key)
            defs.setdefault(name, _custom_def_id(name))

    root = ET.Element(
        _q("model"),
        {"identifier": "id-model", f"{{{XSI}}}schemaLocation": SCHEMA_LOCATION},
    )
    _lang_child(root, "name", model_name)

    if model.elements:
        elements = ET.SubElement(root, _q("elements"))
        for el in sorted(model.elements.values(), key=lambda e: e.id):
            node = ET.SubElement(elements, _q("element"), {"identifier": el.id, f"{{{XSI}}}type": el.type})
            _lang_child(node, "name", el.name)
            _write_concept(node, el, defs)

    if model.relationships:
        rels = ET.SubElement(root, _q("relationships"))
        for rel in sorted(model.relationships.values(), key=lambda r: r.id):
            node = ET.SubElement(
                rels,
                _q("relationship"),
                {"identifier": rel.id, "source": rel.source_id, "target": rel.target_id, f"{{{XSI}}}type": rel.type},
            )
            if rel.name:
                _lang_child(node, "name", rel.name)
            _write_concept(node, rel, defs)

    pdefs = ET.SubElement(root, _q("propertyDefinitions"))
    for name in PROVENANCE_PROPS:
        pd = ET.SubElement(pdefs, _q("propertyDefinition"), {"identifier": f"pd-{name}", "type": "string"})
        _lang_child(pd, "name", name)
    for name, def_id in sorted(defs.items(), key=lambda kv: kv[1]):
        pd = ET.SubElement(pdefs, _q("propertyDefinition"), {"identifier": def_id, "type": "string"})
        _lang_child(pd, "name", name)

    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    return tree


def write_model_xml(model: Model, path: str | Path, model_name: str) -> None:
    build_tree(model, model_name).write(path, encoding="UTF-8", xml_declaration=True)
