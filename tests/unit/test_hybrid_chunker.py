"""Tests for HybridDocumentChunker."""

import logging
import subprocess
import sys
import traceback
import warnings
from typing import Any

import pytest
from docling_core.transforms.chunker.base import BaseChunk, BaseMeta
from docling_core.transforms.chunker.hybrid_chunker import HybridChunker
from docling_core.types.doc import (
    ContentLayer,
    DoclingDocument,
    FloatingItem,
    GraphCell,
    GraphCellLabel,
    GraphData,
    GraphLink,
    GraphLinkLabel,
    GroupLabel,
    RichTableCell,
    TableCell,
    TableData,
)
from tokenizers import Tokenizer
from tokenizers.models import WordLevel
from tokenizers.pre_tokenizers import Whitespace
from transformers import AutoTokenizer, PreTrainedTokenizerFast

from data_ingestor import chunking
from data_ingestor.chunking import DocumentChunker, HybridDocumentChunker, hybrid_chunker, load_tokenizer
from data_ingestor.conversion import DOCLING_JSON_KEY, docling_json_to_document
from data_ingestor.core.config import Settings
from data_ingestor.core.exceptions import ChunkingError, UnsupportedDocumentError
from data_ingestor.core.models import Document, DocumentFormat
from tests.docling_fixtures import (
    BROKEN_REFS,
    WordTokenizer,
    blank_docling,
    build_broken_ref_docling_json,
    build_large_table_docling_json,
    build_long_heading_docling_json,
    build_multi_page_section_docling_json,
    build_sample_docling_json,
    build_table_docling_json,
    page_prov,
    sentence_block,
)

pytestmark = pytest.mark.unit

REQUIRED_METADATA = {
    "document_id",
    "sha256",
    "entity_id",
    "document_type",
    "category",
    "is_confidential",
    "consent_on_file",
    "title",
    "document_date",
    "page_start",
    "page_end",
    "section_title",
}
DOC_META = {
    "sha256": "a" * 64,
    "entity_id": "11111111-1111-1111-1111-111111111111",
    "document_type": "report",
    "category": "Synthetic",
    "is_confidential": False,
    "consent_on_file": True,
    "title": "Synthetic Sample Report",
    "document_date": "2024-01-31",
}


def _document(docling_json: dict[str, Any] | None = None, **meta_overrides: Any) -> Document:
    return docling_json_to_document(
        docling_json or build_sample_docling_json(),
        document_id="doc-1",
        extra_metadata={**DOC_META, **meta_overrides},
    )


def _chunks(max_tokens: int = 64, with_pages: bool = True):
    document = _document(build_sample_docling_json(with_pages=with_pages))
    chunker = HybridDocumentChunker(WordTokenizer(max_tokens=max_tokens))
    return chunker.chunk_document(document), chunker


def test_conforms_to_document_chunker_protocol() -> None:
    chunker: DocumentChunker = HybridDocumentChunker(WordTokenizer())
    assert callable(chunker.chunk_document)


def test_every_chunk_has_a_page() -> None:
    chunks, _ = _chunks()
    assert chunks
    for chunk in chunks:
        assert isinstance(chunk.metadata["page_start"], int)
        assert isinstance(chunk.metadata["page_end"], int)
        assert 1 <= chunk.metadata["page_start"] <= chunk.metadata["page_end"] <= 3
        assert chunk.start_page == chunk.metadata["page_start"]
        assert chunk.end_page == chunk.metadata["page_end"]


def test_chunk_without_page_provenance_is_an_error() -> None:
    document = docling_json_to_document(build_sample_docling_json(with_pages=False), document_id="doc-1")
    chunker = HybridDocumentChunker(WordTokenizer())
    with pytest.raises(ChunkingError):
        chunker.chunk_document(document)


def test_tree_without_any_page_is_unsupported_not_retryable() -> None:
    """Text and DOCX sources have no pages: they can never be chunked, however often they are retried."""
    document = _document(build_sample_docling_json(with_pages=False))
    with pytest.raises(UnsupportedDocumentError, match="no page numbers"):
        HybridDocumentChunker(WordTokenizer()).chunk_document(document)


def test_tree_with_only_some_pages_missing_stays_a_chunking_error() -> None:
    doc = blank_docling(pages=1)
    doc.add_heading("Paged", prov=page_prov(1))
    doc.add_text(label="text", text="with a page", prov=page_prov(1))
    doc.add_heading("Unpaged")
    doc.add_text(label="text", text="without a page")

    with pytest.raises(ChunkingError, match="no page provenance") as excinfo:
        HybridDocumentChunker(WordTokenizer()).chunk_document(_document(doc.export_to_dict()))
    assert not isinstance(excinfo.value, UnsupportedDocumentError)


@pytest.mark.parametrize("where", sorted(BROKEN_REFS))
def test_malformed_tree_is_a_chunking_error_without_document_text(where: str) -> None:
    document = Document(
        format=DocumentFormat.PDF,
        metadata={**DOC_META, DOCLING_JSON_KEY: build_broken_ref_docling_json(where)},
    )
    with pytest.raises(ChunkingError) as excinfo:
        HybridDocumentChunker(WordTokenizer()).chunk_document(document)
    assert "SECRET-DOCUMENT-TEXT" not in "".join(traceback.format_exception(excinfo.value))


@pytest.mark.parametrize("error", [ValueError, KeyError, RecursionError])
def test_docling_core_failure_is_a_chunking_error_without_document_text(
    monkeypatch: pytest.MonkeyPatch,
    error: type[Exception],
) -> None:
    """docling-core can raise mid-walk, and some of its messages quote a piece of the text."""

    def failing_chunk(self: HybridChunker, dl_doc: Any, **_: Any):
        raise error("SECRET-DOCUMENT-TEXT")

    monkeypatch.setattr(HybridChunker, "chunk", failing_chunk)
    with pytest.raises(ChunkingError, match=error.__name__) as excinfo:
        HybridDocumentChunker(WordTokenizer()).chunk_document(_document())
    assert "SECRET-DOCUMENT-TEXT" not in "".join(traceback.format_exception(excinfo.value))


def test_chunks_carry_required_metadata() -> None:
    chunks, _ = _chunks()
    for chunk in chunks:
        assert chunk.metadata.keys() >= REQUIRED_METADATA
        assert chunk.metadata["document_id"] == "doc-1"
        # The consuming application records its own embedding model; the Chunk stage does not
        assert "embedding_model" not in chunk.metadata
        assert "embedded_at" not in chunk.metadata
        assert chunk.metadata["entity_id"] == DOC_META["entity_id"]
        assert chunk.metadata["is_confidential"] is False
        assert chunk.metadata["consent_on_file"] is True
    assert {c.metadata["section_title"] for c in chunks} >= {"Introduction", "Findings"}


