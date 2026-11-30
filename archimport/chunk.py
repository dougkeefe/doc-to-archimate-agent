"""Packs blocks into chunks of at most CHUNK_CHARS characters."""

from __future__ import annotations

from .records import Block, Chunk, LoadedDoc, render_parts

_SEPARATORS = ("\n\n", "\n", ". ", " ")


def _split_text(text: str, limit: int) -> list[str]:
    """Split text into pieces of at most ``limit`` chars, preferring natural boundaries."""
    pieces: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = -1
        for sep in _SEPARATORS:
            pos = rest.rfind(sep, 0, limit)
            if pos > limit // 4:  # avoid tiny fragments
                cut = pos + len(sep)
                break
        if cut <= 0:
            cut = limit
        pieces.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        pieces.append(rest)
    return [p for p in pieces if p]


def _header_len(location: str) -> int:
    return len(f"[{location}]\n")


def _pieces(block: Block, max_chars: int) -> list[tuple[str, str]]:
    room = max_chars - _header_len(block.location)
    if len(block.text) <= room:
        return [(block.location, block.text)]
    return [(block.location, piece) for piece in _split_text(block.text, max(room, 100))]


def chunk_blocks(doc: LoadedDoc, max_chars: int) -> list[Chunk]:
    """Greedily pack a document's blocks into chunks.

    A block is only split when it alone exceeds ``max_chars``; each piece keeps the
    block's location.
    """
    chunks: list[Chunk] = []
    current: list[tuple[str, str]] = []

    def emit() -> None:
        if current:
            chunks.append(Chunk(doc.name, doc.sha, len(chunks), tuple(current)))
            current.clear()

    for block in doc.blocks:
        for part in _pieces(block, max_chars):
            if current and len(render_parts([*current, part])) > max_chars:
                emit()
            current.append(part)
    emit()
    return chunks
