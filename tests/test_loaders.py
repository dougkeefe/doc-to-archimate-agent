import pytest

from archimport.load_docx import PREAMBLE, load_docx
from archimport.load_pdf import load_pdf, table_rows_to_text
from archimport.records import LoadError
from conftest import SAMPLES

PDF = SAMPLES / "Billing Overview.pdf"
DOCX = SAMPLES / "OTC Integration Architecture.docx"


def test_pdf_pages_tables_and_skipped_page():
    doc = load_pdf(PDF)
    locs = [b.location for b in doc.blocks]
    assert locs == ["page 1", "page 2", "page 2, table 1"]
    assert "Billing Service serves the Invoice Customer business process." in doc.blocks[0].text
    table = doc.blocks[2]
    assert table.kind == "table"
    assert table.text.splitlines() == ["System | Hosted on", "Billing Service | Billing Cluster", "Order Service | Order Cluster"]
    assert "Billing Cluster" not in doc.blocks[1].text  # table text isn't duplicated in page text
    assert doc.skipped_pages == ["page 3"]
    assert len(doc.sha) == 64


def test_docx_heading_paths_and_tables():
    doc = load_docx(DOCX)
    locs = [b.location for b in doc.blocks]
    assert locs == [
        PREAMBLE,
        "1 Introduction",
        "3 Application Architecture",
        "3 Application Architecture > 3.2 Events",
        "table 1",
        "4 Technology Architecture",
    ]
    events = doc.blocks[3]
    assert "publishes OrderPlaced events" in events.text and "owned by" in events.text
    table = doc.blocks[4]
    assert table.kind == "table"
    assert "Order Service | Order Platform Team" in table.text.splitlines()
    assert "3.2 Events" in table.text  # heading context is kept in the table text


def test_table_rows_to_text_cleans_cells():
    assert table_rows_to_text([["a\nb", None], [None, None], ["c", " d "]]) == "a b | \nc | d"


def test_corrupt_files_raise_load_error(tmp_path):
    bad_docx = tmp_path / "bad.docx"
    bad_docx.write_bytes(b"not a zip")
    bad_pdf = tmp_path / "bad.pdf"
    bad_pdf.write_bytes(b"not a pdf")
    with pytest.raises(LoadError):
        load_docx(bad_docx)
    with pytest.raises(LoadError):
        load_pdf(bad_pdf)
