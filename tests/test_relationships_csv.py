from archimport.records import ELEMENT_TYPES, RELATIONSHIP_TYPES
from archimport.validate import load_rules


def test_table_uses_only_allowed_types():
    rules = load_rules()
    assert len(rules) > 1000
    assert {r[0] for r in rules} <= set(ELEMENT_TYPES)
    assert {r[2] for r in rules} <= set(ELEMENT_TYPES)
    assert {r[1] for r in rules} <= set(RELATIONSHIP_TYPES)


def test_known_triples():
    rules = load_rules()
    allowed = [
        ("ApplicationComponent", "Serving", "BusinessProcess"),
        ("ApplicationComponent", "Flow", "ApplicationComponent"),
        ("ApplicationComponent", "Access", "DataObject"),
        ("Node", "Realization", "ApplicationComponent"),
        ("BusinessActor", "Assignment", "BusinessRole"),
        ("Requirement", "Influence", "Goal"),
        ("Node", "Composition", "SystemSoftware"),
        ("Artifact", "Realization", "DataObject"),
        ("Stakeholder", "Association", "Driver"),
    ]
    forbidden = [
        ("Node", "Composition", "BusinessActor"),
        ("Node", "Composition", "BusinessProcess"),
        ("DataObject", "Serving", "ApplicationComponent"),
        ("ApplicationComponent", "Specialization", "Node"),
        ("Goal", "Triggering", "BusinessProcess"),
    ]
    for triple in allowed:
        assert triple in rules, triple
    for triple in forbidden:
        assert triple not in rules, triple
