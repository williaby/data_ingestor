"""Splitting and packing shared by the token and by-title chunkers.

A chunk is built from parts that remember the element they were cut from, so its page
range covers all of its text, overlap included.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass

import tiktoken

from data_ingestor.core.models import Chunk, DocumentElement, ElementType

# Between whole elements. Sentences of one split element are joined with nothing,
# because each keeps the whitespace that came before it.
_ELEMENT_SEPARATOR = "\n\n"
# Zero-width split points, so splitting never adds, drops or rewrites a character. Each
# follows a visible one, so no piece is blank and no chunk is only repeated overlap.
_SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?])(?=\s)|(?<=[。！？])|(?<=\S)(?=\s*\n)")
_WORD_BOUNDARY = re.compile(r"(?<=\S)(?=\s)")
# What the line under the column names of a Markdown table is made of, as in |---|:--:|.
_HEADER_RULE_CHARACTERS = frozenset("-:|+ \t")
_DEFAULT_OVERLAP = 200


def resolve_overlap(chunk_size: int, chunk_overlap: int | None) -> int:
    """Check the size limits, and choose an overlap when none was given.

    Args:
        chunk_size: Maximum tokens per chunk
        chunk_overlap: Tokens repeated between chunks, or None for 200 (a fifth of a small chunk_size)

    Returns:
        The overlap to use

    Raises:
        ValueError: If chunk_size is not positive, or chunk_overlap is negative or not below chunk_size
    """
    if chunk_size <= 0:
        msg = f"chunk_size must be greater than 0, got {chunk_size}"
        raise ValueError(msg)
    if chunk_overlap is None:
        return min(_DEFAULT_OVERLAP, chunk_size // 5)
    if not 0 <= chunk_overlap < chunk_size:
        msg = f"chunk_overlap must be at least 0 and smaller than chunk_size ({chunk_size}), got {chunk_overlap}"
        raise ValueError(msg)
    return chunk_overlap


@dataclass(frozen=True)
class Packer:
    """Turn elements into chunks of at most ``chunk_size`` tokens, in the order given."""

    encoding: tiktoken.Encoding
    chunk_size: int
    chunk_overlap: int

    def count(self, text: str) -> int:
        """Return the number of tokens in ``text``."""
        # A document may quote a marker such as <|endoftext|>; it is ordinary text, not an instruction.
        return len(self.encoding.encode(text, disallowed_special=()))

    def chunk_elements(self, elements: Sequence[DocumentElement]) -> list[Chunk]:
        """Pack whole elements together, and split each element that is too large on its own.

        Args:
            elements: Elements in reading order

        Returns:
            Chunks without metadata, except those cut from one oversized element
        """
        chunks: list[Chunk] = []
        run: list[DocumentElement] = []
        for element in elements:
            if self.count(element.content) > self.chunk_size:
                chunks.extend(self._pack_elements(run))
                run = []
                chunks.extend(self._split_element(element))
            else:
                run.append(element)
        chunks.extend(self._pack_elements(run))
        return chunks

    def table_chunks(self, table: DocumentElement) -> list[Chunk]:
        """Return standalone chunks for a table: one, or several if it is too large.

        Args:
            table: Table element

        Returns:
            Chunks citing the table's page
        """
        if self.count(table.content) <= self.chunk_size:
            chunks = [self._chunk(table.content, [table])]
        else:
            chunks = self._split_element(table)
        for chunk in chunks:
            chunk.metadata.update({"type": "table", "page_number": table.metadata.page_number})
        return chunks

    def _split_element(self, element: DocumentElement) -> list[Chunk]:
        """Split one oversized element, a table by rows and anything else by sentences."""
        if element.element_type == ElementType.TABLE:
            chunks = self._split_table(element)
        else:
            chunks = self._split_text(element.content, element)
        for chunk in chunks:
            chunk.metadata = {"split_from_large_element": True, "element_type": element.element_type.value}
        return chunks

    def _split_text(self, text: str, source: DocumentElement) -> list[Chunk]:
        """Cut text at the widest boundary that fits (sentence, word, character) and pack the pieces.

        # #EDGE: Token Counting: one character can cost a few tokens, so a chunk_size that small can be exceeded
        # #VERIFY: tests/unit/test_legacy_chunk_limits.py::test_a_limit_below_one_character_keeps_the_character_whole
        """
        if self._fits(text):
            return [self._chunk(text.strip(), [source])]
        pieces: list[str] = []
        for sentence in filter(None, _SENTENCE_BOUNDARY.split(text.rstrip())):
            if self._fits(sentence):
                pieces.append(sentence)
                continue
            for word in _WORD_BOUNDARY.split(sentence):
                pieces.extend(self._halve(word))
        return self._pack(pieces, [source] * len(pieces), "", overlap=self.chunk_overlap)

    def _fits(self, text: str) -> bool:
        """Whether a piece of split text can stand alone, as stripped as it will be in its chunk."""
        return self.count(text.strip()) <= self.chunk_size

    def _halve(self, text: str) -> list[str]:
        """Halve a word until each half fits; cutting characters, not token ids, keeps every one intact."""
        visible = len(text.lstrip())
        if visible <= 1 or self._fits(text):
            return [text]
        # Cut inside the visible characters: a half of only whitespace could become a chunk of repeated overlap.
        middle = len(text) - visible + visible // 2
        return self._halve(text[:middle]) + self._halve(text[middle:])

    def _split_table(self, table: DocumentElement) -> list[Chunk]:
        """Split a table between rows, repeating the column names above each part.

        A row too long to share a chunk with the header stands alone, and is cut only
        if it does not fit by itself.

        # #ASSUME: Table Layout: one row per line, column names first, as in Markdown
        # #VERIFY: tests/unit/test_legacy_chunk_limits.py::test_long_table_is_split_by_rows_under_its_header
        """
        lines = [line for line in table.content.split("\n") if line.strip()]
        ruled = len(lines) > 1 and "-" in lines[1] and set(lines[1].strip()) <= _HEADER_RULE_CHARACTERS
        header_length = 2 if ruled else 1
        header, rows = "\n".join(lines[:header_length]), lines[header_length:]
        if not rows or self.count(header + "\n") >= self.chunk_size:
            header, rows = "", lines  # nothing to repeat, or no room to repeat it
        prefix = header + "\n" if header else ""

        chunks: list[Chunk] = []
        if header and self.count(prefix + rows[0]) > self.chunk_size:
            chunks.append(self._chunk(header, [table]))  # keeps the column names ahead of the first row
        fitting: list[str] = []
        for row in [*rows, None]:
            if row is not None and self.count(prefix + row) <= self.chunk_size:
                fitting.append(row)
                continue
            chunks.extend(self._pack(fitting, [table] * len(fitting), "\n", overlap=0, prefix=prefix))
            fitting = []
            if row is not None:
                chunks.extend(self._split_text(row, table))
        return chunks

    def _pack_elements(self, elements: Sequence[DocumentElement]) -> list[Chunk]:
        """Pack elements that each fit on their own."""
        parts = [element.content for element in elements]
        return self._pack(parts, elements, _ELEMENT_SEPARATOR, overlap=self.chunk_overlap)

    def _pack(
        self,
        parts: Sequence[str],
        sources: Sequence[DocumentElement],
        separator: str,
        overlap: int,
        prefix: str = "",
    ) -> list[Chunk]:
        """Group consecutive parts into chunks of at most ``chunk_size`` tokens.

        Args:
            parts: Texts to group, each small enough to stand alone
            sources: The element each part was cut from
            separator: Text placed between parts
            overlap: Most tokens of one chunk to repeat at the start of the next
            prefix: Text that starts every chunk

        Returns:
            Chunks in order
        """

        def joined(first: int, last: int) -> str:
            text = prefix + separator.join(parts[first:last])
            return text if separator else text.strip()  # sentences carry their own leading space

        costs = [self.count(part) for part in parts]
        separator_cost = self.count(separator)
        chunks: list[Chunk] = []
        start = new = 0  # first part of the next chunk, and first part not yet in any chunk
        while new < len(parts):
            # Give up overlap that would leave no room for the next new part. It can be hundreds of parts, so
            # halve the range rather than recount after each one; new fits, being a part on its own.
            if start < new and self.count(joined(start, new + 1)) > self.chunk_size:
                too_many, start = start, new
                while start - too_many > 1:
                    middle = (too_many + start) // 2
                    if self.count(joined(middle, new + 1)) > self.chunk_size:
                        too_many = middle
                    else:
                        start = middle
            end = new + 1
            used = self.count(joined(start, end))
            while end < len(parts) and used + separator_cost + costs[end] <= self.chunk_size:
                used += separator_cost + costs[end]
                end += 1
            # Token counts do not add up exactly across a join, so check the real text.
            while end > new + 1 and self.count(joined(start, end)) > self.chunk_size:
                end -= 1

            content = joined(start, end)
            if content:
                chunks.append(self._chunk(content, sources[start:end]))

            first, start, new = start, end, end
            used = -separator_cost
            while start - 1 > first and used + separator_cost + costs[start - 1] <= overlap:
                start -= 1
                used += separator_cost + costs[start]
            while start < end and self.count(separator.join(parts[start:end])) > overlap:
                start += 1
        return chunks

    def _chunk(self, content: str, sources: Sequence[DocumentElement]) -> Chunk:
        """Build a chunk that cites every page its source elements are on."""
        elements: list[DocumentElement] = []
        for source in sources:
            if not elements or source is not elements[-1]:
                elements.append(source)
        pages = [e.metadata.page_number for e in elements if e.metadata.page_number is not None]
        return Chunk(
            content=content,
            elements=elements,
            token_count=self.count(content),
            start_page=min(pages, default=None),
            end_page=max(pages, default=None),
        )
