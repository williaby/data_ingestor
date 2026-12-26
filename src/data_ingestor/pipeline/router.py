"""Document router for selecting appropriate parsers."""

import copy
import hashlib
import logging
from pathlib import Path
from typing import Any

from data_ingestor.core.base import BaseParser
from data_ingestor.core.config import Settings
from data_ingestor.core.exceptions import NoExtractableTextError, ParserError, UnsupportedFormatError
from data_ingestor.core.models import Document, DocumentFormat, ParserResult, ProcessingStatus
from data_ingestor.utils.format_detector import FormatDetector

logger = logging.getLogger(__name__)


class ParserRegistry:
    """Registry for managing document parsers with fallback chains."""

    def __init__(self) -> None:
        """Initialize parser registry."""
        self._parsers: dict[DocumentFormat, list[BaseParser]] = {
            DocumentFormat.PDF: [],
            DocumentFormat.DOCX: [],
            DocumentFormat.HTML: [],
            DocumentFormat.VIDEO: [],
            DocumentFormat.AUDIO: [],
        }

    def register(self, parser: BaseParser, formats: list[DocumentFormat]) -> None:
        """Register a parser for specific formats.

        Args:
            parser: Parser instance to register
            formats: List of formats this parser supports
        """
        for fmt in formats:
            if fmt not in self._parsers:
                self._parsers[fmt] = []
            self._parsers[fmt].append(parser)
            # Sort by priority (lower number = higher priority)
            self._parsers[fmt].sort(key=lambda p: p.get_priority())

        logger.info(f"Registered parser {parser.name} for formats: {[f.value for f in formats]}")

    def get_parsers(self, document_format: DocumentFormat) -> list[BaseParser]:
        """Get parsers for a specific format.

        # #CRITICAL: Parser Availability: Assumes at least one parser registered per format
        # #VERIFY: Must validate parser availability before processing

        Args:
            document_format: Document format to get parsers for

        Returns:
            List of parsers ordered by priority
        """
        return self._parsers.get(document_format, [])

    def get_primary_parser(self, document_format: DocumentFormat) -> BaseParser | None:
        """Get highest priority parser for format.

        Args:
            document_format: Document format

        Returns:
            Primary parser or None if no parsers available
        """
        parsers = self.get_parsers(document_format)
        return parsers[0] if parsers else None

    def health_check(self) -> dict[str, Any]:
        """Check health of all registered parsers.

        Returns:
            Dictionary with health status for each parser
        """
        health_status: dict[str, Any] = {}
        for fmt, parsers in self._parsers.items():
            health_status[fmt.value] = []
            for parser in parsers:
                try:
                    is_healthy = parser.health_check()
                    health_status[fmt.value].append({"name": parser.name, "healthy": is_healthy})
                except Exception as e:
                    health_status[fmt.value].append({"name": parser.name, "healthy": False, "error": str(e)})

        return health_status