def test_chunks_respect_token_cap() -> None:
    chunks, _ = _chunks(max_tokens=64)
    assert len(chunks) > 3  # the long "Findings" paragraph must be split
    assert all(chunk.token_count is not None and chunk.token_count <= 64 for chunk in chunks)


def test_table_survives_in_a_chunk() -> None:
    chunks, _ = _chunks()
    assert any("Widgets" in chunk.content for chunk in chunks)


def test_missing_docling_tree_is_an_error() -> None:
    document = Document(format=DocumentFormat.PDF, metadata=dict(DOC_META))
    chunker = HybridDocumentChunker(WordTokenizer())
    with pytest.raises(ChunkingError, match="no Docling tree"):
        chunker.chunk_document(document)


def test_invalid_docling_tree_is_a_chunking_error_without_document_text() -> None:
    document = Document(
        format=DocumentFormat.PDF,
        metadata={**DOC_META, DOCLING_JSON_KEY: {"schema_name": "SECRET-DOCUMENT-TEXT", "version": 12345}},
    )
    chunker = HybridDocumentChunker(WordTokenizer())
    with pytest.raises(ChunkingError, match="invalid Docling tree") as excinfo:
        chunker.chunk_document(document)
    assert "SECRET-DOCUMENT-TEXT" not in str(excinfo.value)


@pytest.mark.parametrize(
    ("overrides", "named"),
    [
        ({"sha256": None}, "sha256"),
        ({"sha256": ""}, "sha256"),
        ({"entity_id": None}, "entity_id"),
        ({"is_confidential": None}, "is_confidential"),
        ({"is_confidential": "false"}, "is_confidential"),
        ({"consent_on_file": None}, "consent_on_file"),
        ({"consent_on_file": 1}, "consent_on_file"),
    ],
)
def test_missing_or_invalid_document_metadata_is_an_error(overrides: dict[str, Any], named: str) -> None:
    chunker = HybridDocumentChunker(WordTokenizer())
    document = _document(**overrides)
    with pytest.raises(ChunkingError, match=named):
        chunker.chunk_document(document)


@pytest.mark.parametrize("missing", ["sha256", "entity_id", "is_confidential", "consent_on_file"])
def test_absent_required_metadata_key_is_an_error(missing: str) -> None:
    document = _document()
    del document.metadata[missing]
    chunker = HybridDocumentChunker(WordTokenizer())
    with pytest.raises(ChunkingError, match=missing):
        chunker.chunk_document(document)


def test_missing_metadata_error_names_keys_only() -> None:
    document = _document(sha256=None)
    chunker = HybridDocumentChunker(WordTokenizer())
    with pytest.raises(ChunkingError) as excinfo:
        chunker.chunk_document(document)
    assert str(excinfo.value) == "Document doc-1 has missing or invalid metadata: sha256"


def test_large_table_under_a_heading_respects_token_cap() -> None:
    cap = 64
    document = _document(build_large_table_docling_json(rows=40, cols=3, heading_words=7))
    chunks = HybridDocumentChunker(WordTokenizer(max_tokens=cap)).chunk_document(document)

    assert len(chunks) > 1
    assert all(chunk.token_count is not None and chunk.token_count <= cap for chunk in chunks)
    assert all(chunk.content.startswith("head0 head1") for chunk in chunks)  # the heading stays on every part
    assert [c.metadata["chunk_index"] for c in chunks] == list(range(len(chunks)))
    assert all(chunk.metadata["page_start"] == 1 for chunk in chunks)
    cells = "".join(chunk.content for chunk in chunks)
    assert "r39c2" in cells  # no row was lost


def _table_chunks(
    rows: list[list[str]],
    cap: int,
    caption: str | None = None,
    header_rows: tuple[int, ...] = (0,),
) -> list[str]:
    document = _document(build_table_docling_json(rows, caption=caption, header_rows=header_rows))
    chunks = HybridDocumentChunker(WordTokenizer(max_tokens=cap)).chunk_document(document)
    assert all(chunk.token_count is not None and chunk.token_count <= cap for chunk in chunks)
    return [chunk.content for chunk in chunks]


@pytest.mark.parametrize("cap", [32, 64])
def test_split_table_keeps_every_cell_whole(cap: int) -> None:
    """Every row of a split table stays whole in one chunk, under the column headers."""
    rows, cols = 40, 3
    chunks = HybridDocumentChunker(WordTokenizer(max_tokens=cap)).chunk_document(
        _document(build_large_table_docling_json(rows=rows, cols=cols, heading_words=7)),
    )

    assert len(chunks) > 1
    for row in range(1, rows):
        line = "| " + " | ".join(f"r{row}c{col}" for col in range(cols)) + " |"
        holding = [chunk.content for chunk in chunks if line in chunk.content.split("\n")]
        assert holding, line
        assert "| h0 | h1 | h2 |" in holding[0].split("\n")


@pytest.mark.parametrize(
    "rows",
    [
        [["Notes"], ["alpha"], ["beta"]],
        [["Payer", "Amount"], ["Example Bank", "55"]],
        [["", "2023"], ["", "55"], ["Tax", "4"]],
        [["Name", "Jane"]],
    ],
    ids=["one-column", "first-column-header", "blank-labels", "header-only"],
)
def test_small_table_keeps_every_cell_text(rows: list[list[str]]) -> None:
    text = "\n".join(_table_chunks(rows, cap=64))
    assert "| " + " | ".join(rows[0]) + " |" in text
    for row in rows:
        assert all(cell in text for cell in row), row


@pytest.mark.parametrize("cap", [32, 64])
def test_row_wider_than_the_cap_keeps_row_and_column_labels_on_every_value(cap: int) -> None:
    header = ["Item", *(f"column{col}" for col in range(1, 30)), "Unused"]
    rows = [header, *([f"row{row}", *(f"v{row}_{col}" for col in range(1, 30)), ""] for row in (1, 2))]
    chunks = _table_chunks(rows, cap=cap)

    lines = [line for chunk in chunks for line in chunk.split("\n")]
    for row in (1, 2):
        assert f"Item = row{row}" in lines
        for col in range(1, 30):
            assert f"row{row}, column{col} = v{row}_{col}" in lines
    assert "Unused" in lines  # a header with no value under it is still text of the document


