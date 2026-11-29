import csv
import json

from archimport.records import CHUNK_FAILED, DOWNGRADED, REMOVED, ChunkFailure, Claim, Provenance
from archimport.write_review import REVIEW_COLUMNS, claim_row, failure_row, write_review_csv, write_run_json


def claim(kind="element", **overrides):
    values = dict(kind=kind, type="ApplicationComponent", name="Order Service", documentation="",
                  properties={}, confidence=0.876,
                  prov=Provenance(file="a.docx", location="3.2 Events", excerpt='He said "hi", then left.\nNext',
                                  basis="extracted", rationale=None))
    values.update(overrides)
    return Claim(**values)


def read(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_element_row():
    c = claim(status=DOWNGRADED, reasons=["excerpt_not_found", "location_corrected"], model_id="id-1",
              source_name="ignored for elements")
    row = claim_row(c)
    assert list(row) == list(REVIEW_COLUMNS)
    assert row["status"] == "downgraded"
    assert row["reason"] == "excerpt_not_found;location_corrected"
    assert row["confidence"] == "0.88"
    assert row["source_name"] == "" and row["target_name"] == ""
    assert (row["file"], row["location"], row["model_id"]) == ("a.docx", "3.2 Events", "id-1")


def test_relationship_row_has_endpoint_names():
    row = claim_row(claim(kind="relationship", type="Flow", name="", source_name="A", target_name="B"))
    assert (row["kind"], row["source_name"], row["target_name"]) == ("relationship", "A", "B")


def test_failure_row():
    row = failure_row(ChunkFailure("b.pdf", 3, ("page 4", "page 4, table 2"), "invalid reply after retry"))
    assert list(row) == list(REVIEW_COLUMNS)
    assert row["status"] == CHUNK_FAILED and row["kind"] == "chunk" and row["name"] == "chunk 3"
    assert row["location"] == "page 4; page 4, table 2"
    assert row["reason"] == "invalid reply after retry"
    assert row["model_id"] == "" and row["excerpt"] == ""


def test_csv_round_trips_quotes_commas_newlines_and_unicode(tmp_path):
    path = tmp_path / "review.csv"
    kept = claim(name="Café, “Billing” 🚀", model_id="id-1")
    removed = claim(status=REMOVED, reasons=["type_not_allowed"], type="Microservice")
    failure = ChunkFailure("b.pdf", 0, ("page 1",), "boom")
    write_review_csv([kept, removed], [failure], path)
    rows = read(path)
    assert [r["status"] for r in rows] == ["chunk_failed", "kept", "removed"]  # failures first, then in order
    assert rows[1]["name"] == "Café, “Billing” 🚀"
    assert rows[1]["excerpt"] == 'He said "hi", then left.\nNext'
    assert rows[2]["reason"] == "type_not_allowed" and rows[2]["model_id"] == ""


def test_empty_review_has_header_only(tmp_path):
    path = tmp_path / "review.csv"
    write_review_csv([], [], path)
    assert path.read_text(encoding="utf-8").strip() == ",".join(REVIEW_COLUMNS)


def test_run_json(tmp_path):
    path = tmp_path / "run.json"
    run = {"model_name": "Café model", "totals": {"chunks": 2}, "files": [{"file": "a.docx", "skipped_pages": []}]}
    write_run_json(run, path)
    text = path.read_text(encoding="utf-8")
    assert json.loads(text) == run
    assert "Café" in text and text.endswith("\n")
