"""Page citations and reading order of the token and by-title chunkers.

A wrong page sends a reader of a tax or legal paper to the wrong place, so every chunk must
cite the pages its text came from, and chunks must follow the document.
"""

import pytest

from data_ingestor.chunking.by_title_chunker import ByTitleChunker
from data_ingestor.chunking.token_chunker import TokenChunker
from data_ingestor.core.models import (
    Chunk,
    Document,
    DocumentElement,
    DocumentFormat,
    ElementMetadata,
    ElementType,
)

pytestmark = pytest.mark.unit


def element(content: str, page: int | None, element_type: ElementType = ElementType.PARAGRAPH) -> DocumentElement:
    return DocumentElement(element_type=element_type, content=content, metadata=ElementMetadata(page_number=page))


def chunk_with(chunker: TokenChunker | ByTitleChunker, *elements: DocumentElement) -> list[Chunk]:
    document = Document(document_id="pages", format=DocumentFormat.PDF, elements=list(elements))
    return chunker.chunk_document(document)


def pages(chunk: Chunk) -> tuple[int | None, int | None]:
    return chunk.start_page, chunk.end_page


CHUNKERS = [TokenChunker, ByTitleChunker]


def test_pieces_of_a_split_element_cite_its_page() -> None:
    text = " ".join(f"Sentence number {i} is here." for i in range(60))

    chunks = chunk_with(TokenChunker(chunk_size=50, chunk_overlap=0), element(text, 7))

    assert len(chunks) > 1
    assert {pages(c) for c in chunks} == {(7, 7)}


def test_splitting_an_element_does_not_change_its_text() -> None:
    # No full stop at the end, and a line break between sentences: neither may be rewritten.
    text = "First sentence here.\nSecond sentence follows. " * 20 + "The last line is line no 12"

    chunks = chunk_with(TokenChunker(chunk_size=30, chunk_overlap=0), element(text, 1))

    assert len(chunks) > 1
    assert all(c.content in text for c in chunks)
    assert chunks[-1].content.endswith("line no 12")


@pytest.mark.parametrize("chunker_class", CHUNKERS)
def test_table_chunk_cites_its_page(chunker_class: type[TokenChunker] | type[ByTitleChunker]) -> None:
    chunks = chunk_with(chunker_class(), element("a | b\n1 | 2", 2, ElementType.TABLE))

    assert [pages(c) for c in chunks] == [(2, 2)]
    assert chunks[0].metadata["page_number"] == 2


@pytest.mark.parametrize("chunker_class", CHUNKERS)
def test_tables_stay_in_document_order(chunker_class: type[TokenChunker] | type[ByTitleChunker]) -> None:
    chunks = chunk_with(
        chunker_class(),
        element("Text before the table.", 1),
        element("a | b\n1 | 2", 2, ElementType.TABLE),
        element("Text after the table.", 3),
    )

    assert [c.content for c in chunks] == ["Text before the table.", "a | b\n1 | 2", "Text after the table."]
    assert [pages(c) for c in chunks] == [(1, 1), (2, 2), (3, 3)]
    assert [c.metadata["chunk_index"] for c in chunks] == [0, 1, 2]


def test_overlap_text_widens_the_page_range() -> None:
    first = "Page one has this opening text which is a little longer than the rest of it."
    second = "Page two has some other text."
    third = "Page three closes the document with its own words, again a little longer."

    chunks = chunk_with(
        TokenChunker(chunk_size=30, chunk_overlap=10),
        element(first, 1),
        element(second, 2),
        element(third, 3),
    )

    assert [c.content for c in chunks] == [f"{first}\n\n{second}", f"{second}\n\n{third}"]
    assert [pages(c) for c in chunks] == [(1, 2), (2, 3)]
    assert [e.content for e in chunks[1].elements] == [second, third]