def test_cell_longer_than_the_cap_repeats_its_labels_on_every_part() -> None:
    words = [f"word{i}" for i in range(150)]
    chunks = _table_chunks([["Term", "Definition", "Fee"], ["Alpha", " ".join(words), "55"]], cap=32)

    parts = [line for chunk in chunks for line in chunk.split("\n") if "word" in line]
    assert len(parts) > 1
    assert all(part.startswith("Alpha, Definition = ") for part in parts)
    assert " ".join(part.split(" = ", 1)[1].strip() for part in parts).split() == words
    assert any("Alpha, Fee = 55" in chunk for chunk in chunks)


def test_oversized_row_label_is_not_repeated_but_not_lost() -> None:
    label = [f"label{i}" for i in range(60)]
    chunks = _table_chunks([["Item", "Fee"], [" ".join(label), "55"]], cap=32)

    words = " ".join(chunks).split()
    assert set(label) <= set(words)
    assert "55" in words


def test_long_caption_does_not_separate_values_from_column_headers() -> None:
    caption = " ".join(f"note{i}" for i in range(40))
    rows = [["Payer", "Amount"], *([f"bank{i}", f"amount{i}"] for i in range(30))]
    chunks = _table_chunks(rows, cap=32, caption=caption)

    text = " ".join(chunks).split()
    assert {f"note{i}" for i in range(40)} <= set(text)
    for i in range(30):
        row, labelled = f"| bank{i} | amount{i} |", f"bank{i}, Amount = amount{i}"
        assert any(labelled in chunk or (row in chunk and "| Payer | Amount |" in chunk) for chunk in chunks), i


@pytest.mark.parametrize("header_rows", [(0, 1, 2), (0, 1, 2, 3)], ids=["some-data-rows", "every-row"])
def test_data_rows_marked_as_header_lose_no_value(header_rows: tuple[int, ...]) -> None:
    """Joined into one header row, equal values under each other would be written once."""
    rows = [["Box", "2023"], ["1", "0.00"], ["2", "0.00"], ["3", "0.00"]]
    lines = "\n".join(_table_chunks(rows, cap=64, header_rows=header_rows)).split("\n")
    for row in rows:
        assert "| " + " | ".join(row) + " |" in lines


@pytest.mark.parametrize(
    ("header_row", "header"),
    [(1, "| Wage statement - Payer | Box | Amount |"), (5, "| Wage statement |  |  |")],
    ids=["below-a-title-row", "far-down"],
)
def test_split_table_repeats_column_names_when_row_0_is_not_marked(header_row: int, header: str) -> None:
    """An empty header row would be repeated in place of the column names."""
    rows = [["Wage statement", "", ""], ["Payer", "Box", "Amount"]]
    rows += [[f"bank{i}", f"box{i}", f"amount{i}"] for i in range(12)]

    chunks = _table_chunks(rows, cap=32, header_rows=(header_row,))

    assert len(chunks) > 1
    assert all(header in chunk.split("\n") for chunk in chunks)


def test_title_rows_and_a_partly_marked_header_row_are_repeated_whole() -> None:
    """The model can flag one cell of the header row only; the other column names must not be dropped."""
    rows = [["Wage statement", "", ""], ["Payer", "Box", "Amount"]]
    rows += [[f"bank{i}", f"box{i}", f"amount{i}"] for i in range(12)]
    tree = build_table_docling_json(rows, header_rows=())
    for cell in tree["tables"][0]["data"]["table_cells"]:
        cell["column_header"] = (cell["start_row_offset_idx"], cell["start_col_offset_idx"]) == (1, 1)

    chunks = HybridDocumentChunker(WordTokenizer(max_tokens=32)).chunk_document(_document(tree))

    assert len(chunks) > 1
    assert all("| Wage statement - Payer | Box | Amount |" in chunk.content.split("\n") for chunk in chunks)


def test_stray_header_mark_in_a_data_row_does_not_repeat_that_row() -> None:
    rows = [["Payer", "Box", "Amount"]] + [[f"bank{i}", f"box{i}", f"amount{i}"] for i in range(12)]
    tree = build_table_docling_json(rows, header_rows=())
    for cell in tree["tables"][0]["data"]["table_cells"]:
        cell["column_header"] = (cell["start_row_offset_idx"], cell["start_col_offset_idx"]) == (1, 1)

    chunks = HybridDocumentChunker(WordTokenizer(max_tokens=32)).chunk_document(_document(tree))

    assert len(chunks) > 1
    assert sum("bank0" in chunk.content for chunk in chunks) == 1


def _sectioned_table_chunks(
    rows: list[list[str]],
    cap: int,
    tokenizer: type[WordTokenizer] = WordTokenizer,
) -> list[list[str]]:
    """Chunk a two-column table under its first row and return the lines of each chunk.

    A leading "\u00a7" marks a cell as a row section, "" is no cell, and a row of one string spans both columns.
    """
    cells = [
        TableCell(
            text=text.removeprefix("\u00a7"),
            col_span=3 - len(row),
            start_row_offset_idx=r,
            end_row_offset_idx=r + 1,
            start_col_offset_idx=c,
            end_col_offset_idx=c + 3 - len(row),
            column_header=r == 0,
            row_section=text.startswith("\u00a7"),
        )
        for r, row in enumerate(rows)
        for c, text in enumerate(row)
        if text
    ]
    doc = blank_docling(1)
    heading = doc.add_heading("Schedule", level=1, prov=page_prov(1))
    data = TableData(num_rows=len(rows), num_cols=2, table_cells=cells)
    doc.add_table(data=data, parent=heading, prov=page_prov(1))
    chunks = HybridDocumentChunker(tokenizer(max_tokens=cap)).chunk_document(_document(doc.export_to_dict()))
    assert len(chunks) > 1
    assert all(chunk.token_count is not None and chunk.token_count <= cap for chunk in chunks)
    return [chunk.content.split("\n") for chunk in chunks]


def _items(prefix: str, count: int = 8) -> list[list[str]]:
    return [[f"{prefix}{i}", f"{i}.00"] for i in range(count)]


def _labels_above(chunks: list[list[str]], item: str) -> list[str]:
    """First cells of the rows above ``item``, other than item rows, in the only chunk that holds it."""
    (lines,) = [lines for lines in chunks if any(line.startswith(f"| {item} |") for line in lines)]
    body = lines[lines.index("| - | - |") + 1 :]
    above = body[: next(i for i, line in enumerate(body) if line.startswith(f"| {item} |"))]
    return [line.split("|")[1].strip() for line in above if not line.endswith(".00 |")]


