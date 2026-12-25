"""The chunk size limit of the token and by-title chunkers holds, and nothing is lost doing so."""

from itertools import pairwise

import pytest
import tiktoken

from data_ingestor.chunking.by_title_chunker import ByTitleChunker
from data_ingestor.chunking.packing import Packer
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

ENCODING = tiktoken.get_encoding("cl100k_base")
CHUNKERS = [TokenChunker, ByTitleChunker]
HEADER = "| Item | Amount |\n|------|--------|"


def element(content: str, element_type: ElementType = ElementType.PARAGRAPH) -> DocumentElement:
    return DocumentElement(element_type=element_type, content=content, metadata=ElementMetadata(page_number=4))


def chunk_with(chunker: TokenChunker | ByTitleChunker, *elements: DocumentElement) -> list[Chunk]:
    document = Document(document_id="limits", format=DocumentFormat.PDF, elements=list(elements))
    return chunker.chunk_document(document)


def assert_within(chunks: list[Chunk], chunk_size: int) -> None:
    assert chunks
    for chunk in chunks:
        assert chunk.token_count == len(ENCODING.encode(chunk.content))
        assert chunk.token_count <= chunk_size
        assert (chunk.start_page, chunk.end_page) == (4, 4)


@pytest.mark.parametrize("chunker_class", CHUNKERS)
def test_paragraph_without_sentence_ends_is_split(chunker_class: type[TokenChunker] | type[ByTitleChunker]) -> None:
    text = " ".join(f"word{i}" for i in range(1500))

    chunks = chunk_with(chunker_class(chunk_size=200, chunk_overlap=0), element(text))

    assert_within(chunks, 200)
    assert " ".join(c.content for c in chunks).split() == text.split()


@pytest.mark.parametrize("chunker_class", CHUNKERS)
def test_text_without_any_space_is_split(chunker_class: type[TokenChunker] | type[ByTitleChunker]) -> None:
    text = "漢字仮名交じり文" * 100 + "0123456789abcdef" * 100

    chunks = chunk_with(chunker_class(chunk_size=20, chunk_overlap=0), element(text))

    assert_within(chunks, 20)
    assert "".join(c.content for c in chunks) == text


def test_separators_between_elements_are_counted() -> None:
    chunks = chunk_with(TokenChunker(chunk_size=20, chunk_overlap=0), *(element("yes") for _ in range(100)))

    assert_within(chunks, 20)
    assert sum(len(c.elements) for c in chunks) == 100


def test_overlap_leaves_room_for_the_next_element() -> None:
    elements = [element(" ".join([f"w{i}"] * 12)) for i in range(8)]

    chunks = chunk_with(TokenChunker(chunk_size=60, chunk_overlap=50), *elements)

    assert_within(chunks, 60)
    assert [e for c in chunks for e in c.elements if e not in elements] == []
    assert {e.content for c in chunks for e in c.elements} == {e.content for e in elements}


@pytest.mark.parametrize("preserve_tables", [True, False])
@pytest.mark.parametrize("chunker_class", CHUNKERS)
def test_long_table_is_split_by_rows_under_its_header(
    chunker_class: type[TokenChunker] | type[ByTitleChunker],
    preserve_tables: bool,
) -> None:
    rows = [f"| row {i} | {i * 7}.00 |" for i in range(300)]
    table = element("\n".join([HEADER, *rows]), ElementType.TABLE)

    chunks = chunk_with(chunker_class(chunk_size=100, chunk_overlap=0, preserve_tables=preserve_tables), table)

    assert_within(chunks, 100)
    assert len(chunks) > 1
    assert all(c.content.startswith(HEADER + "\n") for c in chunks)
    assert [line for c in chunks for line in c.content.split("\n")[2:]] == rows


def test_row_longer_than_the_limit_is_split_and_the_header_kept() -> None:
    long_row = "| " + "lengthy " * 200 + "| 1.00 |"
    table = element("\n".join([HEADER, long_row, "| short | 2.00 |"]), ElementType.TABLE)

    chunks = chunk_with(TokenChunker(chunk_size=60, chunk_overlap=0), table)

    assert_within(chunks, 60)
    words = " ".join(c.content for c in chunks).split()
    assert words.count("lengthy") == 200
    assert chunks[0].content == HEADER
    assert chunks[-1].content == f"{HEADER}\n| short | 2.00 |"
    assert all(c.metadata["type"] == "table" for c in chunks)


def test_row_that_only_fits_without_the_header_stays_whole() -> None:
    row = "| " + "cell " * 45 + "|"
    table = element("\n".join([HEADER, row, "| b | 2 |"]), ElementType.TABLE)

    chunks = chunk_with(TokenChunker(chunk_size=50, chunk_overlap=0), table)

    assert_within(chunks, 50)
    assert [c.content for c in chunks] == [HEADER, row, f"{HEADER}\n| b | 2 |"]