def test_by_title_overlap_stays_inside_one_section_and_cites_both_pages() -> None:
    first = "Page one has this opening text which is a little longer than the rest of it."
    second = "Page two has some other text."
    third = "Page three closes the section with its own words, again a little longer."

    chunks = chunk_with(
        ByTitleChunker(chunk_size=30, chunk_overlap=10),
        element(first, 1),
        element(second, 2),
        element(third, 3),
        element("Next section", 4, ElementType.HEADING),
        element("Its own text.", 4),
    )

    assert [c.content for c in chunks] == [
        f"{first}\n\n{second}",
        f"{second}\n\n{third}",
        "Next section\n\nIts own text.",
    ]
    assert [pages(c) for c in chunks] == [(1, 2), (2, 3), (4, 4)]
    assert chunks[1].metadata["orig_elements"] == [e.metadata.element_id for e in chunks[1].elements]


def test_by_title_overlap_does_not_cross_a_respected_page_boundary() -> None:
    chunks = chunk_with(
        ByTitleChunker(chunk_size=100, chunk_overlap=50, respect_page_boundaries=True),
        element("Text on page one.", 1),
        element("Text without a page.", None),
        element("Text on page two.", 2),
    )

    assert [pages(c) for c in chunks] == [(1, 1), (2, 2)]
    assert "page one" not in chunks[1].content


def test_by_title_text_after_a_table_keeps_its_section_title() -> None:
    chunks = chunk_with(
        ByTitleChunker(combine_text_under_n_chars=500),
        element("Income", 1, ElementType.HEADING),
        element("Wages only.", 1),
        element("Deductions", 1, ElementType.HEADING),
        element("a | b\n1 | 2", 1, ElementType.TABLE),
        element("Notes on the table.", 2),
    )

    # The table and the last chunk are under the second heading of the combined section, not the first.
    assert [c.metadata.get("section_title") for c in chunks] == ["Income", "Deductions", "Deductions"]


def test_by_title_every_part_of_a_split_table_names_its_section() -> None:
    table = "|a|b|\n|---|---|\n" + "\n".join(f"|row {i}|{i}00|" for i in range(30))

    chunks = chunk_with(
        ByTitleChunker(chunk_size=50, chunk_overlap=0),
        element("Schedule of payments", 2, ElementType.HEADING),
        element(table, 2, ElementType.TABLE),
    )

    tables = [c for c in chunks if c.metadata.get("type") == "table"]
    assert len(tables) > 1
    assert {c.metadata["section_title"] for c in tables} == {"Schedule of payments"}


def test_by_title_labels_a_chunk_by_the_heading_over_its_first_new_text() -> None:
    """A heading repeated as overlap says nothing about where the new text of a chunk is."""
    elements = []
    for number in range(12):
        elements.append(element(f"Schedule {number}", 1, ElementType.HEADING))
        elements.append(element(f"Made-up words about matter {number} go here.", 1))

    chunks = chunk_with(
        ByTitleChunker(chunk_size=60, chunk_overlap=25, combine_text_under_n_chars=500),
        *elements,
    )

    assert len(chunks) > 2
    seen: set[str] = set()
    for chunk in chunks:
        new = [e for e in chunk.elements if e.metadata.element_id not in seen]
        seen.update(e.metadata.element_id for e in chunk.elements)
        first = elements.index(new[0])
        heading_over_it = elements[first - first % 2].content
        assert chunk.metadata["section_title"] == heading_over_it


def test_by_title_gives_text_added_from_the_text_layer_no_section() -> None:
    """Such text sits at the end of its page, not under the heading that happens to be above it."""
    recovered = element("Made-up total wages reported", 1)
    recovered.metadata.extra["from_text_layer"] = True

    chunks = chunk_with(
        ByTitleChunker(combine_text_under_n_chars=500),
        element("Deductions", 1, ElementType.HEADING),
        element("State taxes were paid quarterly.", 1),
        recovered,
        element("Gifts are supported by receipts.", 2),
    )

    assert [(c.content, c.metadata["section_title"]) for c in chunks] == [
        ("Deductions\n\nState taxes were paid quarterly.", "Deductions"),
        ("Made-up total wages reported", None),
        ("Gifts are supported by receipts.", "Deductions"),
    ]