@pytest.mark.parametrize(
    ("short", "long"),
    [(["\u00a7Short term", ""], ["\u00a7Long term", ""]), (["\u00a7Short term"], ["\u00a7Long term"])],
    ids=["label-in-first-column", "across-the-table"],
)
def test_split_table_repeats_the_group_row_above_later_rows(short: list[str], long: list[str]) -> None:
    rows = [["Item", "Amount"], short, *_items("short"), long, *_items("long")]

    chunks = _sectioned_table_chunks(rows, cap=40)

    for prefix, group in (("short", "Short term"), ("long", "Long term")):
        for item, _ in _items(prefix):
            assert _labels_above(chunks, item)[-1] == group, item  # and the item is in one chunk only


def test_split_table_repeats_a_group_row_together_with_its_subgroup_row() -> None:
    """The table model gives group rows no level, so a later one replaces those before it."""
    rows = [["Item", "Amount"], ["\u00a7Property A", ""], ["\u00a7Repairs", ""], *_items("fix-a")]
    rows += [["\u00a7Power", ""], *_items("power-a"), ["\u00a7Property B", ""], ["\u00a7Repairs", ""], *_items("fix-b")]

    chunks = _sectioned_table_chunks(rows, cap=40)

    expected = {"fix-a": ["Property A", "Repairs"], "power-a": ["Power"], "fix-b": ["Property B", "Repairs"]}
    for prefix, groups in expected.items():
        for item, _ in _items(prefix):
            assert _labels_above(chunks, item)[-len(groups) :] == groups, item


@pytest.mark.parametrize(
    "lone",
    [
        ["Long term", ""],
        ["Long term"],
        ["", "\u00a7Long term"],
        ["\u00a7Long term $5", ""],
        ["\u00a7Long term 1,234", ""],
    ],
    ids=["not-marked", "not-marked-across", "not-in-the-first-column", "with-a-currency-sign", "with-an-amount"],
)
def test_row_the_model_may_have_missed_as_a_group_ends_the_group_above_it(lone: list[str]) -> None:
    """Repeating the earlier group would put the later rows under the wrong one."""
    rows = [["Item", "Amount"], ["\u00a7Short term", ""], *_items("short"), lone, *_items("long")]

    chunks = _sectioned_table_chunks(rows, cap=40)

    later = [lines for lines in chunks if lines[lines.index("| - | - |") + 1].startswith("| long")]
    assert later
    assert not any("Short term" in line for lines in later for line in lines)
    assert sum("Long term" in line for lines in chunks for line in lines) == 1  # nor is this row repeated


def test_marked_row_with_a_value_beside_its_label_is_not_repeated() -> None:
    """The model can mark a totals row as a group row; repeated, its value would be read twice."""
    rows = [["Item", "Amount"], ["\u00a7Subtotal", "\u00a799"], *_items("short")]

    chunks = _sectioned_table_chunks(rows, cap=40)

    assert sum("Subtotal" in line for lines in chunks for line in lines) == 1


@pytest.mark.parametrize(
    "label",
    [
        "Loss $(500)",
        "Loss (500)",
        "Loss -500",
        "Loss USD 4100",
        "Proceeds 52000",
        "Rate 37%",
        "Fee $.75",
        "Kept \u20ac",
        "Refund applied 2031",
    ],
)
def test_marked_row_that_holds_a_value_is_not_repeated(label: str) -> None:
    """Accounting negatives and whole numbers are values too."""
    rows = [["Item", "Amount"], [f"\u00a7{label}"], *_items("short")]

    chunks = _sectioned_table_chunks(rows, cap=40)

    assert sum(label in line for lines in chunks for line in lines) == 1


@pytest.mark.parametrize("label", ["Tax year 2023", "Schedule 1", "Part 2 income"])
def test_a_year_or_a_schedule_number_names_a_group(label: str) -> None:
    rows = [["Item", "Amount"], [f"\u00a7{label}"], *_items("short")]

    chunks = _sectioned_table_chunks(rows, cap=40)

    assert len(chunks) > 1
    assert all(_labels_above(chunks, item)[-1] == label for item, _ in _items("short"))


def test_rows_after_a_total_are_not_shown_as_part_of_its_group() -> None:
    rows = [["Item", "Amount"], ["\u00a7Long term", ""], *_items("long"), ["Total long term", "28.00"]]
    rows += _items("withheld")

    chunks = _sectioned_table_chunks(rows, cap=40)

    later = [lines for lines in chunks if lines[lines.index("| - | - |") + 1].startswith("| withheld")]
    assert later
    assert not any("Long term" in line for lines in later for line in lines)


@pytest.mark.parametrize(
    "heading",
    [
        ["\u00a7Long term", "\u00a7Report on Part II"],
        ["\u00a7Long term", "\u00a724,310.00"],
        ["Long term", "Date sold"],
        ["Short-term total", "9,999.00"],
        ["Net increase", "9,999.00"],
    ],
    ids=["marked-with-a-note", "marked-with-a-subtotal", "words-only", "a-total-that-says-so-last", "a-net-line"],
)
def test_a_later_heading_or_total_in_two_cells_ends_the_group(heading: list[str]) -> None:
    """The rows below belong to something else, or to no group: the earlier label must not be put over them."""
    rows = [["Item", "Amount"], ["\u00a7Short term", ""], *_items("short"), heading, *_items("later")]

    chunks = _sectioned_table_chunks(rows, cap=40)

    later = [lines for lines in chunks if lines[lines.index("| - | - |") + 1].startswith("| later")]
    assert later
    assert not any("Short term" in line for lines in later for line in lines)


def test_a_repeated_group_row_writes_its_label_once() -> None:
    rows = [["Item", "Amount"], ["\u00a7Short term"], *_items("short")]

    chunks = _sectioned_table_chunks(rows, cap=40)

    assert len(chunks) > 1
    assert all(sum(line.count("Short term") for line in lines) == 1 for lines in chunks[1:])


def test_a_long_note_marked_as_a_group_row_is_not_repeated() -> None:
    note = "Amounts under the limit are included here and are not shown again on any later page of this form"
    rows = [["Item", "Amount"], [f"\u00a7{note}"], *_items("short", 60)]

    chunks = _sectioned_table_chunks(rows, cap=200)

    assert len(chunks) > 1
    assert sum(note in line for lines in chunks for line in lines) == 1