@pytest.mark.parametrize("chunk_size", [1000, 12])
@pytest.mark.parametrize("chunker_class", CHUNKERS)
def test_special_token_text_is_ordinary_text(
    chunker_class: type[TokenChunker] | type[ByTitleChunker],
    chunk_size: int,
) -> None:
    text = "A page about tokenizers quotes <|endoftext|> and <|fim_prefix|> as they are written."

    chunks = chunk_with(
        chunker_class(chunk_size=chunk_size, chunk_overlap=0),
        element(text),
        element("<|endoftext|> | 1", ElementType.TABLE),
    )

    assert " ".join(c.content for c in chunks).split() == f"{text} <|endoftext|> | 1".split()


@pytest.mark.parametrize(
    ("chunk_size", "chunk_overlap", "message"),
    [
        (0, 0, "chunk_size must be greater than 0"),
        (-5, None, "chunk_size must be greater than 0"),
        (100, -1, "chunk_overlap must be at least 0 and smaller than chunk_size"),
        (100, 100, "chunk_overlap must be at least 0 and smaller than chunk_size"),
        (50, 100, "chunk_overlap must be at least 0 and smaller than chunk_size"),
    ],
)
@pytest.mark.parametrize("chunker_class", CHUNKERS)
def test_impossible_limits_are_rejected(
    chunker_class: type[TokenChunker] | type[ByTitleChunker],
    chunk_size: int,
    chunk_overlap: int | None,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        chunker_class(chunk_size=chunk_size, chunk_overlap=chunk_overlap)


@pytest.mark.parametrize(("chunk_size", "expected"), [(5000, 200), (1000, 200), (100, 20), (1, 0)])
@pytest.mark.parametrize("chunker_class", CHUNKERS)
def test_overlap_left_out_fits_any_chunk_size(
    chunker_class: type[TokenChunker] | type[ByTitleChunker],
    chunk_size: int,
    expected: int,
) -> None:
    assert chunker_class(chunk_size=chunk_size).chunk_overlap == expected


@pytest.mark.parametrize(
    ("text", "chunk_size", "chunk_overlap"),
    [
        (".\n\n\n".join(f"s{i} t{i}" for i in range(12)) + ".\n\n", 8, 6),
        # Runs of blank lines too long to share a chunk with the line before them.
        ("\n\n\n\n\n".join(f"s{i} t{i}" for i in range(3)), 6, 5),
    ],
)
def test_no_chunk_of_a_split_element_is_only_repeated_overlap(text: str, chunk_size: int, chunk_overlap: int) -> None:
    chunks = chunk_with(TokenChunker(chunk_size=chunk_size, chunk_overlap=chunk_overlap), element(text))

    seen: set[str] = set()
    for chunk in chunks:
        words = set(chunk.content.replace(".", " ").split())
        assert not words <= seen
        seen |= words


def test_a_limit_below_one_character_keeps_the_character_whole() -> None:
    chunks = chunk_with(TokenChunker(chunk_size=1, chunk_overlap=0), element("🙂🙂🙂"))

    assert [c.content for c in chunks] == ["🙂", "🙂", "🙂"]


def test_whitespace_before_a_long_word_adds_no_chunk_of_repeated_text() -> None:
    # Halving a long word at its middle can cut off the whitespace before it as a piece of its own.
    text = "Pay the tax now." + " " * 12 + "QXJZKVWQPXZJ"

    chunks = chunk_with(TokenChunker(chunk_size=4, chunk_overlap=3), element(text))

    assert_within(chunks, 4)
    contents = [c.content for c in chunks]
    assert not [after for before, after in pairwise(contents) if before.endswith(after)]
    assert "".join(contents[2:]) == "QXJZKVWQPXZJ"


def test_dropping_a_large_overlap_does_not_recount_it_part_by_part(monkeypatch: pytest.MonkeyPatch) -> None:
    counted = 0
    original = Packer.count

    def count(packer: Packer, text: str) -> int:
        nonlocal counted
        counted += len(text)
        return original(packer, text)

    monkeypatch.setattr(Packer, "count", count)
    # The last element leaves no room for any of the hundreds of small parts carried as overlap.
    elements = [element("x") for _ in range(1000)] + [element(" ".join(["big"] * 2000))]

    chunks = chunk_with(TokenChunker(chunk_size=2000, chunk_overlap=1000), *elements)

    assert_within(chunks, 2000)
    assert chunks[-1].elements == elements[-1:]
    assert counted < 30 * sum(len(e.content) for e in elements)
