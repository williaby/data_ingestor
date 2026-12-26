"""Convert one file with docling-serve and chunk it into a chunk set."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from data_ingestor.core.config import Settings
from data_ingestor.core.exceptions import ChunkingError, ConversionError, UnsupportedDocumentError
from data_ingestor.core.models import Document, ProcessingStatus
from data_ingestor.utils.pdf_forms import is_dynamic_xfa, read_form_values

if TYPE_CHECKING:
    from data_ingestor.chunking import HybridDocumentChunker


def file_sha256(path: Path) -> str:
    """Return the SHA-256 of a file as lowercase hex."""
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def require_complete_conversion(document: Document, status: str, filename: str) -> None:
    """Refuse a document docling-serve converted only partially.

    # #CRITICAL: Data Integrity: a partial conversion may be missing content, so it is not written
    # #VERIFY: tests/unit/test_chunk_set.py::test_cli_chunk_refuses_a_partial_conversion

    Raises:
        ConversionError: If the conversion needs review
    """
    if document.status is ProcessingStatus.REQUIRES_REVIEW:
        msg = f"docling-serve reported status {status} for {filename}; review required, nothing written"
        raise ConversionError(msg)


def build_document_chunk_set(
    settings: Settings,
    file_path: Path,
    *,
    document_id: str,
    document_fields: dict[str, Any],
    trace_id: str | None = None,
    chunker: HybridDocumentChunker | None = None,
) -> dict[str, Any]:
    """Convert a file with docling-serve, chunk it, and build its chunk set (nothing is written).

    Args:
        settings: Application settings (docling-serve and chunking configuration)
        file_path: The file to convert
        document_id: Document UUID
        document_fields: Document-level values carried onto every chunk
        trace_id: Pipeline trace UUID, derived from the document ID when omitted
        chunker: A chunker to reuse, so a caller with many files loads the tokenizer once;
            built from ``settings`` when omitted

    Returns:
        The chunk set, ready for ``write_chunk_set``

    Raises:
        ConversionError: If docling-serve fails or reports a partial conversion, or a PDF's form cannot be read
        UnsupportedDocumentError: If the file is a dynamic XFA form, or has no page numbers
        ChunkingError: If chunking fails, yields no chunks, or an ID is not a UUID
    """
    from data_ingestor.chunking import HybridDocumentChunker
    from data_ingestor.conversion import DoclingServeClient, add_form_values, docling_json_to_document
    from data_ingestor.export import build_chunk_set
    from data_ingestor.export.chunk_set import DEFAULT_CHUNK_STRATEGY

    # #CRITICAL: Data Integrity: such a form's pages only say to open it in another viewer, and a set of that
    # notice would look like a finished document
    # #VERIFY: tests/unit/test_pdf_forms.py::test_a_dynamic_xfa_form_is_unsupported
    if is_dynamic_xfa(file_path):
        msg = f"document {document_id} is a dynamic XFA form, whose pages do not hold its content"
        raise UnsupportedDocumentError(msg)
    form_values = read_form_values(file_path)
    with DoclingServeClient.from_settings(settings) as client:
        result = client.convert(file_path)
    chunker = chunker or HybridDocumentChunker.from_settings(settings)

    def chunk(docling_json: dict[str, Any]) -> list[Any]:
        document = docling_json_to_document(
            docling_json,
            document_id=document_id,
            filename=file_path.name,
            extra_metadata=document_fields,
            conversion_status=result.status,
        )
        require_complete_conversion(document, result.status, file_path.name)
        return chunker.chunk_document(document)

    chunks = chunk(result.docling_json)
    # #CRITICAL: Data Integrity: a set with no chunks tells the reader to remove what it indexed, so a blank
    # conversion (an OCR outage, say) must never produce one; only build_withdrawn_chunk_set does
    # #VERIFY: tests/unit/test_chunk_job.py::test_conversion_without_text_never_replaces_a_stored_set
    if not chunks:
        msg = f"conversion of document {document_id} produced no indexable text; review required, nothing written"
        raise ChunkingError(msg)
    # #CRITICAL: Data Integrity: values are added only after that check, so that a list of typed values never
    # stands in for a page that could not be read and replaces the text stored for it
    # #VERIFY: tests/unit/test_pdf_forms.py::test_form_values_never_stand_in_for_a_conversion_without_text
    if form_values:
        chunks = chunk(add_form_values(result.docling_json, form_values))
    return build_chunk_set(
        document_id,
        chunks,
        chunk_strategy=DEFAULT_CHUNK_STRATEGY,
        document_fields=document_fields,
        trace_id=trace_id,
    )