@pytest.mark.parametrize("group", [[], [["\u00a7Short term", ""]]], ids=["no-group-row", "with-a-group-row"])
def test_a_table_docling_cuts_into_more_parts_than_rows_is_still_chunked(group: list[list[str]]) -> None:
    """A row that fits only without its line break is cut in pieces, which have no row to put a group above."""
    rows = [["h0", "h1"], *group, *[[f"r{i}c0", f"r{i}c1"] for i in range(3)]]

    for cap in range(12, 24):
        lines = [line for chunk in _sectioned_table_chunks(rows, cap, _NewlineTokenizer) for line in chunk]

        assert any("r2c1" in line for line in lines), cap


def test_group_row_that_leaves_no_room_for_a_row_is_not_repeated() -> None:
    label = " ".join(f"word{i}" for i in range(16))
    rows = [["Item", "Amount"], [f"\u00a7{label}", ""], *_items("short")]

    chunks = _sectioned_table_chunks(rows, cap=32)  # asserts the cap

    assert sum(label in line for lines in chunks for line in lines) == 1
    lines = [line for lines in chunks for line in lines]
    assert all(lines.count(f"| {item} | {amount} |") == 1 for item, amount in _items("short"))


class _NewlineTokenizer(WordTokenizer):
    """Counts each line break as a token, as some tokenizers do."""

    def count_tokens(self, text: str) -> int:
        return super().count_tokens(text) + text.count("\n")


def test_room_for_group_rows_never_makes_a_table_split_by_columns() -> None:
    """docling-core counts a row with its line break, and splits by columns if that is over its budget."""
    rows = [["Item", "Amount"], ["\u00a7Short term", ""], *_items("short"), ["\u00a7Long term", ""], *_items("long")]

    for cap in range(24, 40):
        lines = [line for chunk in _sectioned_table_chunks(rows, cap, _NewlineTokenizer) for line in chunk]

        assert all(lines.count(f"| {item} | {amount} |") == 1 for item, amount in _items("short") + _items("long")), cap


@pytest.mark.parametrize(
    "note",
    ["| Account total 55", "| note | detail | extra |", "| note | detail |"],
    ids=["no-closing-pipe", "more-columns", "same-columns"],
)
def test_footnote_that_starts_with_a_pipe_is_not_read_as_a_table_row(note: str) -> None:
    # A row wider than the cap makes the table be rewritten cell by cell
    rows = [["Payer", "Amount"], ["Bank " + "very long name " * 12, "100"]]
    tree = build_table_docling_json(rows, footnote=note)

    chunks = HybridDocumentChunker(WordTokenizer(max_tokens=24)).chunk_document(_document(tree))

    assert note in [line for chunk in chunks for line in chunk.content.split("\n")]


@pytest.mark.parametrize("opening", ["The amounts below", "| The amounts below"], ids=["plain", "pipe"])
def test_footnote_longer_than_the_cap_costs_the_table_no_column(opening: str) -> None:
    """docling-core would read it as a row too wide for the header, and split the table by columns."""
    note = opening + " " + " ".join(f"w{i}" for i in range(60))
    tree = build_table_docling_json([["Payer", "Amount"], ["Bank", "100"]], footnote=note)

    chunks = HybridDocumentChunker(WordTokenizer(max_tokens=32)).chunk_document(_document(tree))

    assert all(chunk.token_count is not None and chunk.token_count <= 32 for chunk in chunks)
    lines = "\n".join(chunk.content for chunk in chunks).split("\n")
    assert "| Payer | Amount |" in lines
    assert "| Bank | 100 |" in lines
    assert set(note.split()) <= set(" ".join(lines).split())


@pytest.mark.parametrize("line_break", ["\r", "\r\n", "\x0c", "\u2028"], ids=["cr", "crlf", "form-feed", "u2028"])
def test_line_break_characters_in_a_cell_do_not_split_its_row(line_break: str) -> None:
    descriptions = [(" ".join([f"a{i}"] * (i % 5 + 1)), " ".join([f"b{i}"] * (i % 3 + 1))) for i in range(20)]
    rows = [["Payer", "Description", "Amount"]]
    rows += [[f"bank{i}", first + line_break + second, f"amount{i}"] for i, (first, second) in enumerate(descriptions)]

    lines = "\n".join(_table_chunks(rows, cap=40)).split("\n")

    for i, (first, second) in enumerate(descriptions):
        assert f"| bank{i} | {first} {second} | amount{i} |" in lines


@pytest.mark.parametrize("columns", [1, 50])
def test_one_row_table_wider_than_the_cap_is_split_between_words(columns: int) -> None:
    words = [f"word{i}" for i in range(50)]
    row = [" ".join(words)] if columns == 1 else words

    chunks = _table_chunks([row], cap=16)

    assert " ".join(chunks).split() == ["Schedule", *words] or [w for c in chunks for w in c.split()[1:]] == words
    assert all("|" not in chunk for chunk in chunks)


def test_caption_is_kept_when_its_picture_shares_a_chunk_with_a_table() -> None:
    """A list group is one chunk, split item by item, and a caption is empty when serialized on its own."""
    doc = blank_docling(pages=1)
    group = doc.add_list_group()
    doc.add_list_item(sentence_block("item", 10), parent=group, prov=page_prov(1))
    picture = doc.add_picture(parent=group, prov=page_prov(1))
    for label, texts in (("caption", picture.captions), ("footnote", picture.footnotes)):
        texts.append(doc.add_text(label=label, text=f"the {label}", parent=picture, prov=page_prov(1)).get_ref())
    cells = [
        TableCell(
            text=f"r{row}c{col}",
            start_row_offset_idx=row,
            end_row_offset_idx=row + 1,
            start_col_offset_idx=col,
            end_col_offset_idx=col + 1,
            column_header=row == 0,
        )
        for row in range(8)
        for col in range(2)
    ]
    doc.add_table(data=TableData(num_rows=8, num_cols=2, table_cells=cells), parent=group, prov=page_prov(1))

    text = "\n".join(content for content, _, _, _ in _cited(doc, cap=16))

    assert text.count("the caption") == 1
    assert text.count("the footnote") == 1
    assert all(f"| r{row}c0 | r{row}c1 |" in text for row in range(8))


def test_chunk_that_cannot_be_brought_under_the_cap_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """If re-splitting keeps producing over-cap text, fail instead of emitting an over-cap chunk."""

    def stubborn_segment(self: HybridChunker, doc_chunk: Any, available_length: int, doc_serializer: Any) -> list[str]:
        return [" ".join(["word"] * 200)]

    monkeypatch.setattr(HybridChunker, "segment", stubborn_segment)
    document = _document(build_large_table_docling_json(rows=40, cols=3, heading_words=7))
    chunker = HybridDocumentChunker(WordTokenizer(max_tokens=64))
    with pytest.raises(ChunkingError, match="cannot be split under"):
        chunker.chunk_document(document)


