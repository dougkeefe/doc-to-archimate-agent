"""Regenerate the synthetic sample documents in tests/samples/.

    python tests/make_fixtures.py

The PDF is written by hand (no extra dependency) so it is a genuine text PDF: page 1 has
text, page 2 has a ruled table, and page 3 is blank to exercise the skipped-page path.
Real, approved documents can be added to tests/samples/ alongside these.
"""

from __future__ import annotations

from pathlib import Path

SAMPLES = Path(__file__).parent / "samples"

DOCX_NAME = "OTC Integration Architecture.docx"
PDF_NAME = "Billing Overview.pdf"


def make_docx(path: Path) -> None:
    import docx

    d = docx.Document()
    d.core_properties.author = "archimport tests"
    d.add_paragraph("OTC Integration Architecture", style="Title")
    d.add_paragraph("This document describes the order-to-cash integration.")
    d.add_heading("1 Introduction", level=1)
    d.add_paragraph("The order-to-cash platform handles order capture and billing.")
    d.add_heading("3 Application Architecture", level=1)
    d.add_paragraph("Applications are owned by product teams.")
    d.add_heading("3.2 Events", level=2)
    d.add_paragraph("The Order Service publishes OrderPlaced events to the Billing Service over Kafka.")
    d.add_paragraph("The Order Service is owned by the “Order Platform Team”.")
    table = d.add_table(rows=3, cols=2)
    for r, (a, b) in enumerate([("Component", "Owner"), ("Order Service", "Order Platform Team"), ("Billing Service", "Finance IT")]):
        table.cell(r, 0).text = a
        table.cell(r, 1).text = b
    d.add_heading("4 Technology Architecture", level=1)
    d.add_paragraph("All services run in the primary data centre.")
    d.save(str(path))


def _pdf_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _text_ops(lines: list[str], x: float, y: float, size: float = 11, leading: float = 15) -> str:
    ops = [f"BT /F1 {size} Tf {leading} TL {x} {y} Td"]
    for i, line in enumerate(lines):
        ops.append(("" if i == 0 else "T* ") + f"({_pdf_escape(line)}) Tj")
    ops.append("ET")
    return "\n".join(ops)


def _table_ops(rows: list[list[str]], x0: float, y_top: float, col_w: float = 180, row_h: float = 22) -> str:
    ops = ["0.5 w"]
    for r, row in enumerate(rows):
        y = y_top - (r + 1) * row_h
        for c, cell in enumerate(row):
            x = x0 + c * col_w
            ops.append(f"{x} {y} {col_w} {row_h} re S")
            ops.append(_text_ops([cell], x + 6, y + 7, size=10))
    return "\n".join(ops)


def write_pdf(path: Path, page_streams: list[str]) -> None:
    """Write a minimal PDF 1.4 file with one Helvetica font and the given content streams."""
    objects: list[bytes] = []

    def add(body: str | bytes) -> int:
        objects.append(body.encode("latin-1") if isinstance(body, str) else body)
        return len(objects)

    catalog = add("")  # placeholders, filled below
    pages = add("")
    font = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    page_ids = []
    for stream in page_streams:
        data = stream.encode("latin-1")
        content = add(b"<< /Length %d >>\nstream\n" % len(data) + data + b"\nendstream")
        page_ids.append(
            add(
                f"<< /Type /Page /Parent {pages} 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 {font} 0 R >> >> /Contents {content} 0 R >>"
            )
        )
    objects[catalog - 1] = f"<< /Type /Catalog /Pages {pages} 0 R >>".encode()
    kids = " ".join(f"{p} 0 R" for p in page_ids)
    objects[pages - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode()

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root {catalog} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(bytes(out))


def make_pdf(path: Path) -> None:
    page1 = _text_ops(
        [
            "Billing Overview",
            "",
            "Billing Service serves the Invoice Customer business process.",
            "Billing Service runs on the Billing Cluster node.",
            "Invoices are produced nightly.",
        ],
        72,
        720,
    )
    page2 = _text_ops(["Hosting"], 72, 720) + "\n" + _table_ops(
        [["System", "Hosted on"], ["Billing Service", "Billing Cluster"], ["Order Service", "Order Cluster"]],
        72,
        690,
    )
    write_pdf(path, [page1, page2, ""])


def main() -> None:
    SAMPLES.mkdir(parents=True, exist_ok=True)
    make_docx(SAMPLES / DOCX_NAME)
    make_pdf(SAMPLES / PDF_NAME)
    print(f"wrote {SAMPLES / DOCX_NAME}\nwrote {SAMPLES / PDF_NAME}")


if __name__ == "__main__":
    main()