class DocumentRouter:
    """Routes documents to appropriate parsers with fallback support."""

    def __init__(self, settings: Settings | None = None) -> None:
        """Initialize document router.

        Args:
            settings: Optional settings instance
        """
        self.settings = settings or Settings()
        self.format_detector = FormatDetector()
        self.parser_registry = ParserRegistry()
        self._deduplication_cache: set[str] = set()

    def create_document(
        self,
        source_path: str | Path | None = None,
        source_url: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Document:
        """Create a document from source path or URL.

        # #CRITICAL: External Resources: Must validate source accessibility
        # #VERIFY: Handle file not found, network errors gracefully

        Args:
            source_path: Path to source file
            source_url: URL to source content
            metadata: Optional metadata dictionary

        Returns:
            Document instance

        Raises:
            ValueError: If neither path nor URL provided
            UnsupportedFormatError: If format cannot be detected
        """
        if not source_path and not source_url:
            msg = "Either source_path or source_url must be provided"
            raise ValueError(msg)

        # Detect format
        if source_path:
            document_format = self.format_detector.detect_from_path(source_path)
            source_path_str = str(Path(source_path).resolve())
        else:
            document_format = self.format_detector.detect_from_url(source_url)  # type: ignore[arg-type]
            source_path_str = None

        if document_format == DocumentFormat.UNKNOWN:
            raise UnsupportedFormatError(
                format_detected="unknown",
                file_extension=Path(source_path).suffix if source_path else None,
            )

        # Create document
        return Document(
            source_path=source_path_str,
            source_url=source_url,
            format=document_format,
            metadata=metadata or {},
        )

    def is_duplicate(self, document: Document) -> bool:
        """Check if the same content has already been processed successfully.

        This only looks: process_document remembers a file once it has been parsed.

        # #ASSUME: Data Integrity: Hash-based deduplication is sufficient
        # #VERIFY: May need content-based similarity for near-duplicates

        Args:
            document: Document to check

        Returns:
            True if document is duplicate, False otherwise
        """
        return self._content_hash(document) in self._deduplication_cache

    def _content_hash(self, document: Document) -> str | None:
        """SHA-256 of the document's file, or None if there is no file to read."""
        if not document.source_path:
            return None

        path = Path(document.source_path)
        if not path.exists():
            return None

        try:
            # Read in blocks: files up to the size limit must not be copied into memory
            with path.open("rb") as f:
                return hashlib.file_digest(f, "sha256").hexdigest()
        except Exception as e:
            logger.warning(f"Error checking for duplicate: {e}")
            return None

    def route_document(self, document: Document) -> ParserResult:
        """Route document to appropriate parser and process it.

        # #CRITICAL: Parser Failures: Must implement fallback chain for reliability
        # #VERIFY: Try all available parsers before failing

        Args:
            document: Document to process

        Returns:
            ParserResult from successful parser

        Raises:
            UnsupportedFormatError: If no parsers available for format
            ParserError: If all parsers fail, or none of them extracted any text
        """
        # Get parsers for this format
        parsers = self.parser_registry.get_parsers(document.format)

        if not parsers:
            raise UnsupportedFormatError(
                format_detected=document.format.value,
                file_extension=Path(document.source_path).suffix if document.source_path else None,
            )

        # Try parsers in priority order
        errors: list[str] = []
        textless = ""  # name of a parser that read the file and found nothing in it
        rejections: dict[str, None] = {}  # why parsers of this format refused the file, without repeats
        for parser in parsers:
            try:
                logger.info(f"Attempting to parse with {parser.name}")

                # Validate document
                if not parser.validate_document(document):
                    reason = parser.validation_error(document) or "rejected the document"
                    logger.warning(f"Skipping {parser.name}: {reason}")
                    errors.append(f"{parser.name}: skipped, {reason}")
                    # A parser that is not installed also lands here; that is not the file's fault
                    if parser.supports_format(document.format):
                        rejections[reason] = None
                    continue

                # Parse document
                result = parser.parse(document)

                # #CRITICAL: Data Integrity: a scanned or blank PDF "parses" to nothing, and reporting that
                # as completed would make the document vanish from the output
                # #VERIFY: tests/test_router.py::TestNoExtractableText
                if result.success and not result.elements:
                    textless = parser.name
                    errors.append(f"{parser.name}: no text extracted")
                    logger.warning(f"Parser {parser.name} extracted no text")
                    continue

                if result.success:
                    logger.info(f"Successfully parsed with {parser.name}")
                    # A repaired file, or a page that gave nothing or needed its raw text, is not plainly complete
                    signs = (
                        "pdf_repaired",
                        "pdf_read_errors",
                        "pages_without_text",
                        "pages_from_text_layer",
                        "form_values_unread",
                    )
                    incomplete = any(result.metadata.get(key) for key in signs)
                    document.update_status(
                        ProcessingStatus.REQUIRES_REVIEW if incomplete else ProcessingStatus.COMPLETED,
                    )
                    document.parser_used = parser.name
                    document.processing_time = result.processing_time
                    document.elements = result.elements
                    # The caller's metadata wins: a PDF's own info fields are often blank or stale
                    written = document.parsed_metadata
                    caller = {
                        key: value
                        for key, value in document.metadata.items()
                        if key not in written or written[key] != value
                    }
                    parsed = {key: value for key, value in result.metadata.items() if key not in caller}
                    if result.warnings:
                        parsed["parser_warnings"] = list(result.warnings)
                    # A copy, so that a list or dict the caller then changes in place is seen as changed
                    document.parsed_metadata = copy.deepcopy(parsed)
                    document.metadata = {**caller, **parsed}

                    return result

                errors.append(f"{parser.name}: {result.error_message}")

            except Exception as e:
                error_msg = f"{parser.name}: {e!s}"
                errors.append(error_msg)
                logger.warning(f"Parser {parser.name} failed: {e}")

        # All parsers failed
        document.update_status(ProcessingStatus.FAILED)

        message = f"All parsers failed for document format {document.format.value}"
        if rejections:
            message = f"{message}: {'; '.join(rejections)}"
        if textless:
            raise NoExtractableTextError(
                message="No extractable text in this file: it needs OCR (use the chunk command with docling-serve)",
                parser_name=textless,
                document_path=document.source_path,
                details={"errors": errors},
            )

        raise ParserError(
            message=message,
            parser_name="all",
            document_path=document.source_path,
            details={"errors": errors},
        )

    def process_document(
        self,
        source_path: str | Path | None = None,
        source_url: str | None = None,
        metadata: dict[str, Any] | None = None,
        skip_duplicate_check: bool = False,
    ) -> tuple[Document, ParserResult]:
        """Process a document end-to-end.

        Args:
            source_path: Path to source file
            source_url: URL to source content
            metadata: Optional metadata dictionary
            skip_duplicate_check: Skip deduplication check

        Returns:
            Tuple of (Document, ParserResult)

        Raises:
            ValueError: If neither path nor URL provided
            UnsupportedFormatError: If format not supported
            ParserError: If processing fails
        """
        # Create document
        document = self.create_document(source_path=source_path, source_url=source_url, metadata=metadata)

        # Check for duplicates
        file_hash = None if skip_duplicate_check else self._content_hash(document)
        if file_hash in self._deduplication_cache:
            logger.info(f"Duplicate document detected: {document.source_path}")
            document.update_status(ProcessingStatus.COMPLETED)
            # Return empty result for duplicate
            return document, ParserResult(
                success=True,
                parser_name="cache",
                processing_time=0.0,
                metadata={"cached": True, "duplicate": True},
            )

        # Route and process
        document.update_status(ProcessingStatus.PROCESSING)
        result = self.route_document(document)

        # #CRITICAL: Data Integrity: remember a file only after it was parsed (route_document raises
        # otherwise), or a retry of a failed document would come back as a completed, empty duplicate
        # #VERIFY: tests/test_router.py::TestDuplicateMeansProcessed
        if file_hash:
            self._deduplication_cache.add(file_hash)

        return document, result