def test_over_long_heading_is_dropped_and_logged_without_text(caplog: pytest.LogCaptureFixture) -> None:
    document = _document(build_long_heading_docling_json(heading_words=40))
    with caplog.at_level(logging.WARNING, logger="data_ingestor.chunking.hybrid_chunker"):
        chunks = HybridDocumentChunker(WordTokenizer(max_tokens=32)).chunk_document(document)

    assert chunks
    assert all(chunk.token_count is not None and chunk.token_count <= 32 for chunk in chunks)
    assert all(chunk.metadata["section_title"] is None for chunk in chunks)
    assert "lost their headings" in caplog.text
    assert "head0" not in caplog.text  # the chunk text docling quotes is not forwarded


def test_unrelated_warnings_from_the_chunker_are_still_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    def noisy_chunk(self: HybridChunker, dl_doc: Any, **_: Any):
        warnings.warn("something else", UserWarning, stacklevel=1)
        return iter(())

    monkeypatch.setattr(HybridChunker, "chunk", noisy_chunk)
    chunker = HybridDocumentChunker(WordTokenizer())
    document = _document()
    with pytest.warns(UserWarning, match="something else"):
        chunker.chunk_document(document)


def test_unexpected_chunk_type_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def foreign_chunk(self: HybridChunker, dl_doc: Any, **_: Any):
        return iter([BaseChunk(text="x", meta=BaseMeta())])

    monkeypatch.setattr(HybridChunker, "chunk", foreign_chunk)
    chunker = HybridDocumentChunker(WordTokenizer())
    document = _document()
    with pytest.raises(ChunkingError, match="Unexpected chunk type"):
        chunker.chunk_document(document)


def test_split_chunk_reports_the_whole_page_range_of_its_items() -> None:
    """A chunk merged from items on two pages cites both pages."""
    document = _document(build_multi_page_section_docling_json())
    chunks = HybridDocumentChunker(WordTokenizer(max_tokens=128)).chunk_document(document)
    assert len(chunks) == 1
    assert (chunks[0].metadata["page_start"], chunks[0].metadata["page_end"]) == (1, 2)


def _cited(doc: DoclingDocument, cap: int = 64) -> list[tuple[str, int, int, list[str]]]:
    """Text, page range and section hierarchy of every chunk."""
    chunks = HybridDocumentChunker(WordTokenizer(max_tokens=cap)).chunk_document(_document(doc.export_to_dict()))
    assert all(chunk.token_count is not None and chunk.token_count <= cap for chunk in chunks)
    return [(c.content, c.start_page, c.end_page, c.metadata["section_hierarchy"]) for c in chunks]


def test_list_items_have_their_own_markers_and_no_others() -> None:
    """An invented number would read as a clause number of the document; a dropped tick changes the answer."""
    doc = blank_docling(pages=1)
    group = doc.add_list_group()
    for marker, text in (
        ("1.", "The trustee distributes income."),
        ("", "(a) First to the spouse."),
        ("", "(b) Then to the children."),
        ("\u2713", "Federal return"),
        ("\u2717", "State return"),
        ("\uf0b7", "Word bullet"),
        ("\u2022", "plain bullet"),
        ("\u25cf", "Chosen option"),
        # Word's glyphs, as a PDF's text holds them
        ("\uf06e", "square bullet"),
        ("\uf0fc", "ticked"),
        ("\uf0a8", "not ticked"),
    ):
        doc.add_list_item(text=text, marker=marker, parent=group, prov=page_prov(1))

    text = "\n".join(content for content, _, _, _ in _cited(doc))

    assert text.splitlines() == [
        "1. The trustee distributes income.",
        "(a) First to the spouse.",
        "(b) Then to the children.",
        "\u2713 Federal return",
        "\u2717 State return",
        "- Word bullet",
        "- plain bullet",
        "\u25cf Chosen option",
        "\u25a0 square bullet",
        "\u2713 ticked",
        "\u2610 not ticked",
    ]


@pytest.mark.parametrize(
    ("items", "cell"),
    [
        ([("", "5"), ("", "000")], "\u2022 5 \u2022 000"),
        ([("\u2022", "$1,000"), ("\uf0b7", "$2,000")], "\u2022 $1,000 \u2022 $2,000"),
        ([("\u2713", "Federal"), ("\u2717", "State")], "\u2713 Federal \u2717 State"),
    ],
    ids=["no-markers", "bullets", "ticks"],
)
def test_list_items_in_a_table_cell_stay_apart(items: list[tuple[str, str]], cell: str) -> None:
    """A cell is one line: values must not run together, and a dash would make an amount look negative."""
    doc = blank_docling(pages=1)
    table = doc.add_table(data=TableData(num_rows=2, num_cols=1, table_cells=[]), prov=page_prov(1))
    group = doc.add_list_group(parent=table)
    for marker, text in items:
        doc.add_list_item(text=text, marker=marker, parent=group, prov=page_prov(1))
    header = TableCell(
        text="Amounts",
        start_row_offset_idx=0,
        end_row_offset_idx=1,
        start_col_offset_idx=0,
        end_col_offset_idx=1,
        column_header=True,
    )
    rich = RichTableCell(
        text="",
        ref=group.get_ref(),
        start_row_offset_idx=1,
        end_row_offset_idx=2,
        start_col_offset_idx=0,
        end_col_offset_idx=1,
    )
    table.data.table_cells = [header, rich]

    text = "\n".join(content for content, _, _, _ in _cited(doc))

    assert f"| {cell} |" in text, text


def test_text_inside_a_picture_reaches_a_chunk_with_its_page() -> None:
    doc = blank_docling(pages=2)
    heading = doc.add_heading("Wages", prov=page_prov(1))
    doc.add_text(label="text", text="before the picture", parent=heading, prov=page_prov(1))
    picture = doc.add_picture(parent=heading, prov=page_prov(2))
    doc.add_text(label="text", text="wages 50000", parent=picture, prov=page_prov(2))
    doc.add_text(label="caption", text="scanned stub", parent=picture, prov=page_prov(2))

    assert _cited(doc) == [("Wages\nbefore the picture\nwages 50000\nscanned stub", 1, 2, ["Wages"])]


