"""Structure-aware chunking with docling-core HybridChunker.

Chunks follow the document tree (headings, tables, lists), are split further
when they exceed the token budget, and merge small neighbours. Token counts use
a Hugging Face tokenizer chosen by the consuming application, so the cap is a
real cap for the embedder that application will run. This stage never embeds and
does not record an embedding model: that belongs to the consumer.

Importing this module loads docling-core and transformers, which takes seconds.
``data_ingestor.chunking`` therefore re-exports it lazily.
"""

import logging
import re
import unicodedata
import warnings
from itertools import accumulate, pairwise
from typing import Any, Self, cast

from docling_core.transforms.chunker.hierarchical_chunker import (
    ChunkingDocSerializer,
    ChunkingSerializerProvider,
    DocChunk,
)
from docling_core.transforms.chunker.hybrid_chunker import HybridChunker
from docling_core.transforms.chunker.line_chunker import LineBasedTokenChunker
from docling_core.transforms.chunker.tokenizer.base import BaseTokenizer
from docling_core.transforms.chunker.tokenizer.huggingface import HuggingFaceTokenizer
from docling_core.transforms.serializer.base import BaseDocSerializer, SerializationResult
from docling_core.transforms.serializer.common import create_ser_result
from docling_core.transforms.serializer.markdown import (
    MARKDOWN_SEPARATOR_ROW_RE,
    MarkdownFormSerializer,
    MarkdownKeyValueSerializer,
    MarkdownParams,
    MarkdownTableSerializer,
    OrigListItemMarkerMode,
)
from docling_core.types.doc import (
    DocItem,
    DocItemLabel,
    DoclingDocument,
    FloatingItem,
    FormItem,
    FormulaItem,
    GraphLinkLabel,
    ImageRefMode,
    KeyValueItem,
    ListItem,
    NodeItem,
    SectionHeaderItem,
    TableCell,
    TableData,
    TableItem,
    TextItem,
    TitleItem,
)
from transformers import AutoTokenizer

from data_ingestor.conversion.docling_mapper import TREE_ERRORS
from data_ingestor.core.config import Settings
from data_ingestor.core.exceptions import ChunkingError, UnsupportedDocumentError
from data_ingestor.core.metadata_keys import DOCLING_JSON_KEY
from data_ingestor.core.models import Chunk, Document

logger = logging.getLogger(__name__)

# Document-level fields copied onto every chunk. Values come from Document.metadata.
DOCUMENT_METADATA_FIELDS = (
    "sha256",
    "entity_id",
    "document_type",
    "category",
    "is_confidential",
    "consent_on_file",
    "title",
    "document_date",
)

# Fields whose absence must stop chunking: a missing consent or confidentiality flag
# must never become a silent None that a downstream filter reads as "not restricted".
_REQUIRED_TEXT_FIELDS = ("sha256", "entity_id")
_REQUIRED_FLAG_FIELDS = ("is_confidential", "consent_on_file")

# List markers that say nothing but "item", written as a dash. Filled and empty circles and boxes are not
# among them: forms use those to show what was chosen
_PLAIN_BULLETS = frozenset("*+\u2022\u2023\u2043\u2219\u25e6\u00b7\uf0a7\uf0b7")
# Word's other bullets reach a PDF's text as private-use characters, which show as nothing readable
_WORD_BULLETS = {
    "\uf06e": "\u25a0",  # black square
    "\uf076": "\u2756",  # four diamonds
    "\uf0d8": "\u27a2",  # arrowhead
    "\uf0e0": "\u2192",  # arrow
    "\uf0fc": "\u2713",  # tick
    "\uf0a8": "\u2610",  # empty box
}

