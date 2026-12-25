"""Token-based chunking strategies for document segmentation."""

import logging

import tiktoken

from data_ingestor.chunking.packing import Packer, resolve_overlap
from data_ingestor.core.models import Chunk, Document, DocumentElement, ElementType

logger = logging.getLogger(__name__)


class TokenChunker:
    """Token-based document chunker with overlap support."""

    def __init__(
        self,
        chunk_size: int = 1000,
        chunk_overlap: int | None = None,
        model_name: str = "cl100k_base",
        preserve_tables: bool = True,
    ) -> None:
        """Initialize token chunker.

        # #CRITICAL: Token Counting: Encoding model must match target LLM
        # #VERIFY: Allow configuration of encoding model for different LLMs

        Args:
            chunk_size: Maximum tokens per chunk
            chunk_overlap: Tokens repeated between chunks; None for 200, or a fifth of a smaller chunk_size
            model_name: Tiktoken encoding model name
            preserve_tables: Whether to keep tables apart from the text around them

        Raises:
            ValueError: If chunk_size is not positive, or chunk_overlap is negative or not below chunk_size
        """
        self.chunk_size = chunk_size
        self.chunk_overlap = resolve_overlap(chunk_size, chunk_overlap)
        self.preserve_tables = preserve_tables

        try:
            self.encoding = tiktoken.get_encoding(model_name)
        except Exception as e:
            logger.warning(f"Failed to load tiktoken encoding {model_name}: {e}. Using cl100k_base.")
            self.encoding = tiktoken.get_encoding("cl100k_base")

    def chunk_document(self, document: Document) -> list[Chunk]:
        """Chunk document into smaller pieces with overlap.

        # #CRITICAL: Context Preservation: Chunking may split semantic units
        # #VERIFY: Implement semantic boundary detection for better splits

        Args:
            document: Document with extracted elements

        Returns:
            List of chunks
        """
        if not document.elements:
            logger.warning(f"Document {document.document_id} has no elements to chunk")
            return []

        packer = Packer(self.encoding, self.chunk_size, self.chunk_overlap)
        chunks: list[Chunk] = []
        text: list[DocumentElement] = []

        # A table that stays intact ends the text before it, so chunks follow the document.
        for element in document.elements:
            if self.preserve_tables and element.element_type == ElementType.TABLE:
                chunks.extend(packer.chunk_elements(text))
                chunks.extend(packer.table_chunks(element))
                text = []
            else:
                text.append(element)
        chunks.extend(packer.chunk_elements(text))

        # Add document-level metadata to all chunks
        for i, chunk in enumerate(chunks):
            chunk.metadata.update(
                {
                    "document_id": document.document_id,
                    "chunk_index": i,
                    "total_chunks": len(chunks),
                    "source_path": document.source_path,
                    "document_format": document.format.value,
                },
            )

        return chunks