@pytest.mark.parametrize("cap", [8, 64])
def test_picture_with_caption_and_footnote_keeps_both(cap: int) -> None:
    doc = blank_docling(pages=1)
    caption = doc.add_text(label="caption", text=sentence_block("caption", 6), prov=page_prov(1))
    footnote = doc.add_text(label="footnote", text=sentence_block("footnote", 6), prov=page_prov(1))
    picture = doc.add_picture(prov=page_prov(1), caption=caption)
    picture.footnotes.append(footnote.get_ref())

    words = " ".join(text for text, _, _, _ in _cited(doc, cap=cap)).split()

    assert words == f"{caption.text} {footnote.text}".split()


def _add_floating_item(doc: DoclingDocument, kind: str) -> FloatingItem:
    graph = GraphData(cells=[GraphCell(label=GraphCellLabel.KEY, cell_id=0, text="Payer", orig="Payer")], links=[])
    cell = TableCell(
        text="Payer",
        start_row_offset_idx=0,
        end_row_offset_idx=1,
        start_col_offset_idx=0,
        end_col_offset_idx=1,
    )
    if kind == "table":
        return doc.add_table(data=TableData(num_rows=1, num_cols=1, table_cells=[cell]), prov=page_prov(1))
    if kind == "code":
        return doc.add_code(text="total = 1", prov=page_prov(1))
    if kind == "picture":
        return doc.add_picture(prov=page_prov(1))
    if kind == "key_value":
        return doc.add_key_values(graph=graph, prov=page_prov(1))
    return doc.add_form(graph=graph, prov=page_prov(1))


@pytest.mark.parametrize("kind", ["table", "code", "picture", "key_value", "form"])
def test_caption_and_footnote_of_any_figure_or_region_reach_a_chunk_once(kind: str) -> None:
    doc = blank_docling(pages=1)
    caption = doc.add_text(label="caption", text="the caption", prov=page_prov(1))
    footnote = doc.add_text(label="footnote", text="the footnote", prov=page_prov(1))
    item = _add_floating_item(doc, kind)
    item.captions.append(caption.get_ref())
    item.footnotes.append(footnote.get_ref())

    text = "\n".join(content for content, _, _, _ in _cited(doc))

    assert text.count("the caption") == 1
    assert text.count("the footnote") == 1


def test_heading_inside_a_picture_does_not_title_the_text_after_it() -> None:
    doc = blank_docling(pages=1)
    heading = doc.add_heading("Findings", prov=page_prov(1))
    picture = doc.add_picture(parent=heading, prov=page_prov(1))
    doc.add_heading("Chart label", parent=picture, prov=page_prov(1))
    doc.add_text(label="text", text="after the picture", parent=heading, prov=page_prov(1))

    assert _cited(doc) == [("Findings\nChart label\nafter the picture", 1, 1, ["Findings"])]


def test_heading_followed_by_a_heading_of_the_same_level_reaches_a_chunk() -> None:
    doc = blank_docling(pages=4)
    doc.add_title("Letter", prov=page_prov(1))
    doc.add_heading("Taxpayer: Example Person", prov=page_prov(2))
    doc.add_heading("Signature", prov=page_prov(3))
    doc.add_text(label="text", text="signed body", prov=page_prov(4))

    # The heading-only chunk cites its own page, not the page of the title above it
    assert _cited(doc) == [
        ("Letter\nTaxpayer: Example Person", 2, 2, ["Letter", "Taxpayer: Example Person"]),
        ("Letter\nSignature\nsigned body", 4, 4, ["Letter", "Signature"]),
    ]


def test_headings_without_body_text_cite_their_own_pages() -> None:
    doc = blank_docling(pages=3)
    doc.add_heading("Signature", prov=page_prov(1))
    doc.add_heading("Signature", prov=page_prov(3))
    assert _cited(doc) == [("Signature", 1, 3, ["Signature"])]

    doc = blank_docling(pages=2)
    doc.add_title("Cover", prov=page_prov(1))
    doc.add_heading("Total due 1234", prov=page_prov(2))
    assert _cited(doc) == [("Cover\nTotal due 1234", 2, 2, ["Cover", "Total due 1234"])]


def test_blank_heading_does_not_move_the_page_of_the_heading_above_it() -> None:
    doc = blank_docling(pages=3)
    doc.add_title("Cover letter", prov=page_prov(1))
    doc.add_heading("", prov=page_prov(2))
    doc.add_heading("Next", prov=page_prov(3))
    doc.add_text(label="text", text="body", prov=page_prov(3))

    # The first chunk holds nothing but the title
    assert _cited(doc) == [
        ("Cover letter", 1, 1, ["Cover letter", ""]),
        ("Cover letter\nNext\nbody", 3, 3, ["Cover letter", "Next"]),
    ]


def test_heading_holding_only_an_empty_text_counts_as_blank() -> None:
    doc = blank_docling(pages=3)
    doc.add_title("Cover letter", prov=page_prov(1))
    empty = doc.add_heading("", prov=page_prov(2))
    doc.add_text(label="text", text="", parent=empty, prov=page_prov(2))
    doc.add_heading("Next", prov=page_prov(3))
    doc.add_text(label="text", text="body", prov=page_prov(3))

    text, first_page, last_page, _ = _cited(doc)[0]

    assert (text, first_page, last_page) == ("Cover letter", 1, 1)


def test_heading_without_body_that_outlasts_the_cap_is_split_not_dropped() -> None:
    title, heading = sentence_block("title", 10), sentence_block("head", 100)
    doc = blank_docling(pages=2)
    doc.add_title(title, prov=page_prov(1))
    doc.add_heading(heading, prov=page_prov(2))

    chunks = _cited(doc, cap=32)

    assert all(text.strip() for text, _, _, _ in chunks)
    assert " ".join(text for text, _, _, _ in chunks).split() == f"{title} {heading}".split()
    assert {(start, end) for _, start, end, _ in chunks} == {(2, 2)}


def test_blank_headings_and_text_make_no_chunk() -> None:
    doc = blank_docling(pages=1)
    doc.add_heading("", prov=page_prov(1))
    doc.add_heading("", level=2, prov=page_prov(1))
    doc.add_text(label="text", text="   ", prov=page_prov(1))
    assert _cited(doc) == []


_GUARD_LOGGER = "data_ingestor.chunking.hybrid_chunker"


