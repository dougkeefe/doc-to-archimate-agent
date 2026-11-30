"""pdfplumber -> text blocks with page / table locations."""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path

from .records import Block, LoadedDoc, LoadError

log = logging.getLogger(__name__)


def _clean_cell(cell) -> str:
    return re.sub(r"\s+", " ", cell or "").strip()


def table_rows_to_text(rows) -> str:
    """Render table rows as pipe-separated lines, dropping fully empty rows."""
    lines = []
    for row in rows:
        cells = [_clean_cell(c) for c in row]
        if any(cells):
            lines.append(" | ".join(cells))
    return "\n".join(lines)


def _outside(bboxes):
    def keep(obj) -> bool:
        if obj.get("object_type") != "char":
            return True
        h_mid = (obj["x0"] + obj["x1"]) / 2
        v_mid = (obj["top"] + obj["bottom"]) / 2
        return not any(x0 <= h_mid < x1 and top <= v_mid < bottom for x0, top, x1, bottom in bboxes)

    return keep


def load_pdf(path: str | Path, name: str | None = None) -> LoadedDoc:
    import pdfplumber  # imported lazily so --help and config errors don't need it

    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError as e:
        raise LoadError(f"cannot read file: {e}") from e

    blocks: list[Block] = []
    skipped: list[str] = []
    table_no = 0
    try:
        with pdfplumber.open(path) as pdf:
            for page_no, page in enumerate(pdf.pages, start=1):
                tables = page.find_tables()
                bboxes = [t.bbox for t in tables]
                text = (page.filter(_outside(bboxes)) if bboxes else page).extract_text() or ""
                text = text.strip()
                if text:
                    blocks.append(Block(text, f"page {page_no}", "text"))
                had_table = False
                for table in tables:
                    rendered = table_rows_to_text(table.extract())
                    if rendered:
                        table_no += 1
                        had_table = True
                        blocks.append(Block(rendered, f"page {page_no}, table {table_no}", "table"))
                if not text and not had_table:
                    skipped.append(f"page {page_no}")
                    log.warning("%s: page %d has no extractable text (likely a scan); skipped", path.name, page_no)
    except LoadError:
        raise
    except Exception as e:  # pdfplumber/pdfminer raise many exception types
        raise LoadError(f"cannot parse PDF: {type(e).__name__}: {e}") from e

    return LoadedDoc(
        path=str(path),
        name=name or path.name,
        sha=hashlib.sha256(data).hexdigest(),
        blocks=blocks,
        skipped_pages=skipped,
    )
