"""python-docx -> text blocks with heading-path / table locations."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from .load_pdf import table_rows_to_text
from .records import Block, LoadedDoc, LoadError

PREAMBLE = "(preamble)"
_HEADING = re.compile(r"^heading\s+(\d)$", re.IGNORECASE)


def heading_level(paragraph) -> int | None:
    """Return the heading level (1-9) of a paragraph, or None if it isn't a heading."""
    style = paragraph.style
    while style is not None:  # custom styles based on "Heading N" count as headings
        m = _HEADING.match((style.name or "").strip())
        if m:
            return int(m.group(1))
        style = style.base_style
    return None


def _table_rows(table) -> list[list[str]]:
    rows = []
    for row in table.rows:
        cells, seen = [], set()
        for cell in row.cells:  # merged cells repeat; keep each underlying cell once
            if id(cell._tc) in seen:
                continue
            seen.add(id(cell._tc))
            cells.append(cell.text)
        rows.append(cells)
    return rows


def load_docx(path: str | Path, name: str | None = None) -> LoadedDoc:
    import docx  # python-docx

    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError as e:
        raise LoadError(f"cannot read file: {e}") from e
    try:
        document = docx.Document(str(path))
    except Exception as e:  # zipfile.BadZipFile, KeyError, lxml errors, ...
        raise LoadError(f"cannot parse Word document: {type(e).__name__}: {e}") from e

    blocks: list[Block] = []
    stack: list[tuple[int, str]] = []  # (level, heading text)
    pending: list[str] = []
    table_no = 0

    def path_str() -> str:
        return " > ".join(text for _, text in stack) or PREAMBLE

    def flush() -> None:
        if pending:
            blocks.append(Block("\n".join(pending), path_str(), "text"))
            pending.clear()

    for item in document.iter_inner_content():
        if item.__class__.__name__ == "Table":
            flush()
            rendered = table_rows_to_text(_table_rows(item))
            if rendered:
                table_no += 1
                context = f"(table under: {path_str()})\n" if stack else ""
                blocks.append(Block(context + rendered, f"table {table_no}", "table"))
            continue

        text = item.text.strip()
        if not text:
            continue
        level = heading_level(item)
        if level is None:
            pending.append(text)
            continue
        flush()
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, re.sub(r"\s+", " ", text)))
    flush()

    return LoadedDoc(
        path=str(path),
        name=name or path.name,
        sha=hashlib.sha256(data).hexdigest(),
        blocks=blocks,
    )
