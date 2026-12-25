"""Properties of the token and by-title chunkers over generated documents.

Whatever the elements and limits: no word is lost or reordered, no chunk is over the
limit, and every chunk cites exactly the pages of the text it holds.
"""

import re

import pytest
import tiktoken
from hypothesis import given, settings
from hypothesis import strategies as st

from data_ingestor.chunking.by_title_chunker import ByTitleChunker
from data_ingestor.chunking.token_chunker import TokenChunker
from data_ingestor.core.models import Document, DocumentElement, DocumentFormat, ElementMetadata, ElementType

pytestmark = pytest.mark.unit

ENCODING = tiktoken.get_encoding("cl100k_base")
# Every generated word carries one marker, "e<element>w<word>", so it can be traced to its element.
MARKER = re.compile(r"e(\d+)w\d+")
ENDINGS = st.sampled_from(["", "", "", ".", "?", "。", ",", " <|endoftext|>"])
GAPS = st.sampled_from([" ", " ", " ", "  ", "\n", "\n\n"])
PAGES = st.one_of(st.none(), st.integers(min_value=1, max_value=9))
# Derandomized and without a database, so every run tries the same documents.
DETERMINISTIC = settings(max_examples=150, derandomize=True, database=None, deadline=None)


@st.composite
def documents(draw: st.DrawFn) -> list[DocumentElement]:
    elements = []
    for index in range(draw(st.integers(min_value=1, max_value=8))):
        kind = draw(st.sampled_from([ElementType.PARAGRAPH, ElementType.HEADING, ElementType.TABLE]))
        words = [f"e{index}w{n}{draw(ENDINGS)}" for n in range(draw(st.integers(min_value=1, max_value=60)))]
        if kind == ElementType.TABLE:
            width = draw(st.integers(min_value=1, max_value=12))
            rows = ["| " + " | ".join(words[n : n + width]) + " |" for n in range(0, len(words), width)]
            if draw(st.booleans()):
                rows.insert(1, "|---|---|")
            content = "\n".join(rows)
        else:
            content = "".join(word + draw(GAPS) for word in words)
        elements.append(
            DocumentElement(element_type=kind, content=content, metadata=ElementMetadata(page_number=draw(PAGES))),
        )
    return elements


@st.composite
def chunkers(draw: st.DrawFn) -> TokenChunker | ByTitleChunker:
    chunk_size = draw(st.integers(min_value=20, max_value=120))
    chunk_overlap = draw(st.one_of(st.just(0), st.integers(min_value=0, max_value=chunk_size - 1)))
    preserve_tables = draw(st.booleans())
    if draw(st.booleans()):
        return TokenChunker(chunk_size=chunk_size, chunk_overlap=chunk_overlap, preserve_tables=preserve_tables)
    return ByTitleChunker(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        preserve_tables=preserve_tables,
        combine_text_under_n_chars=draw(st.sampled_from([None, 200])),
        respect_page_boundaries=draw(st.booleans()),
    )


@DETERMINISTIC
@given(elements=documents(), chunker=chunkers())
def test_words_limit_and_pages_hold(elements: list[DocumentElement], chunker: TokenChunker | ByTitleChunker) -> None:
    document = Document(document_id="generated", format=DocumentFormat.PDF, elements=elements)

    chunks = chunker.chunk_document(document)

    found: list[str] = []
    for chunk in chunks:
        assert chunk.token_count == len(ENCODING.encode(chunk.content, disallowed_special=()))
        assert chunk.token_count <= chunker.chunk_size

        # A piece of a split table can be its |---| line alone, which has no marker to trace.
        holds = [elements[int(m.group(1))] for m in MARKER.finditer(chunk.content)]
        if holds:
            pages = [e.metadata.page_number for e in holds if e.metadata.page_number is not None]
            assert (chunk.start_page, chunk.end_page) == (min(pages, default=None), max(pages, default=None))
        found.extend(m.group(0) for m in MARKER.finditer(chunk.content))

    written = [m.group(0) for e in elements for m in MARKER.finditer(e.content)]
    # Overlap and repeated table headers may show a word again; first sightings keep document order.
    assert list(dict.fromkeys(found)) == written
    assert " ".join(c.content for c in chunks).count("<|endoftext|>") >= sum(
        e.content.count("<|endoftext|>") for e in elements
    )


@DETERMINISTIC
@given(
    text=st.text(alphabet="ab1 .!?\n\t|-<>é漢。🙂", min_size=1, max_size=600).filter(str.strip),
    chunk_size=st.integers(min_value=8, max_value=40),
    element_type=st.sampled_from([ElementType.PARAGRAPH, ElementType.TABLE]),
)
def test_any_text_survives_splitting(text: str, chunk_size: int, element_type: ElementType) -> None:
    element = DocumentElement(element_type=element_type, content=text, metadata=ElementMetadata(page_number=3))
    document = Document(document_id="generated", format=DocumentFormat.PDF, elements=[element])

    chunks = TokenChunker(chunk_size=chunk_size, chunk_overlap=0).chunk_document(document)

    assert all(c.token_count is not None and c.token_count <= chunk_size for c in chunks)
    assert all((c.start_page, c.end_page) == (3, 3) for c in chunks)
    kept = "".join("".join(c.content.split()) for c in chunks)
    original = "".join(text.split())
    if element_type == ElementType.TABLE:
        # A split table repeats its header, so only require every character, in order.
        remaining = iter(kept)
        assert all(character in remaining for character in original)
    else:
        assert kept == original