_MAX_RESPLIT_ATTEMPTS = 3
_MAX_ROWS_ABOVE_HEADER = 2  # title rows above the first marked row that are taken into the header
# Numbers that name something in a label and are no amount: a form, schedule, part or section, and a year where
# the label is nothing but years or says that it is one
_NAMING_NUMBER_RE = re.compile(r"\b(?:form|schedule|part|section)\s+\d+\b", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b(?:19|20)\d\d\b")
_YEAR_WORD_RE = re.compile(r"\b(?:year|tax|fy)\b", re.IGNORECASE)
# A total, or a line that closes what is above it
_TOTAL_RE = re.compile(r"\b(?:sub)?totals?\b|^\W*(?:balance|net)\b", re.IGNORECASE)
_MAX_GROUP_LABEL = 80  # characters; a longer "label" is a note
_MAX_GROUP_ROWS = 3  # a group and its subgroups
_GROUP_SHARE = 4  # the group rows may take this fraction of a part's room, at most
# docling-core warns with this text when headings or captions outlast the token budget.
# The warning also quotes the chunk text, so it is recorded and logged without the text.
_HEADINGS_DROPPED_MARKER = "Headers and captions for this chunk are longer"

_ChunkPiece = tuple[DocChunk, str, int]  # docling chunk, contextualized text, token count


# #ASSUME: The hub is reachable and the revision still resolves; with no revision the hub's
# default branch is followed and can change chunk boundaries between runs
# #VERIFY: Pin the revision (chunk_tokenizer_revision) wherever boundaries must be reproducible;
# tests/unit/test_hybrid_chunker.py covers loading with and without the hub
def load_tokenizer(name: str, max_tokens: int, revision: str | None = None) -> BaseTokenizer:
    """Load the Hugging Face tokenizer used to size chunks.

    Pass the tokenizer of the embedding model the consuming application will use.
    """
    return HuggingFaceTokenizer(
        tokenizer=AutoTokenizer.from_pretrained(name, revision=revision),
        max_tokens=max_tokens,
    )


class _CappedTokenizer(BaseTokenizer):
    """View of another tokenizer with a smaller token cap, used to re-split over-cap chunks."""

    base: BaseTokenizer
    cap: int

    def count_tokens(self, text: str) -> int:
        return self.base.count_tokens(text)

    def get_max_tokens(self) -> int:
        return self.cap

    def get_tokenizer(self) -> Any:
        return self.base.get_tokenizer()


def _graph_result(item: KeyValueItem | FormItem) -> SerializationResult:
    """Write the cells of a key-value or form region as "key: value" lines.

    docling-core has no Markdown form for them and puts an HTML comment in their place.
    """
    texts = {cell.cell_id: cell.text for cell in item.graph.cells}
    values: dict[int, list[str]] = {}
    for link in item.graph.links:
        if link.label == GraphLinkLabel.TO_VALUE:
            values.setdefault(link.source_cell_id, []).append(texts[link.target_cell_id])
    linked = {link.target_cell_id for link in item.graph.links if link.label == GraphLinkLabel.TO_VALUE}
    lines = [
        f"{text}: {', '.join(values[number])}" if number in values else text
        for number, text in texts.items()
        if number in values or number not in linked
    ]
    return create_ser_result(text="\n".join(line for line in lines if line.strip()), span_source=item)


class _KeyValueSerializer(MarkdownKeyValueSerializer):
    def serialize(self, *, item: KeyValueItem, **_: Any) -> SerializationResult:
        return _graph_result(item)


class _FormSerializer(MarkdownFormSerializer):
    def serialize(self, *, item: FormItem, **_: Any) -> SerializationResult:
        return _graph_result(item)


class _DocSerializer(ChunkingDocSerializer):
    """ChunkingDocSerializer that does not leave out the caption or footnotes of a figure, table or region.

    docling-core skips those texts in its pass over the tree and leaves them to the item that holds them,
    which does not write them for key-value and form regions, nor, in 2.104.0, any item's footnotes.
    """

    def serialize(self, *, item: NodeItem | None = None, **kwargs: Any) -> SerializationResult:
        """Serialize a node, adding the caption and footnotes where its serializer wrote none."""
        result = super().serialize(item=item, **kwargs)
        if not isinstance(item, FloatingItem):
            return result
        written = {span.item.self_ref for span in result.spans}
        parts = [result]
        if item.captions and written.isdisjoint(ref.cref for ref in item.captions):
            parts.insert(0, self.serialize_captions(item=item, **kwargs))
        if item.footnotes and written.isdisjoint(ref.cref for ref in item.footnotes):
            parts.append(self.serialize_footnotes(item=item, **kwargs))
        if len(parts) == 1:
            return result
        return create_ser_result(text="\n\n".join(part.text for part in parts if part.text), span_source=parts)


class _ChunkSerializerProvider(ChunkingSerializerProvider):
    """docling-core's chunking serializer, with tables written as Markdown and no placeholders.

    The default table serializer writes "row, column = value" text, which drops the first column's
    header, reads the first cell of a one-column table as the label of every value, and leaves a value
    without a column label when the first row does not name its row.
    """

    def get_serializer(self, doc: DoclingDocument) -> BaseDocSerializer:
        """Return the serializer for one document."""
        params = MarkdownParams(
            image_mode=ImageRefMode.PLACEHOLDER,
            image_placeholder="",
            escape_underscores=False,
            escape_html=False,
            compact_tables=True,
            traverse_pictures=True,  # OCR text of scanned or misclassified regions sits under pictures
            # #CRITICAL: Data Integrity: by default an item without a marker gets a dash or a number counted
            # from its place, so "(a)" under clause 1 read "2. (a)", and a tick or cross marker became a dash
            # #VERIFY: tests/unit/test_hybrid_chunker.py::test_list_items_have_their_own_markers_and_no_others
            ensure_valid_list_item_marker=False,
            orig_list_item_marker_mode=OrigListItemMarkerMode.ALWAYS,
        )
        return _DocSerializer(
            doc=doc,
            table_serializer=MarkdownTableSerializer(),
            key_value_serializer=_KeyValueSerializer(),
            form_serializer=_FormSerializer(),
            params=params,
        )


def _split_table_text(text: str) -> tuple[list[str], str, str, list[str], list[str]]:
    """Split serialized table text: lines before the header, header, separator, data rows, lines after them.

    Without a header and separator row, every line counts as coming before the header.
    """
    lines = text.split("\n")
    for index in range(1, len(lines)):
        if MARKDOWN_SEPARATOR_ROW_RE.match(lines[index]) and lines[index - 1].startswith("|"):
            # The rows are unbroken; footnotes follow a blank line and may themselves start with "|"
            end = index + 1
            while end < len(lines) and lines[end].startswith("|"):
                end += 1
            return lines[: index - 1], lines[index - 1], lines[index], lines[index + 1 : end], lines[end:]
    return lines, "", "", [], []


def _cells(row: str) -> list[str]:
    # The serializer escapes pipes inside cells, so every "|" here is a cell boundary
    return [cell.strip() for cell in row[1:-1].split("|")]


def _labelled_cells(before: list[str], header: str, data: list[str], after: list[str]) -> list[tuple[str, str]]:
    """Rewrite table rows as (label prefix, value) lines, one per cell; other lines keep no prefix."""
    names = _cells(header) if header else []
    rows = [_cells(line) for line in data]
    named = {column for cells in rows for column, value in enumerate(cells) if value}
    lines = [("", line) for line in before]
    # A column with no value under it must not take its header text with it
    lines += [("", name) for column, name in enumerate(names) if column not in named]
    for cells in rows:
        for column, value in enumerate(cells):
            if not value:
                continue
            labels = ", ".join(part for part in (cells[0] if column else "", names[column]) if part)
            lines.append((f"{labels} = " if labels else "", value))
    lines += [("", line) for line in after]
    return [(prefix, value) for prefix, value in lines if value.strip()]


# #CRITICAL: Data Integrity: the row section flags come from a model. A repeated row must hold no value, and
# rows must never be put under another group than the one above them
# #VERIFY: tests/unit/test_hybrid_chunker.py::test_marked_row_with_a_value_beside_its_label_is_not_repeated and
# ::test_row_the_model_may_have_missed_as_a_group_ends_the_group_above_it
def _heads_group(cell: TableCell, text: str) -> bool:
    """Whether a cell that is alone in its row names a group of the rows under it, and holds no value."""
    rest = _NAMING_NUMBER_RE.sub("", text)
    if _YEAR_WORD_RE.search(text) or not any(char.isalpha() for char in text):
        rest = _YEAR_RE.sub("", rest)
    return (
        cell.row_section
        and not cell.column_header
        and cell.row_span == 1
        and cell.start_col_offset_idx == 0
        and len(text) <= _MAX_GROUP_LABEL
        and not _TOTAL_RE.search(text)
        and not any(char.isdigit() or unicodedata.category(char) == "Sc" for char in rest)
    )


def _once(row: str) -> str:
    """A group row with its label written once: the serializer writes a spanning cell into each column it covers."""
    cells = _cells(row)
    label = next(cell for cell in cells if cell)
    return "| " + " | ".join([label, *[""] * (len(cells) - 1)]) + " |"


def _may_head(cells: list[TableCell], texts: list[str]) -> bool:
    """Whether a row of several texts may head the rows under it: a cell marked as a heading, or no number."""
    marked = any(cell.row_section or cell.column_header for cell in cells)
    return marked or (bool(texts) and not any(char.isdigit() for text in texts for char in text))


def _group_rows(table: TableData, rows: list[str]) -> list[list[str]]:
    """For each data row of a table, the group rows ("2023") that a part starting at that row must repeat.

    Group rows with nothing between them are kept together, as a group and its subgroup. The table model
    gives them no level, so a later group row replaces them all. A row that may head something else ends the
    group: one with a single text or with no number, or one the model marked as a heading. So does a total.
    """
    grid = table.grid
    group: list[str] = []
    above: list[list[str]] = []
    after_group_row = False
    for line, cells in zip(rows, grid[len(grid) - len(rows) :], strict=False):
        filled = {
            (cell.start_row_offset_idx, cell.start_col_offset_idx): (cell, text)
            for cell, text in zip(cells, _cells(line), strict=False)
            if text
        }
        texts = [text for text in _cells(line) if text]
        alone = next(iter(filled.values())) if len(filled) == 1 and len(set(texts)) == 1 else None
        is_group_row = alone is not None and table.num_cols > 1 and _heads_group(*alone)
        heading = alone is not None or _may_head([cell for cell, _ in filled.values()], texts)
        if heading and not (is_group_row and after_group_row):
            group = []
        above.append(group)
        if is_group_row:
            group = [*group, _once(line)][-_MAX_GROUP_ROWS:]
        elif texts and _TOTAL_RE.search(texts[0]):
            group = []  # what follows a total is not shown as part of its group
        after_group_row = is_group_row
    return above


def _repeat_group_rows(parts: list[str], separator: str, groups: list[list[str]]) -> list[str]:
    """Write above the first row of each part of a split table the group rows that head it.

    Parts that do not hold exactly the table's rows, one line each, are left as they are.
    """
    cut = [part.partition(f"\n{separator}\n") for part in parts]
    sizes = [len(body.rstrip("\n").split("\n")) for _, _, body in cut]
    if not all(mark for _, mark, _ in cut) or sum(sizes) != len(groups):
        return parts
    starts = accumulate(sizes, initial=0)
    return [
        head + mark + "".join(f"{line}\n" for line in groups[start]) + body
        for (head, mark, body), start in zip(cut, starts, strict=False)
    ]


class _ItemSerializer:
    """A document serializer for one item at a time, which also gives a caption or footnote its text.

    docling-core serializes those as empty on their own and leaves them to the item that holds them. When
    that item is not among the ones being split, its text would be lost.
    """

    def __init__(self, base: BaseDocSerializer, holders: list[DocItem]) -> None:
        self._base = base
        # Captions and footnotes that the serialization of an item in the chunk already writes
        self._held = {
            ref.cref
            for holder in holders
            if isinstance(holder, FloatingItem)
            for ref in (*holder.captions, *holder.footnotes)
        }

    def serialize(self, *, item: NodeItem) -> SerializationResult:
        result = self._base.serialize(item=item)
        if not result.text and isinstance(item, TextItem) and item.self_ref not in self._held:
            return create_ser_result(text=item.text, span_source=item)
        return result


class _LosslessChunker(HybridChunker):
    """HybridChunker that keeps table values with their labels and keeps headings that have no body.

    docling-core keeps rows whole under a repeated header. A row too wide for the budget is instead
    split into column groups, and only the first group keeps the row labels; a long caption makes it
    drop the header. Such a table is written as one "row label, column header = value" line per cell.
    """

    # #ASSUME: docling-core keeps passing every chunk of the tree through _split_by_doc_items first, and
    # that method uses nothing of the serializer but serialize(item=...)
    # #VERIFY: tests/unit/test_hybrid_chunker.py::test_picture_with_caption_and_footnote_keeps_both,
    # ::test_caption_is_kept_when_its_picture_shares_a_chunk_with_a_table and
    # ::test_heading_without_body_that_outlasts_the_cap_is_split_not_dropped
    def _split_by_doc_items(self, doc_chunk: DocChunk, doc_serializer: BaseDocSerializer) -> list[DocChunk]:
        """Split an over-cap chunk along item boundaries without losing text.

        docling-core rebuilds the text item by item here. A chunk that fits keeps the text it was
        serialized with.
        """
        if self._count_chunk_tokens(doc_chunk) <= self.max_tokens:
            return [doc_chunk]
        headings = doc_chunk.meta.headings
        if not doc_chunk.text and headings:
            # A heading with no body: docling-core would drop it and emit an empty chunk, so split it as text
            meta = doc_chunk.meta.model_copy(update={"headings": None})
            return [DocChunk(text=self.delim.join(headings), meta=meta)]
        per_item = _ItemSerializer(doc_serializer, doc_chunk.meta.doc_items)
        return super()._split_by_doc_items(doc_chunk, cast("BaseDocSerializer", per_item))

    # #ASSUME: docling-core keeps calling segment() for every over-budget table chunk
    # #VERIFY: tests/unit/test_hybrid_chunker.py::test_row_wider_than_the_cap_keeps_row_and_column_labels_on_every_value
    def segment(self, doc_chunk: DocChunk, available_length: int, doc_serializer: BaseDocSerializer) -> list[str]:
        """Split one over-budget chunk into text segments."""
        items = doc_chunk.meta.doc_items
        if len(items) != 1 or not isinstance(items[0], TableItem):
            return super().segment(doc_chunk, available_length, doc_serializer)

        before, header, separator, rows, after = _split_table_text(doc_chunk.text)
        # What docling-core repeats on every part: caption, header row and separator row
        prefix = "\n".join([*before, header, separator, ""])
        # With no data row, docling-core cuts the header row itself apart and repeats separator rows
        fits = bool(rows) and all(self.tokenizer.count_tokens(prefix + row) <= available_length for row in rows)
        if not header:
            return super().segment(doc_chunk, available_length, doc_serializer)
        if fits:
            # docling-core takes every line after the header for a row, so it would split the table by columns
            # (keeping only the first) to fit a long footnote. It gets the table alone.
            table = doc_chunk.model_copy(update={"text": "\n".join([*before, header, separator, *rows])})
            groups, room = self._groups_that_fit(items[0].data, rows, prefix, available_length)
            parts = super().segment(table, room, doc_serializer)
            if any(groups):
                parts = _repeat_group_rows(parts, separator, groups)
            return self._with_notes(parts, after, available_length)

        pieces: list[str] = []
        for labels, value in _labelled_cells(before, header, rows, after):
            line = f"{labels}{value}"
            if self.tokenizer.count_tokens(line + "\n") <= available_length:
                pieces.append(line)
                continue
            # A cell too long for one chunk repeats its labels on every part, unless they would fill half of it
            if self.tokenizer.count_tokens(labels) > available_length // 2:
                labels, value = "", line
            pieces += self._pack([value], available_length, prefix=labels)
        return [part.rstrip("\n") for part in self._pack([piece + "\n" for piece in pieces], available_length)]

    def _groups_that_fit(
        self,
        table: TableData,
        rows: list[str],
        prefix: str,
        available_length: int,
    ) -> tuple[list[list[str]], int]:
        """The group rows a part starting at each row repeats, and the room that leaves for the table.

        Group rows are repeated only where every row still fits beside the header and the longest of them.
        """
        groups = _group_rows(table, rows)
        sizes = [self.tokenizer.count_tokens("".join(f"{line}\n" for line in group)) for group in groups]
        share = available_length // _GROUP_SHARE
        groups = [group if size <= share else [] for group, size in zip(groups, sizes, strict=True)]
        room = available_length - max((size for size in sizes if size <= share), default=0)
        # Counted with the newline, as docling-core does: over the budget it would split the table by columns
        if any(self.tokenizer.count_tokens(f"{prefix}{row}\n") > room for row in rows):
            return [[]] * len(rows), available_length
        return groups, room

    def _with_notes(self, parts: list[str], after: list[str], available_length: int) -> list[str]:
        """Add the lines that follow a table to its parts: to the last one if they fit, else after it."""
        notes = [line for line in after if line.strip()]
        if not notes:
            return parts
        joined = "\n".join([parts[-1].rstrip("\n"), "", *notes])
        if self.tokenizer.count_tokens(joined) <= available_length:
            return [*parts[:-1], joined]
        packed = self._pack([note + "\n" for note in notes], available_length)
        return parts + [part.rstrip("\n") for part in packed]

    def _pack(self, lines: list[str], available_length: int, prefix: str = "") -> list[str]:
        packer = LineBasedTokenChunker(
            tokenizer=self.tokenizer,
            max_tokens_override=available_length,
            prefix=prefix,
            omit_prefix_on_overflow=False,
            serializer_provider=self.serializer_provider,
        )
        return packer.chunk_text(lines)


def _hybrid_chunker(tokenizer: BaseTokenizer, merge_peers: bool) -> HybridChunker:
    """Build the docling-core chunker with the table handling that suits this project."""
    return _LosslessChunker(
        tokenizer=tokenizer,
        merge_peers=merge_peers,
        repeat_table_header=True,
        always_emit_headings=True,
        serializer_provider=_ChunkSerializerProvider(),
    )


def _keep_undecoded_formulas(doc: DoclingDocument) -> None:
    """Give a formula that was not decoded its recognised text, instead of an HTML comment placeholder."""
    for item in doc.texts:
        if isinstance(item, FormulaItem) and not item.text.strip():
            item.text = item.orig


def _set_list_markers(doc: DoclingDocument) -> None:
    """Set each list item's marker to what a chunk should say, as the serializer writes markers as they are."""
    # A table cell's items are written on one line: with no mark between them "5" and "000" read as one number,
    # and a dash before an amount reads as a minus sign
    in_cells = {
        id(item)
        for table in doc.tables
        for item, _ in doc.iterate_items(root=table, traverse_pictures=True)
        if isinstance(item, ListItem)
    }
    for item in doc.texts:
        if not isinstance(item, ListItem):
            continue
        marker = _WORD_BULLETS.get(item.marker, item.marker)
        if id(item) in in_cells:
            item.marker = "\u2022" if not marker or marker in _PLAIN_BULLETS else marker
        else:
            item.marker = "-" if marker in _PLAIN_BULLETS else marker  # the Markdown bullet


def _demote_headings_in_pictures(doc: DoclingDocument) -> None:
    """Make headings found inside a picture plain text.

    They label parts of the picture; as headings they would also title the text that follows it.
    """
    inside = {
        id(item)
        for picture in doc.pictures
        for item, _ in doc.iterate_items(root=picture, traverse_pictures=True)
        if isinstance(item, TitleItem | SectionHeaderItem)
    }
    for index, item in enumerate(doc.texts):
        if id(item) in inside:
            doc.texts[index] = TextItem(**item.model_dump(exclude={"label", "level"}), label=DocItemLabel.TEXT)


def _joining_drops_text(rows: list[list[TableCell]]) -> bool:
    """Whether joining these rows into one header row would leave out a cell's text.

    docling-core joins them per column and skips a text equal to the one above it. That is right for a cell
    spanning several rows, and drops a value when two different cells hold the same text.
    """
    for column in zip(*rows, strict=False):
        filled = [cell for cell in column if cell.text.split()]
        for upper, lower in pairwise(filled):
            same_cell = (upper.start_row_offset_idx, upper.start_col_offset_idx) == (
                lower.start_row_offset_idx,
                lower.start_col_offset_idx,
            )
            if not same_cell and upper.text.split() == lower.text.split():
                return True
    return False


# #CRITICAL: Data Integrity: the column header flags come from a model and can mark data rows
# #VERIFY: tests/unit/test_hybrid_chunker.py::test_data_rows_marked_as_header_lose_no_value and
# ::test_split_table_repeats_column_names_when_row_0_is_not_marked
def _repair_table_headers(doc: DoclingDocument) -> None:
    """Change column header flags that would make docling-core lose cell values or column names.

    A Markdown table has one header row, so docling-core joins the marked rows into it, and writes an
    empty one (repeated on every part of a split table) when the marks start below row 0. Where the
    marked rows are not a usable header, only row 0 is kept as one.
    """
    for table in doc.tables:
        cells = table.data.table_cells
        marked = {cell.start_row_offset_idx for cell in cells if cell.column_header}
        if not marked:
            continue  # docling-core takes row 0
        first = last = min(marked)
        while last + 1 in marked:
            last += 1
        if (
            first > _MAX_ROWS_ABOVE_HEADER
            or last + 1 >= table.data.num_rows  # no data row would be left
            or _joining_drops_text(table.data.grid[: last + 1])
        ):
            for cell in cells:
                cell.column_header = cell.start_row_offset_idx == 0
        elif first:
            # Below title rows the first marked row holds the column names, and joins whole: with only
            # some cells marked docling-core would read it as data. Below any fuller row it may be data.
            titles_above = all(len({c.text for c in row if c.text.strip()}) <= 1 for row in table.data.grid[:first])
            upto = first if titles_above else first - 1
            for cell in cells:
                cell.column_header = cell.column_header or cell.start_row_offset_idx <= upto


def _use_plain_line_breaks(doc: DoclingDocument) -> None:
    """Write every line break as "\n", which the table serializer turns into a space.

    A carriage return or form feed left in a cell would split its row in two, and a split table would
    then part the values from their row label.
    """
    holders: list[TextItem | TableCell] = [*doc.texts]  # a rich cell keeps its text in items
    holders += [cell for table in doc.tables for cell in table.data.table_cells]
    for item in holders:
        item.text = "\n".join(item.text.splitlines())


def _squeeze(text: str) -> str:
    """Text without whitespace, which splitting and serializing are free to change."""
    return "".join(text.split())


def _unchunked_counts(doc: DoclingDocument, pieces: list[DocChunk]) -> tuple[int, int]:
    """Count the body text items and the tables that have text in no chunk.

    Text is compared, not item references: docling-core can list an item in a chunk and leave its text out.
    """
    # Split text is contiguous again once the parts are joined without the headings added to each
    body = _squeeze("".join(piece.text for piece in pieces))
    headings = _squeeze("\0".join(heading for piece in pieces for heading in piece.meta.headings or []))
    chunked = f"{body}\0{headings}"
    texts = tables = 0
    for item, _ in doc.iterate_items(traverse_pictures=True):  # body only: page headers and footers are left out
        if isinstance(item, TextItem):
            texts += _squeeze(item.text) not in chunked
        elif isinstance(item, TableItem):
            # Word by word: a long cell is repeated under its labels in parts, and pipes are escaped
            words = (word for cell in item.data.table_cells for word in cell.text.replace("|", "&#124;").split())
            tables += any(word not in chunked for word in words)
    return texts, tables


def _heading_level(item: object) -> int | None:
    """Level of a title (0) or section header; None for other items."""
    if isinstance(item, TitleItem):
        return 0
    return item.level if isinstance(item, SectionHeaderItem) else None


def _is_blank_heading(item: object, doc: DoclingDocument) -> bool:
    """A title or section header with no text of its own and no rich content under it."""
    if not isinstance(item, TitleItem | SectionHeaderItem) or item.text.strip():
        return False
    children = (child.resolve(doc) for child in item.children)
    return all(isinstance(child, TextItem) and not child.text.strip() for child in children)


# #CRITICAL: Citation Integrity: Every chunk must carry a page; a chunk without one is an error
# #VERIFY: tests/unit/test_hybrid_chunker.py::test_chunk_without_page_provenance_is_an_error
# #CRITICAL: Consent and confidentiality: chunks must never carry an unset flag or identity
# #VERIFY: tests/unit/test_hybrid_chunker.py::test_missing_or_invalid_document_metadata_is_an_error
class HybridDocumentChunker:
    """DocumentChunker backed by docling-core HybridChunker.

    Page ranges are taken from the source items of each chunk. When one item is split
    into several chunks, every part reports the item's full page range, so a split chunk
    can cite more pages than it contains text from.
    """

    def __init__(
        self,
        tokenizer: BaseTokenizer,
        merge_peers: bool = True,
    ) -> None:
        """Initialize the chunker.

        Args:
            tokenizer: Tokenizer carrying the token cap (see ``load_tokenizer``)
            merge_peers: Merge undersized sibling chunks
        """
        self._chunker = _hybrid_chunker(tokenizer, merge_peers=merge_peers)
        self._tokenizer = tokenizer

    @classmethod
    def from_settings(cls, settings: Settings, merge_peers: bool = True) -> Self:
        """Build a chunker from application settings (tokenizer, revision and token cap)."""
        tokenizer = load_tokenizer(
            settings.chunk_tokenizer,
            settings.chunk_max_tokens,
            revision=settings.chunk_tokenizer_revision,
        )
        return cls(tokenizer, merge_peers=merge_peers)

    def chunk_document(self, document: Document) -> list[Chunk]:
        """Chunk a Document produced by ``docling_json_to_document``.

        Raises:
            UnsupportedDocumentError: If nothing in the Docling tree has a page number
            ChunkingError: If required document metadata is missing or invalid, the
                Docling tree is missing or invalid, any chunk has no page, or a chunk
                cannot be brought under the token cap
        """
        self._require_document_metadata(document)
        docling_doc = self._load_tree(document)
        try:
            return self._chunk_tree(document, docling_doc)
        except TREE_ERRORS as exc:
            msg = f"Document {document.document_id} could not be chunked from its Docling tree: {type(exc).__name__}"
            # No cause: docling-core and pydantic messages can quote document text
            raise ChunkingError(msg) from None

    def _chunk_tree(self, document: Document, docling_doc: DoclingDocument) -> list[Chunk]:
        self._require_pages(docling_doc, document.document_id)
        chunks: list[Chunk] = []
        pieces: list[DocChunk] = []
        for dl_chunk in self._docling_chunks(docling_doc, document.document_id):
            for piece, text, token_count in self._within_cap(docling_doc, dl_chunk):
                if text.strip():  # blank headings and blank text items are not content
                    pieces.append(piece)
                    index = len(chunks)
                    chunks.append(self._to_chunk(document, docling_doc, piece, text, token_count, index=index))
        self._report_unchunked(docling_doc, pieces, document.document_id)
        return chunks

    @staticmethod
    def _report_unchunked(docling_doc: DoclingDocument, pieces: list[DocChunk], document_id: str) -> None:
        texts, tables = _unchunked_counts(docling_doc, pieces)
        if texts or tables:
            # Counts only: document text never goes to the log
            logger.warning(
                "Document %s: %d text item(s) and %d table(s) have text that is in no chunk",
                document_id,
                texts,
                tables,
            )

    @staticmethod
    def _require_document_metadata(document: Document) -> None:
        metadata = document.metadata
        invalid = [key for key in _REQUIRED_TEXT_FIELDS if not isinstance(metadata.get(key), str) or not metadata[key]]
        invalid += [key for key in _REQUIRED_FLAG_FIELDS if not isinstance(metadata.get(key), bool)]
        if invalid:
            msg = f"Document {document.document_id} has missing or invalid metadata: {', '.join(invalid)}"
            raise ChunkingError(msg)

    @staticmethod
    def _load_tree(document: Document) -> DoclingDocument:
        raw = document.metadata.get(DOCLING_JSON_KEY)
        if not raw:
            msg = f"Document {document.document_id} carries no Docling tree to chunk"
            raise ChunkingError(msg)
        try:
            docling_doc = DoclingDocument.model_validate(raw)
            _keep_undecoded_formulas(docling_doc)
            _use_plain_line_breaks(docling_doc)
            _set_list_markers(docling_doc)
            _demote_headings_in_pictures(docling_doc)
            _repair_table_headers(docling_doc)
        except TREE_ERRORS:
            msg = f"Document {document.document_id} carries an invalid Docling tree"
            # No cause: the validation message can quote document text
            raise ChunkingError(msg) from None
        return docling_doc

    @staticmethod
    def _require_pages(docling_doc: DoclingDocument, document_id: str) -> None:
        # A source without pages (plain text, DOCX) gives no item a page; retrying cannot change that
        items = [item for item, _ in docling_doc.iterate_items(traverse_pictures=True) if isinstance(item, DocItem)]
        if items and not any(item.prov for item in items):
            msg = f"Document {document_id} has no page numbers, which every chunk must cite, so it cannot be chunked"
            raise UnsupportedDocumentError(msg)

    def _docling_chunks(self, docling_doc: DoclingDocument, document_id: str) -> list[DocChunk]:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            raw_chunks = list(self._chunker.chunk(dl_doc=docling_doc))

        dropped = 0
        for item in caught:
            if _HEADINGS_DROPPED_MARKER in str(item.message):
                dropped += 1
            else:
                warnings.warn_explicit(item.message, item.category, item.filename, item.lineno)
        if dropped:
            logger.warning(
                "Document %s: %d chunk(s) lost their headings or captions because those outlast the token cap",
                document_id,
                dropped,
            )

        result: list[DocChunk] = []
        for raw in raw_chunks:
            if not isinstance(raw, DocChunk):
                msg = f"Unexpected chunk type {type(raw).__name__} from HybridChunker"
                raise ChunkingError(msg)
            result.append(raw)
        return result

    def _measure(self, dl_chunk: DocChunk) -> _ChunkPiece:
        text = self._chunker.contextualize(chunk=dl_chunk)
        if not dl_chunk.text.strip():
            text = text.strip()  # a heading with no body leaves a trailing delimiter
        return dl_chunk, text, self._tokenizer.count_tokens(text)

    def _within_cap(self, docling_doc: DoclingDocument, dl_chunk: DocChunk) -> list[_ChunkPiece]:
        """Return the chunk, re-split if headings added by contextualize push it over the cap.

        docling-core splits table rows without counting the headings that contextualize
        prepends, so a large table under a long heading can exceed the cap.
        """
        piece = self._measure(dl_chunk)
        cap = self._tokenizer.get_max_tokens()
        if piece[2] <= cap:
            return [piece]

        overhead = piece[2] - self._tokenizer.count_tokens(dl_chunk.text)
        budget = cap - max(overhead, 0)
        # Table handling goes by item class, which chunk items have lost by now
        items = [item.get_ref().resolve(docling_doc) for item in dl_chunk.meta.doc_items]
        dl_chunk = DocChunk(text=dl_chunk.text, meta=dl_chunk.meta.model_copy(update={"doc_items": items}))
        for _ in range(_MAX_RESPLIT_ATTEMPTS):
            if budget <= 0:
                break
            capped = _hybrid_chunker(_CappedTokenizer(base=self._tokenizer, cap=budget), merge_peers=False)
            serializer = capped.serializer_provider.get_serializer(doc=docling_doc)
            segments = capped.segment(dl_chunk, budget, serializer)
            pieces = [self._measure(DocChunk(text=segment, meta=dl_chunk.meta)) for segment in segments]
            worst = max(count for _, _, count in pieces)
            if worst <= cap:
                return pieces
            budget -= worst - cap

        msg = "A chunk exceeds the token cap and cannot be split under it (its headings or captions are too long)"
        raise ChunkingError(msg)

    @staticmethod
    def _to_chunk(
        document: Document,
        docling_doc: DoclingDocument,
        dl_chunk: DocChunk,
        text: str,
        token_count: int,
        index: int,
    ) -> Chunk:
        # A heading with no body carries its ancestors as items too; only the heading's own page counts.
        # A blank heading adds no text, so it must not stand in for the one above it.
        # Chunk items lose their class (and so their level) on the way through docling-core: resolve them.
        resolved = (item.get_ref().resolve(docling_doc) for item in dl_chunk.meta.doc_items)
        items = [item for item in resolved if not _is_blank_heading(item, docling_doc)]
        deepest = max((level for item in items if (level := _heading_level(item)) is not None), default=None)
        pages = sorted({p.page_no for item in items if _heading_level(item) in (None, deepest) for p in item.prov})
        if not pages:
            msg = f"Chunk {index} of document {document.document_id} has no page provenance"
            raise ChunkingError(msg)

        headings = dl_chunk.meta.headings or []
        metadata: dict[str, Any] = {
            "document_id": document.document_id,
            "chunk_index": index,
            "page_start": pages[0],
            "page_end": pages[-1],
            "section_title": headings[-1] if headings else None,
            "section_hierarchy": list(headings),
        }
        metadata.update({key: document.metadata.get(key) for key in DOCUMENT_METADATA_FIELDS})
        return Chunk(
            content=text,
            metadata=metadata,
            token_count=token_count,
            start_page=pages[0],
            end_page=pages[-1],
        )
