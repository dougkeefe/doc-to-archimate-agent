import csv
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import build_relationships_csv as tool  # noqa: E402

from archimport.validate import load_rules  # noqa: E402

XML = """<?xml version="1.0" encoding="UTF-8"?>
<relationships version="{version}">
    <source concept="ApplicationComponent">
        <target concept="ApplicationComponent" relations="cfo" />
        <target concept="DataObject" relations="ao" />
        <target concept="Junction" relations="fo" />
    </source>
    <source concept="Node">
        <target concept="ApplicationComponent" relations="rv" />
    </source>
    <source concept="WorkPackage">
        <target concept="Node" relations="r" />
    </source>
</relationships>
"""


def write_xml(tmp_path, version="3.2", body=None):
    path = tmp_path / "relationships.xml"
    path.write_text(body or XML.format(version=version), encoding="utf-8")
    return path


def test_build_keeps_allowed_types_and_orders_rows(tmp_path):
    version, rows = tool.build(write_xml(tmp_path))
    assert version == "3.2"
    assert rows == [
        ("ApplicationComponent", "Composition", "ApplicationComponent"),
        ("ApplicationComponent", "Access", "DataObject"),
        ("ApplicationComponent", "Flow", "ApplicationComponent"),
        ("ApplicationComponent", "Association", "ApplicationComponent"),
        ("ApplicationComponent", "Association", "DataObject"),
        ("Node", "Realization", "ApplicationComponent"),
        ("Node", "Serving", "ApplicationComponent"),
    ]  # Junction / WorkPackage are not v1 types; order follows records.ELEMENT/RELATIONSHIP_TYPES


def test_unknown_letter_is_an_error(tmp_path):
    body = '<relationships version="3.2"><source concept="Node"><target concept="Node" relations="cx"/></source></relationships>'
    with pytest.raises(SystemExit, match="unknown relationship letter 'x'"):
        tool.build(write_xml(tmp_path, body=body))


def run_tool(*args):
    return subprocess.run([sys.executable, str(ROOT / "tools" / "build_relationships_csv.py"), *args],
                          capture_output=True, text=True, cwd=ROOT)


def test_cli_writes_csv_readable_by_load_rules(tmp_path):
    out = tmp_path / "relationships.csv"
    result = run_tool(str(write_xml(tmp_path)), "--archi-ref", "abc123", "--out", str(out))
    assert result.returncode == 0, result.stderr
    assert "wrote 7 triples" in result.stdout
    text = out.read_text(encoding="utf-8")
    assert "@ abc123" in text and text.startswith("# ArchiMate 3.2")
    rules = load_rules(out)
    assert ("Node", "Serving", "ApplicationComponent") in rules and len(rules) == 7


def test_cli_warns_on_other_version(tmp_path):
    out = tmp_path / "relationships.csv"
    result = run_tool(str(write_xml(tmp_path, version="3.1")), "--archi-ref", "x", "--out", str(out))
    assert result.returncode == 0
    assert "expected 3.2" in result.stderr


def test_cli_requires_archi_ref(tmp_path):
    result = run_tool(str(write_xml(tmp_path)), "--out", str(tmp_path / "x.csv"))
    assert result.returncode != 0 and "--archi-ref" in result.stderr


def test_committed_csv_is_well_formed():
    path = ROOT / "archimport" / "rules" / "relationships.csv"
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if not line.startswith("#")]
    rows = list(csv.reader(lines))
    assert rows[0] == ["source_type", "relationship", "target_type"]
    body = [tuple(r) for r in rows[1:]]
    assert len(body) == len(set(body))  # no duplicates
    assert re.search(r"relationships\.xml @ [0-9a-f]{7,40}\n", path.read_text(encoding="utf-8"))  # source commit recorded
