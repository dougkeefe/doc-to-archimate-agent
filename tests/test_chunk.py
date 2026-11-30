from archimport.chunk import chunk_blocks
from archimport.records import Block, LoadedDoc


def doc(*blocks):
    return LoadedDoc(path="x", name="x.docx", sha="0" * 64, blocks=list(blocks))


def test_packs_blocks_without_splitting():
    blocks = [Block("a" * 300, f"loc {i}") for i in range(10)]
    chunks = chunk_blocks(doc(*blocks), 1000)
    assert all(len(c.text) <= 1000 for c in chunks)
    assert [loc for c in chunks for loc in c.locations] == [f"loc {i}" for i in range(10)]
    assert [len(c.parts) for c in chunks] == [3, 3, 3, 1]
    assert [c.index for c in chunks] == [0, 1, 2, 3]


def test_chunk_text_labels_locations():
    chunk = chunk_blocks(doc(Block("hello", "page 1"), Block("a | b", "page 1, table 1")), 1000)[0]
    assert chunk.text == "[page 1]\nhello\n\n[page 1, table 1]\na | b"
    assert chunk.locations == ("page 1", "page 1, table 1")


def test_oversized_block_is_split_and_keeps_location():
    para = "Sentence number one is here. " * 100  # ~2900 chars
    chunks = chunk_blocks(doc(Block("intro", "1 Intro"), Block(para, "2 Big")), 1000)
    assert len(chunks) >= 3
    assert all(len(c.text) <= 1000 for c in chunks)
    assert chunks[0].locations[0] == "1 Intro"
    big = [text for c in chunks for loc, text in c.parts if loc == "2 Big"]
    assert " ".join(big).split() == para.split()  # nothing lost


def test_empty_document_has_no_chunks():
    assert chunk_blocks(doc(), 1000) == []