def test_text_that_reaches_no_chunk_is_reported_by_count_only(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Whatever docling-core loses, the run says so without quoting the document."""
    monkeypatch.setattr(HybridChunker, "chunk", lambda self, dl_doc, **_: iter(()))
    with caplog.at_level(logging.WARNING, logger=_GUARD_LOGGER):
        HybridDocumentChunker(WordTokenizer()).chunk_document(_document())

    assert [record.getMessage() for record in caplog.records] == [
        "Document doc-1: 8 text item(s) and 1 table(s) have text that is in no chunk",
    ]


def test_heading_dropped_for_the_token_cap_is_reported(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=_GUARD_LOGGER):
        HybridDocumentChunker(WordTokenizer(max_tokens=32)).chunk_document(
            _document(build_long_heading_docling_json(heading_words=40)),
        )

    assert "1 text item(s) and 0 table(s) have text that is in no chunk" in caplog.text
    assert "head0" not in caplog.text


def _awkward_tree() -> DoclingDocument:
    """Content that is split, repeated, nested or left out on purpose: none of it is missing."""
    doc = blank_docling(pages=2)
    doc.add_text(label="page_header", text="running header", prov=page_prov(1), content_layer=ContentLayer.FURNITURE)
    doc.add_text(label="page_footer", text="page 1", prov=page_prov(1), content_layer=ContentLayer.FURNITURE)
    rich_heading = doc.add_heading("", prov=page_prov(1))
    inline = doc.add_inline_group(parent=rich_heading)
    for text in ("Rich", "heading"):
        doc.add_text(label="text", text=text, parent=inline, prov=page_prov(1))
    doc.add_text(label="text", text=sentence_block("long", 100), prov=page_prov(1))
    bullets = doc.add_list_group()
    bullet = doc.add_list_item("", parent=bullets, prov=page_prov(1))
    inline = doc.add_inline_group(parent=bullet)
    for text in ("inline one", "inline two"):
        doc.add_text(label="text", text=text, parent=inline, prov=page_prov(1))
    doc.add_code("total = a | b", prov=page_prov(2))
    table = doc.add_table(data=TableData(num_rows=2, num_cols=2, table_cells=[]), prov=page_prov(2))
    cell_group = doc.add_group(parent=table, label=GroupLabel.UNSPECIFIED)
    doc.add_text(label="text", text="rich cell text", parent=cell_group, prov=page_prov(2))
    spans = [("Item | kind", 0, 0), ("Notes", 0, 1), (sentence_block("cell", 80), 1, 1)]
    cells: list[TableCell] = [
        TableCell(
            text=text,
            start_row_offset_idx=row,
            end_row_offset_idx=row + 1,
            start_col_offset_idx=col,
            end_col_offset_idx=col + 1,
            column_header=row == 0,
        )
        for text, row, col in spans
    ]
    rich = RichTableCell(
        text="rich cell text",
        ref=cell_group.get_ref(),
        start_row_offset_idx=1,
        end_row_offset_idx=2,
        start_col_offset_idx=0,
        end_col_offset_idx=1,
    )
    table.data.table_cells = [*cells, rich]
    return doc


def test_complete_chunking_reports_nothing(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger=_GUARD_LOGGER):
        chunks = _cited(_awkward_tree(), cap=32)
        _chunks()

    assert chunks
    assert not caplog.records
    assert "running header" not in "".join(text for text, _, _, _ in chunks)  # furniture is left out


def test_formula_that_was_not_decoded_keeps_the_recognised_text() -> None:
    doc = blank_docling(pages=1)
    doc.add_formula(text="", orig="E = mc2", prov=page_prov(1))
    doc.add_text(label="text", text="body", prov=page_prov(1))

    assert _cited(doc) == [("$$E = mc2$$\nbody", 1, 1, [])]


@pytest.mark.parametrize("add", ["add_key_values", "add_form"])
def test_key_value_and_form_regions_keep_their_text(add: str, caplog: pytest.LogCaptureFixture) -> None:
    cells = [
        GraphCell(label=label, cell_id=number, text=text, orig=text)
        for number, (label, text) in enumerate(
            [(GraphCellLabel.KEY, "Wages"), (GraphCellLabel.VALUE, "50000"), (GraphCellLabel.KEY, "Box 12")],
        )
    ]
    link = GraphLink(label=GraphLinkLabel.TO_VALUE, source_cell_id=0, target_cell_id=1)
    doc = blank_docling(pages=1)
    getattr(doc, add)(graph=GraphData(cells=cells, links=[link]), prov=page_prov(1))

    with caplog.at_level(logging.WARNING, logger=_GUARD_LOGGER):
        chunks = _cited(doc)

    assert chunks == [("Wages: 50000\nBox 12", 1, 1, [])]
    assert not caplog.records


def _offline_tokenizer() -> PreTrainedTokenizerFast:
    backend = Tokenizer(WordLevel({"[UNK]": 0, "hello": 1, "world": 2}, "[UNK]"))
    backend.pre_tokenizer = Whitespace()
    return PreTrainedTokenizerFast(tokenizer_object=backend)


def test_load_tokenizer_forwards_name_and_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_from_pretrained(name: str, revision: str | None = None) -> PreTrainedTokenizerFast:
        seen.update(name=name, revision=revision)
        return _offline_tokenizer()

    monkeypatch.setattr(AutoTokenizer, "from_pretrained", fake_from_pretrained)

    tokenizer = load_tokenizer("org/model", max_tokens=128, revision="abc123")

    assert seen == {"name": "org/model", "revision": "abc123"}
    assert tokenizer.get_max_tokens() == 128
    assert tokenizer.count_tokens("hello world") == 2


def test_from_settings_builds_a_chunker_with_the_configured_tokenizer(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_from_pretrained(name: str, revision: str | None = None) -> PreTrainedTokenizerFast:
        seen.update(name=name, revision=revision)
        return _offline_tokenizer()

    monkeypatch.setattr(AutoTokenizer, "from_pretrained", fake_from_pretrained)
    settings = Settings(chunk_tokenizer="org/model", chunk_tokenizer_revision="rev1", chunk_max_tokens=64)

    chunker = HybridDocumentChunker.from_settings(settings)

    assert seen == {"name": "org/model", "revision": "rev1"}
    assert chunker._tokenizer.get_max_tokens() == 64


def test_package_exports_are_lazy_but_resolve() -> None:
    assert HybridDocumentChunker is hybrid_chunker.HybridDocumentChunker
    with pytest.raises(AttributeError):
        _ = chunking.does_not_exist


def test_importing_the_package_does_not_load_transformers() -> None:
    code = "import sys, data_ingestor.chunking; sys.exit(1 if 'transformers' in sys.modules else 0)"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, check=False)  # noqa: S603
    assert result.returncode == 0, result.stderr.decode()[-500:]
