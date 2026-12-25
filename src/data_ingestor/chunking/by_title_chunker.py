"""Section-aware chunking strategy that preserves title boundaries.

Based on Unstructured.io's by_title chunking strategy.
"""

import logging
from enum import Enum
from typing import Any

import tiktoken

from data_ingestor.chunking.packing import Packer, resolve_overlap
from data_ingestor.core.models import Chunk, Document, DocumentElement, ElementType

logger = logging.getLogger(__name__)

_TITLE_TYPES = frozenset({ElementType.TITLE, ElementType.HEADING})


def _from_text_layer(element: DocumentElement) -> bool:
    """Whether a parser added the element at the end of its page, outside the order of the page."""
    return bool(element.metadata.extra.get("from_text_layer"))


class ChunkingStrategy(str, Enum):
    """Supported chunking strategies."""

    BASIC = "basic"  # Token-based chunking
    BY_TITLE = "by_title"  # Section-aware chunking that preserves title boundaries


class ByTitleChunker:
    """Section-aware document chunker that preserves title boundaries.

    Implements Unstructured.io's by_title strategy:
    - Title elements start new sections
    - Chunks never span across title boundaries
    - Small sections can be combined using combine_text_under_n_chars
    - Page boundaries can be optionally respected
    """

    def __init__(
        self,
        chunk_size: int = 1000,
        chunk_overlap: int | None = None,
        model_name: str = "cl100k_base",
        preserve_tables: bool = True,
        combine_text_under_n_chars: int | None = None,
        respect_page_boundaries: bool = False,
    ) -> None:
        """Initialize by_title chunker.

        Args:
            chunk_size: Maximum tokens per chunk
            chunk_overlap: Tokens repeated between chunks within same section; None for 200,
                or a fifth of a smaller chunk_size
            model_name: Tiktoken encoding model name
            preserve_tables: Whether to keep tables apart from the text around them
            combine_text_under_n_chars: Combine sections smaller than this character count
            respect_page_boundaries: If True, never chunk across page boundaries

        Raises:
            ValueError: If chunk_size is not positive, or chunk_overlap is negative or not below chunk_size
        """
        self.chunk_size = chunk_size
        self.chunk_overlap = resolve_overlap(chunk_size, chunk_overlap)
        self.preserve_tables = preserve_tables
        self.combine_text_under_n_chars = combine_text_under_n_chars
        self.respect_page_boundaries = respect_page_boundaries

        try:
            self.encoding = tiktoken.get_encoding(model_name)
        except Exception as e:
            logger.warning(f"Failed to load tiktoken encoding {model_name}: {e}. Using cl100k_base.")
            self.encoding = tiktoken.get_encoding("cl100k_base")

    def chunk_document(self, document: Document) -> list[Chunk]:
        """Chunk document preserving section boundaries.

        # #CRITICAL: Section Boundary Preservation: Must never chunk across title elements
        # #VERIFY: Validate that no chunk contains elements from different sections

        Args:
            document: Document with extracted elements

        Returns:
            List of chunks
        """
        if not document.elements:
            logger.warning(f"Document {document.document_id} has no elements to chunk")
            return []

        chunks: list[Chunk] = []

        # Group elements by section (title boundaries)
        sections = self._group_by_sections(document.elements)

        # Optionally combine small sections
        if self.combine_text_under_n_chars:
            sections = self._combine_small_sections(sections)

        # Chunk each section independently
        for section_elements in sections:
            chunks.extend(self._chunk_section(section_elements, document))

        # Add metadata to all chunks
        for i, chunk in enumerate(chunks):
            chunk.metadata.update(
                {
                    "document_id": document.document_id,
                    "chunk_index": i,
                    "total_chunks": len(chunks),
                    "source_path": document.source_path,
                    "document_format": document.format.value,
                    "chunking_strategy": "by_title",
                },
            )

            # Track original elements in chunk metadata
            if chunk.elements:
                chunk.metadata["orig_elements"] = [e.metadata.element_id for e in chunk.elements]

        return chunks

    def _group_by_sections(self, elements: list[DocumentElement]) -> list[list[DocumentElement]]:
        """Group elements by section boundaries (title elements).

        Args:
            elements: All document elements

        Returns:
            List of sections, where each section is a list of elements
        """
        sections: list[list[DocumentElement]] = []
        current_section: list[DocumentElement] = []

        for element in elements:
            # Title element starts a new section
            if element.element_type in _TITLE_TYPES:
                # Close previous section if it has content
                if current_section:
                    sections.append(current_section)

                # Start new section with the title
                current_section = [element]
            else:
                # Add to current section
                current_section.append(element)

        # Add final section
        if current_section:
            sections.append(current_section)

        return sections

    def _combine_small_sections(
        self,
        sections: list[list[DocumentElement]],
    ) -> list[list[DocumentElement]]:
        """Combine sections smaller than combine_text_under_n_chars.

        Args:
            sections: List of sections to potentially combine

        Returns:
            List of sections with small ones combined
        """
        if not self.combine_text_under_n_chars:
            return sections

        combined: list[list[DocumentElement]] = []
        pending: list[DocumentElement] = []

        for section in sections:
            section_text = "\n\n".join(e.content for e in section)

            if len(section_text) < self.combine_text_under_n_chars:
                # Small section - add to pending
                pending.extend(section)
            else:
                # Large section
                if pending:
                    # Flush pending small sections
                    combined.append(pending)
                    pending = []

                # Add current section
                combined.append(section)

        # Flush any remaining pending sections
        if pending:
            combined.append(pending)

        return combined

    def _chunk_section(
        self,
        section_elements: list[DocumentElement],
        document: Document,
    ) -> list[Chunk]:
        """Chunk elements within a single section, in document order.

        Args:
            section_elements: Elements in this section
            document: Source document

        Returns:
            List of chunks for this section
        """
        packer = Packer(self.encoding, self.chunk_size, self.chunk_overlap)
        chunks: list[Chunk] = []
        run: list[DocumentElement] = []
        page: int | None = None  # last known page of the run

        for element in section_elements:
            # Text added from the text layer has chunks of its own: it does not belong to the text around it
            if run and _from_text_layer(element) != _from_text_layer(run[-1]):
                chunks.extend(packer.chunk_elements(run))
                run = []
            if self.preserve_tables and element.element_type == ElementType.TABLE:
                chunks.extend(packer.chunk_elements(run))
                chunks.extend(packer.table_chunks(element))
                run, page = [], None
                continue

            current_page = element.metadata.page_number
            if self.respect_page_boundaries and current_page and page and current_page != page:
                chunks.extend(packer.chunk_elements(run))
                run = []
            page = current_page or page
            run.append(element)
        chunks.extend(packer.chunk_elements(run))

        # A chunk is under the heading over its first new text: a heading repeated as overlap says nothing
        # about it. A table or the text after it is still under the last one.
        title: str | None = None
        title_over: dict[int, str | None] = {}
        for element in section_elements:
            if element.element_type in _TITLE_TYPES:
                title = element.content
            title_over[id(element)] = None if _from_text_layer(element) else title

        seen: set[int] = set()
        for chunk in chunks:
            new = [e for e in chunk.elements if id(e) not in seen] or chunk.elements  # empty within a split element
            seen.update(map(id, new))
            titles = (e.content for e in new if e.element_type in _TITLE_TYPES)
            metadata: dict[str, Any] = {
                "document_id": document.document_id,
                "section_title": title_over[id(new[0])] or next(titles, None),
            }
            if chunk.metadata.get("split_from_large_element"):
                metadata["oversized_element"] = True
            chunk.metadata.update(metadata)

        return chunks
