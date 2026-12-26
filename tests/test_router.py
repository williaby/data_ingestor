"""Comprehensive tests for document routing and parser registry."""

import tracemalloc
from pathlib import Path

import fitz  # PyMuPDF  # type: ignore[import-untyped]
import pytest

from data_ingestor.core.base import BaseParser
from data_ingestor.core.config import Settings
from data_ingestor.core.exceptions import ParserError, UnsupportedFormatError
from data_ingestor.core.models import (
    Document,
    DocumentFormat,
    ParserResult,
    ProcessingStatus,
)
from data_ingestor.parsers.pdf_parser import PyMuPDF4LLMParser, PyMuPDFParser
from data_ingestor.pipeline.router import DocumentRouter, ParserRegistry


class TestParserRegistry:
    """Tests for ParserRegistry class."""

    def test_registry_initialization(self) -> None:
        """Test registry initializes with empty parser lists."""
        registry = ParserRegistry()
        assert registry.get_parsers(DocumentFormat.PDF) == []
        assert registry.get_parsers(DocumentFormat.DOCX) == []
        assert registry.get_parsers(DocumentFormat.HTML) == []

    def test_register_single_parser(self, mock_parser_class) -> None:
        """Test registering a single parser for one format."""
        registry = ParserRegistry()
        parser = mock_parser_class({"name": "TestParser", "priority": 10})

        registry.register(parser, [DocumentFormat.PDF])

        parsers = registry.get_parsers(DocumentFormat.PDF)
        assert len(parsers) == 1
        assert parsers[0].name == "TestParser"

    def test_register_parser_multiple_formats(self, mock_parser_class) -> None:
        """Test registering parser for multiple formats."""
        registry = ParserRegistry()
        parser = mock_parser_class({"name": "MultiFormatParser"})

        registry.register(parser, [DocumentFormat.PDF, DocumentFormat.DOCX])

        assert len(registry.get_parsers(DocumentFormat.PDF)) == 1
        assert len(registry.get_parsers(DocumentFormat.DOCX)) == 1

    def test_register_multiple_parsers_with_priority(self, mock_parser_class) -> None:
        """Test that parsers are ordered by priority."""
        registry = ParserRegistry()

        # Register parsers in reverse priority order
        parser_low = mock_parser_class({"name": "LowPriority", "priority": 50})
        parser_high = mock_parser_class({"name": "HighPriority", "priority": 10})
        parser_mid = mock_parser_class({"name": "MidPriority", "priority": 30})

        registry.register(parser_low, [DocumentFormat.PDF])
        registry.register(parser_high, [DocumentFormat.PDF])
        registry.register(parser_mid, [DocumentFormat.PDF])

        parsers = registry.get_parsers(DocumentFormat.PDF)
        assert len(parsers) == 3
        assert parsers[0].name == "HighPriority"
        assert parsers[1].name == "MidPriority"
        assert parsers[2].name == "LowPriority"

    def test_get_primary_parser(self, mock_parser_class) -> None:
        """Test getting the highest priority parser."""
        registry = ParserRegistry()

        parser1 = mock_parser_class({"name": "Parser1", "priority": 50})
        parser2 = mock_parser_class({"name": "Parser2", "priority": 10})

        registry.register(parser1, [DocumentFormat.PDF])
        registry.register(parser2, [DocumentFormat.PDF])

        primary = registry.get_primary_parser(DocumentFormat.PDF)
        assert primary is not None
        assert primary.name == "Parser2"  # Lower priority number = higher priority

    def test_get_primary_parser_no_parsers(self) -> None:
        """Test getting primary parser when none registered."""
        registry = ParserRegistry()
        primary = registry.get_primary_parser(DocumentFormat.PDF)
        assert primary is None

    def test_health_check_all_healthy(self, mock_parser_class) -> None:
        """Test health check when all parsers are healthy."""
        registry = ParserRegistry()

        parser1 = mock_parser_class({"name": "Parser1"})
        parser2 = mock_parser_class({"name": "Parser2"})

        registry.register(parser1, [DocumentFormat.PDF])
        registry.register(parser2, [DocumentFormat.DOCX])

        health = registry.health_check()

        assert "pdf" in health
        assert "docx" in health
        assert len(health["pdf"]) == 1
        assert health["pdf"][0]["healthy"] is True

    def test_health_check_unhealthy_parser(self, mock_parser_class) -> None:
        """Test health check with unhealthy parser."""
        registry = ParserRegistry()

        parser = mock_parser_class({"name": "UnhealthyParser"})
        parser.should_fail = True

        registry.register(parser, [DocumentFormat.PDF])

        health = registry.health_check()
        assert health["pdf"][0]["healthy"] is False

    def test_health_check_with_exception(self, mock_parser_class) -> None:
        """Test health check when parser raises exception."""
        registry = ParserRegistry()

        class BadParser(BaseParser):
            def supports_format(self, document_format: DocumentFormat) -> bool:
                return True

            def parse(self, document: Document) -> ParserResult:
                return ParserResult(success=True, parser_name="BadParser", processing_time=0.1)

            def health_check(self) -> bool:
                raise RuntimeError("Health check failed")

        parser = BadParser()
        registry.register(parser, [DocumentFormat.PDF])

        health = registry.health_check()
        assert health["pdf"][0]["healthy"] is False
        assert "error" in health["pdf"][0]


class TestDocumentRouterInitialization:
    """Tests for DocumentRouter initialization."""

    def test_router_initialization_default(self) -> None:
        """Test router initializes with default settings."""
        router = DocumentRouter()
        assert router.settings is not None
        assert router.format_detector is not None
        assert router.parser_registry is not None

    def test_router_initialization_custom_settings(self) -> None:
        """Test router with custom settings."""
        settings = Settings(max_file_size_mb=100)
        router = DocumentRouter(settings=settings)
        assert router.settings.max_file_size_mb == 100


class TestDocumentCreation:
    """Tests for document creation."""

    def test_create_document_from_path(self, temp_test_file: Path) -> None:
        """Test creating document from file path."""
        router = DocumentRouter()
        doc = router.create_document(source_path=temp_test_file)

        assert doc.document_id is not None
        assert doc.source_path is not None
        assert doc.format == DocumentFormat.PDF
        assert doc.status == ProcessingStatus.PENDING

    def test_create_document_from_url(self) -> None:
        """Test creating document from URL."""
        router = DocumentRouter()
        doc = router.create_document(source_url="https://example.com/document.pdf")

        assert doc.document_id is not None
        assert doc.source_url == "https://example.com/document.pdf"
        assert doc.format == DocumentFormat.PDF

    def test_create_document_with_metadata(self, temp_test_file: Path) -> None:
        """Test creating document with custom metadata."""
        router = DocumentRouter()
        metadata = {"title": "Test Document", "author": "Test Author"}
        doc = router.create_document(source_path=temp_test_file, metadata=metadata)

        assert doc.metadata["title"] == "Test Document"
        assert doc.metadata["author"] == "Test Author"

    def test_create_document_no_source(self) -> None:
        """Test that creating document without source raises error."""
        router = DocumentRouter()
        with pytest.raises(ValueError, match="Either source_path or source_url"):
            router.create_document()

    def test_create_document_unknown_format(self, tmp_path: Path) -> None:
        """Test handling of unknown format."""
        # Create file with unknown extension
        unknown_file = tmp_path / "test.unknown_ext"
        unknown_file.write_text("test content")

        router = DocumentRouter()
        with pytest.raises(UnsupportedFormatError):
            router.create_document(source_path=unknown_file)


class TestDeduplication:
    """Tests for document deduplication."""

    def test_is_duplicate_first_time(self, temp_test_file: Path) -> None:
        """Test that first occurrence is not marked as duplicate."""
        router = DocumentRouter()
        doc = router.create_document(source_path=temp_test_file)

        is_dup = router.is_duplicate(doc)
        assert is_dup is False

    def test_is_duplicate_second_time(self, configured_router: DocumentRouter, temp_test_file: Path) -> None:
        """Test that second occurrence is marked as duplicate."""
        # First occurrence, processed successfully
        doc, _ = configured_router.process_document(source_path=temp_test_file)

        # Second check - should be duplicate
        is_dup = configured_router.is_duplicate(doc)
        assert is_dup is True

    def test_is_duplicate_no_source_path(self) -> None:
        """Test duplicate check for document without source path."""
        router = DocumentRouter()
        doc = Document(
            source_path=None,
            source_url="https://example.com",
            format=DocumentFormat.HTML,
        )

        is_dup = router.is_duplicate(doc)
        assert is_dup is False

    def test_is_duplicate_nonexistent_file(self) -> None:
        """Test duplicate check for nonexistent file."""
        router = DocumentRouter()
        doc = Document(source_path=None, format=DocumentFormat.PDF)
        doc.source_path = "/nonexistent/file.pdf"
        is_dup = router.is_duplicate(doc)
        assert is_dup is False


class TestDocumentRouting:
    """Tests for document routing to parsers."""

    def test_route_document_success(self, configured_router: DocumentRouter, temp_test_file: Path) -> None:
        """Test successful document routing."""
        doc = configured_router.create_document(source_path=temp_test_file)
        result = configured_router.route_document(doc)

        assert result.success is True
        assert doc.status == ProcessingStatus.COMPLETED
        assert doc.parser_used is not None

    def test_route_document_no_parser_available(self) -> None:
        """Test routing when no parser is available."""
        router = DocumentRouter()
        doc = Document(
            source_path=None,
            format=DocumentFormat.PDF,
        )

        with pytest.raises(UnsupportedFormatError):
            router.route_document(doc)

    def test_route_document_fallback_to_secondary(
        self,
        mock_parser_class,
        temp_test_file: Path,
    ) -> None:
        """Test fallback to secondary parser when primary fails."""
        router = DocumentRouter()

        # Register primary parser that will fail
        primary_parser = mock_parser_class({"name": "PrimaryParser", "priority": 10})
        primary_parser.should_fail = True
        router.parser_registry.register(primary_parser, [DocumentFormat.PDF])

        # Register secondary parser that will succeed
        secondary_parser = mock_parser_class({"name": "SecondaryParser", "priority": 20})
        router.parser_registry.register(secondary_parser, [DocumentFormat.PDF])

        doc = router.create_document(source_path=temp_test_file)
        result = router.route_document(doc)

        assert result.success is True
        assert doc.parser_used == "SecondaryParser"

    def test_route_document_all_parsers_fail(
        self,
        mock_parser_class,
        temp_test_file: Path,
    ) -> None:
        """Test that error is raised when all parsers fail."""
        router = DocumentRouter()

        # Register multiple failing parsers
        parser1 = mock_parser_class({"name": "Parser1", "priority": 10})
        parser1.should_fail = True
        parser2 = mock_parser_class({"name": "Parser2", "priority": 20})
        parser2.should_fail = True

        router.parser_registry.register(parser1, [DocumentFormat.PDF])
        router.parser_registry.register(parser2, [DocumentFormat.PDF])

        doc = router.create_document(source_path=temp_test_file)

        with pytest.raises(ParserError) as exc_info:
            router.route_document(doc)

        assert doc.status == ProcessingStatus.FAILED
        assert "all" in str(exc_info.value.message).lower()
        assert exc_info.value.parser_name == "all"
        errors = exc_info.value.details["errors"]
        assert [error.split(":")[0] for error in errors] == ["Parser1", "Parser2"]
        assert all(len(error.split(":", 1)[1].strip()) > 0 for error in errors)

    def test_route_document_validation_failure(
        self,
        mock_parser_class,
        temp_test_file: Path,
    ) -> None:
        """Test routing when document validation fails."""
        router = DocumentRouter()
        # Create parser with restrictive size limit
        parser = mock_parser_class({"name": "RestrictiveParser", "max_file_size_mb": 0.0001})
        router.parser_registry.register(parser, [DocumentFormat.PDF])
        doc = router.create_document(source_path=temp_test_file)
        # Should fail due to no parsers passing validation
        with pytest.raises(ParserError):
            router.route_document(doc)


class TestEndToEndProcessing:
    """Tests for end-to-end document processing."""

    def test_process_document_success(self, configured_router: DocumentRouter, temp_test_file: Path) -> None:
        """Test successful end-to-end processing."""
        doc, result = configured_router.process_document(source_path=temp_test_file)

        assert doc is not None
        assert result.success is True
        assert doc.status == ProcessingStatus.COMPLETED

    def test_process_document_with_url(self, configured_router: DocumentRouter) -> None:
        """Test processing document from URL."""
        # configured_router has parsers for PDF, so URL detection + parsing should work
        # The mock parser will succeed since it doesn't require actual file access
        doc, result = configured_router.process_document(source_url="https://example.com/doc.pdf")
        assert doc is not None
        assert result.success is True  # Mock parser always succeeds

    def test_process_document_duplicate_detection(
        self,
        configured_router: DocumentRouter,
        temp_test_file: Path,
    ) -> None:
        """Test that duplicate documents are detected."""
        # Process first time
        doc1, result1 = configured_router.process_document(source_path=temp_test_file)
        assert result1.success is True

        # Process second time - should be detected as duplicate
        doc2, result2 = configured_router.process_document(source_path=temp_test_file)
        assert result2.metadata.get("duplicate") is True
        assert result2.metadata.get("cached") is True

    def test_process_document_skip_duplicate_check(
        self,
        configured_router: DocumentRouter,
        temp_test_file: Path,
    ) -> None:
        """Test processing with duplicate check disabled."""
        # Process first time
        configured_router.process_document(source_path=temp_test_file)

        # Process second time with skip_duplicate_check
        doc2, result2 = configured_router.process_document(
            source_path=temp_test_file,
            skip_duplicate_check=True,
        )
        assert result2.success is True
        assert result2.metadata.get("duplicate") is not True

    def test_process_document_with_metadata(
        self,
        configured_router: DocumentRouter,
        temp_test_file: Path,
    ) -> None:
        """Test processing document with custom metadata."""
        metadata = {"custom_field": "custom_value"}
        doc, result = configured_router.process_document(
            source_path=temp_test_file,
            metadata=metadata,
        )

        assert doc.metadata["custom_field"] == "custom_value"

    def test_process_document_no_source(self, configured_router: DocumentRouter) -> None:
        """Test that processing without source raises error."""
        with pytest.raises(ValueError):
            configured_router.process_document()


class TestParserIntegration:
    """Tests for parser integration with router."""

    def test_parser_receives_document(self, mock_parser_class, temp_test_file: Path) -> None:
        """Test that parser receives correct document."""
        router = DocumentRouter()
        parser = mock_parser_class({"name": "TestParser"})
        router.parser_registry.register(parser, [DocumentFormat.PDF])

        doc = router.create_document(source_path=temp_test_file)
        result = router.route_document(doc)

        assert parser.parse_call_count == 1
        assert result.parser_name == "TestParser"

    def test_document_updated_with_parser_result(
        self,
        configured_router: DocumentRouter,
        temp_test_file: Path,
    ) -> None:
        """Test that document is updated with parser results."""
        doc = configured_router.create_document(source_path=temp_test_file)
        configured_router.route_document(doc)

        assert len(doc.elements) > 0
        assert doc.parser_used is not None
        assert doc.processing_time is not None


class TestEdgeCases:
    """Tests for edge cases and error conditions."""

    def test_empty_parser_registry(self) -> None:
        """Test router behavior with no parsers registered."""
        router = DocumentRouter()
        doc = Document(source_path=None, format=DocumentFormat.PDF)

        with pytest.raises(UnsupportedFormatError):
            router.route_document(doc)

    def test_parser_exception_handling(self, mock_parser_class, temp_test_file: Path) -> None:
        """Test handling of parser exceptions."""
        router = DocumentRouter()

        class ExceptionParser(BaseParser):
            def supports_format(self, document_format: DocumentFormat) -> bool:
                return document_format == DocumentFormat.PDF

            def parse(self, document: Document) -> ParserResult:
                raise RuntimeError("Parser crashed")

            def health_check(self) -> bool:
                return True

        parser = ExceptionParser()
        router.parser_registry.register(parser, [DocumentFormat.PDF])

        doc = router.create_document(source_path=temp_test_file)

        with pytest.raises(ParserError):
            router.route_document(doc)

    def test_concurrent_processing_different_docs(
        self,
        configured_router: DocumentRouter,
        temp_test_file: Path,
    ) -> None:
        """Test processing multiple different documents."""
        doc1, result1 = configured_router.process_document(source_path=temp_test_file)
        doc2, result2 = configured_router.process_document(source_path=temp_test_file)

        # Same file should trigger duplicate detection
        assert result2.metadata.get("duplicate") is True


class TestTextLayerPreserved:
    """The router hands parsers the caller's own file, never a rasterised copy of it."""

    def test_low_resolution_logo_keeps_the_text_layer(self, tmp_path: Path) -> None:
        """A digital PDF with one low-resolution image parses to its own text, from its own path."""
        pdf_path = tmp_path / "letter.pdf"
        with fitz.open() as pdf:
            for number in range(1, 3):
                pdf.new_page().insert_text((72, 200), f"Made-up wages on page {number}")
            # 100 pixels across one inch is 100 DPI, well under print resolution
            logo = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 100, 100), False)
            logo.clear_with(128)
            pdf[0].insert_image(fitz.Rect(72, 72, 144, 144), pixmap=logo)
            pdf.save(pdf_path)

        router = DocumentRouter()
        router.parser_registry.register(PyMuPDFParser(), [DocumentFormat.PDF])

        document, result = router.process_document(source_path=pdf_path)

        assert [(e.page_number, e.content) for e in result.elements] == [
            (1, "Made-up wages on page 1"),
            (2, "Made-up wages on page 2"),
        ]
        assert document.source_path == str(pdf_path)


def _write_textless_pdf(path: Path, scanned: bool) -> None:
    """Write a two-page PDF with no text layer: blank pages, or pages that are only a picture."""
    with fitz.open() as pdf:
        for _ in range(2):
            page = pdf.new_page()
            if scanned:
                picture = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 80), False)
                picture.clear_with(200)
                page.insert_image(page.rect, pixmap=picture)
        pdf.save(path)


class TestNoExtractableText:
    """Success with nothing extracted is a failed attempt, not a completed document."""

    @pytest.mark.parametrize("scanned", [False, True], ids=["blank", "image-only"])
    def test_textless_pdf_is_an_error_that_asks_for_ocr(self, tmp_path: Path, scanned: bool) -> None:
        """Every parser is tried, then the user is told the file needs OCR."""
        pdf_path = tmp_path / "textless.pdf"
        _write_textless_pdf(pdf_path, scanned)
        router = DocumentRouter()
        router.parser_registry.register(PyMuPDF4LLMParser(), [DocumentFormat.PDF])
        router.parser_registry.register(PyMuPDFParser(), [DocumentFormat.PDF])
        document = router.create_document(source_path=pdf_path)

        with pytest.raises(ParserError) as raised:
            router.route_document(document)

        assert "no extractable text" in raised.value.message.lower()
        assert "OCR" in raised.value.message
        assert "chunk command with docling-serve" in raised.value.message
        assert raised.value.details["errors"] == [
            "PyMuPDF4LLMParser: no text extracted",
            "PyMuPDFParser: no text extracted",
        ]
        assert document.status == ProcessingStatus.FAILED

    def test_empty_result_falls_back_to_the_next_parser(self, mock_parser_class, temp_test_file: Path) -> None:
        """A parser that finds nothing does not end the chain."""

        class EmptyParser(mock_parser_class):  # type: ignore[misc, valid-type]
            def parse(self, document: Document) -> ParserResult:
                return ParserResult(success=True, parser_name=self.name, processing_time=0.1)

        router = DocumentRouter()
        router.parser_registry.register(EmptyParser({"name": "Empty", "priority": 10}), [DocumentFormat.PDF])
        router.parser_registry.register(mock_parser_class({"name": "Second", "priority": 20}), [DocumentFormat.PDF])
        document = router.create_document(source_path=temp_test_file)

        result = router.route_document(document)

        assert result.parser_name == "Second"
        assert document.parser_used == "Second"
        assert document.status == ProcessingStatus.COMPLETED

    def test_parser_warnings_are_kept_on_the_document(self, tmp_path: Path) -> None:
        """Warnings travel with the document, not only with the parser result."""
        pdf_path = tmp_path / "figure.pdf"
        with fitz.open() as pdf:
            page = pdf.new_page()
            page.insert_text((72, 100), "Made-up words beside a picture")
            picture = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 80), False)
            page.insert_image(fitz.Rect(72, 200, 200, 300), pixmap=picture)
            pdf.save(pdf_path)
        router = DocumentRouter()
        router.parser_registry.register(PyMuPDFParser(), [DocumentFormat.PDF])

        document, _ = router.process_document(source_path=pdf_path)

        assert document.metadata["parser_warnings"] == ["Page 1 contains 1 images (not extracted)"]


class TestDuplicateMeansProcessed:
    """Only a document that was processed is remembered."""

    def test_failed_document_fails_again_on_retry(self, mock_parser_class, temp_test_file: Path) -> None:
        """A retry after a failure must not come back as a completed, empty duplicate."""
        router = DocumentRouter()
        parser = mock_parser_class({"name": "Flaky"})
        parser.should_fail = True
        router.parser_registry.register(parser, [DocumentFormat.PDF])

        for _ in range(2):
            with pytest.raises(ParserError):
                router.process_document(source_path=temp_test_file)

        parser.should_fail = False
        document, result = router.process_document(source_path=temp_test_file)

        assert result.parser_name == "Flaky"
        assert document.elements
        assert router.is_duplicate(document) is True

    def test_hashing_does_not_load_the_whole_file(self, tmp_path: Path) -> None:
        """A file at the size limit must not be copied into memory to be hashed."""
        big_file = tmp_path / "big.pdf"
        big_file.write_bytes(b"%PDF-1.4\n" + bytes(16 * 1024 * 1024))
        router = DocumentRouter()
        document = router.create_document(source_path=big_file)

        tracemalloc.start()
        try:
            router.is_duplicate(document)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert peak < 2 * 1024 * 1024


def _write_numbered_pdf(path: Path, pages: int = 3, blank: tuple[int, ...] = ()) -> None:
    """Write a PDF with one made-up line per page, leaving the pages in ``blank`` empty."""
    with fitz.open() as pdf:
        for number in range(1, pages + 1):
            page = pdf.new_page()
            if number not in blank:
                page.insert_text((72, 100), f"Made-up wages on page {number}")
        pdf.save(path)


@pytest.mark.parametrize("parser_class", [PyMuPDF4LLMParser, PyMuPDFParser])
class TestIncompleteParseNeedsReview:
    """A parse that may have lost something is not reported as plainly complete."""

    @staticmethod
    def _process(path: Path, parser_class: type[BaseParser]) -> Document:
        router = DocumentRouter()
        router.parser_registry.register(parser_class(), [DocumentFormat.PDF])
        document, _ = router.process_document(source_path=path)
        return document

    def test_complete_pdf_is_completed(self, tmp_path: Path, parser_class: type[BaseParser]) -> None:
        """Nothing is flagged when every page gave text and the file needed no repair."""
        _write_numbered_pdf(tmp_path / "whole.pdf")

        document = self._process(tmp_path / "whole.pdf", parser_class)

        assert document.status == ProcessingStatus.COMPLETED
        assert document.metadata["page_count"] == 3
        assert "pdf_repaired" not in document.metadata
        assert "pages_without_text" not in document.metadata
        assert "parser_warnings" not in document.metadata

    def test_truncated_pdf_needs_review(self, tmp_path: Path, parser_class: type[BaseParser]) -> None:
        """MuPDF repairs a half-downloaded file silently; the pages it lost must show."""
        _write_numbered_pdf(tmp_path / "whole.pdf")
        content = (tmp_path / "whole.pdf").read_bytes()
        (tmp_path / "half.pdf").write_bytes(content[: len(content) // 2])

        document = self._process(tmp_path / "half.pdf", parser_class)

        assert document.status == ProcessingStatus.REQUIRES_REVIEW
        assert document.metadata["pdf_repaired"] is True
        assert document.metadata["pages_without_text"] == [2, 3]
        warnings = " | ".join(document.metadata["parser_warnings"])
        assert "repaired" in warnings
        assert "page(s) 2, 3" in warnings

    def test_damaged_page_content_needs_review(self, tmp_path: Path, parser_class: type[BaseParser]) -> None:
        """A page stream that ends early costs a line without any repair; only MuPDF's messages show it."""
        with fitz.open() as pdf:
            page = pdf.new_page()
            for number in range(5):
                page.insert_text((72, 100 + number * 20), f"Made-up entry {number}")
            pdf.save(tmp_path / "whole.pdf", deflate=True)
        with fitz.open(tmp_path / "whole.pdf") as pdf:
            stream = pdf[0].get_contents()[-1]
            packed = pdf.xref_stream_raw(stream)
            pdf.update_stream(stream, packed[: len(packed) // 2], compress=False)
            pdf.xref_set_key(stream, "Filter", "/FlateDecode")
            pdf.save(tmp_path / "damaged.pdf")

        document = self._process(tmp_path / "damaged.pdf", parser_class)

        assert "Made-up entry 4" not in " ".join(element.content for element in document.elements)
        assert document.status == ProcessingStatus.REQUIRES_REVIEW
        assert document.metadata["pdf_read_errors"] is True
        assert "pdf_repaired" not in document.metadata
        assert "could not read" in document.metadata["parser_warnings"][0]
        # MuPDF keeps messages nobody read for the whole process: the next file must not inherit them
        with fitz.open(tmp_path / "damaged.pdf") as pdf:
            pdf[0].get_text()
        assert self._process(tmp_path / "whole.pdf", parser_class).status == ProcessingStatus.COMPLETED

    def test_page_without_text_needs_review(self, tmp_path: Path, parser_class: type[BaseParser]) -> None:
        """A page that gave nothing is named, even in an undamaged file."""
        _write_numbered_pdf(tmp_path / "gap.pdf", blank=(2,))

        document = self._process(tmp_path / "gap.pdf", parser_class)

        assert document.status == ProcessingStatus.REQUIRES_REVIEW
        assert document.metadata["pages_without_text"] == [2]
        assert "pdf_repaired" not in document.metadata


class TestCallerMetadataAndSkipReasons:
    """What the caller said about a document is kept, and a skipped parser says why."""

    @pytest.mark.parametrize("pdf_title", ["", "Stale template title"], ids=["blank", "differing"])
    def test_caller_metadata_wins_over_the_pdf_fields(self, tmp_path: Path, pdf_title: str) -> None:
        """The PDF's own fields only fill what the caller left out."""
        pdf_path = tmp_path / "form.pdf"
        with fitz.open() as pdf:
            pdf.new_page().insert_text((72, 100), "Made-up wages")
            pdf.set_metadata({"title": pdf_title, "subject": "Made-up subject"})
            pdf.save(pdf_path)
        router = DocumentRouter()
        router.parser_registry.register(PyMuPDFParser(), [DocumentFormat.PDF])

        document, _ = router.process_document(
            source_path=pdf_path,
            metadata={"title": "2024 W-2", "author": "Payroll"},
        )

        assert document.metadata["title"] == "2024 W-2"
        assert document.metadata["author"] == "Payroll"
        assert document.metadata["subject"] == "Made-up subject"
        assert document.metadata["page_count"] == 1

    def test_routing_a_document_again_replaces_what_the_first_parse_said(self, tmp_path: Path) -> None:
        """Only what the caller said outranks the parser; what an earlier parse found does not."""
        pdf_path = tmp_path / "growing.pdf"
        with fitz.open() as pdf:
            pdf.new_page().insert_text((72, 100), "Made-up wages")
            pdf.new_page()  # no text: flagged, with a warning
            pdf.save(pdf_path)
        router = DocumentRouter()
        router.parser_registry.register(PyMuPDFParser(), [DocumentFormat.PDF])
        document = router.create_document(source_path=pdf_path, metadata={"title": "2024 W-2"})
        router.route_document(document)
        assert document.metadata["pages_without_text"] == [2]

        with fitz.open() as pdf:
            for text in ("Made-up wages", "Made-up deductions", "Made-up totals"):
                pdf.new_page().insert_text((72, 100), text)
            pdf.save(pdf_path)
        router.route_document(document)

        assert document.status == ProcessingStatus.COMPLETED
        assert document.metadata["title"] == "2024 W-2"
        assert document.metadata["page_count"] == 3
        assert "pages_without_text" not in document.metadata
        assert "parser_warnings" not in document.metadata

    def test_a_correction_made_after_a_parse_is_the_callers(self, tmp_path: Path) -> None:
        """A value the caller put over a parsed one outranks the next parse, also after saving and loading."""
        pdf_path = tmp_path / "scan.pdf"
        with fitz.open() as pdf:
            pdf.new_page().insert_text((72, 100), "Made-up wages")
            pdf.new_page()
            pdf.set_metadata({"title": "scan0001"})
            pdf.save(pdf_path)
        router = DocumentRouter()
        router.parser_registry.register(PyMuPDFParser(), [DocumentFormat.PDF])
        document = router.create_document(source_path=pdf_path)
        router.route_document(document)
        document.metadata["title"] = "2024 W-2"

        reloaded = Document.model_validate_json(document.model_dump_json())
        assert reloaded == document
        with fitz.open() as pdf:
            pdf.new_page().insert_text((72, 100), "Made-up wages")
            pdf.set_metadata({"title": "scan0002"})
            pdf.save(pdf_path)
        for routed in (document, reloaded):
            router.route_document(routed)

            assert routed.metadata["title"] == "2024 W-2"
            assert routed.metadata["page_count"] == 1
            assert "pages_without_text" not in routed.metadata
            assert "parser_warnings" not in routed.metadata

    def test_a_parsed_value_edited_in_place_is_the_callers(self, tmp_path: Path) -> None:
        """A list or dict the caller changes in place is no longer what the parser wrote."""

        class WithLanguages(PyMuPDFParser):
            def parse(self, document: Document) -> ParserResult:
                result = super().parse(document)
                result.metadata["languages"] = ["en"]
                return result

        pdf_path = tmp_path / "scan.pdf"
        with fitz.open() as pdf:
            pdf.new_page().insert_text((72, 100), "Made-up wages")
            pdf.save(pdf_path)
        router = DocumentRouter()
        router.parser_registry.register(WithLanguages(), [DocumentFormat.PDF])
        document = router.create_document(source_path=pdf_path)
        router.route_document(document)
        document.metadata["languages"].append("fr")

        router.route_document(document)

        assert document.metadata["languages"] == ["en", "fr"]

    def test_size_limit_is_named_in_the_error(self, mock_parser_class, temp_test_file: Path) -> None:
        """A file over the limit fails with the size and the limit, not an empty list of errors."""
        router = DocumentRouter()
        for name in ("First", "Second"):
            parser = mock_parser_class({"name": name, "max_file_size_mb": 0.0001})
            router.parser_registry.register(parser, [DocumentFormat.PDF])
        document = router.create_document(source_path=temp_test_file)

        with pytest.raises(ParserError) as raised:
            router.route_document(document)

        reason = "the file is 0.0 MB, over the 0.0001 MB limit"
        assert raised.value.message == f"All parsers failed for document format pdf: {reason}"
        assert raised.value.details["errors"] == [f"First: skipped, {reason}", f"Second: skipped, {reason}"]

    def test_unsupporting_parser_is_listed_but_does_not_clutter_the_message(
        self,
        mock_parser_class,
        temp_test_file: Path,
    ) -> None:
        """An optional parser that is not installed is not what made the file fail."""

        class NotInstalled(mock_parser_class):  # type: ignore[misc, valid-type]
            def supports_format(self, document_format: DocumentFormat) -> bool:
                return False

        router = DocumentRouter()
        router.parser_registry.register(NotInstalled({"name": "Optional", "priority": 1}), [DocumentFormat.PDF])
        failing = mock_parser_class({"name": "Failing"})
        failing.should_fail = True
        router.parser_registry.register(failing, [DocumentFormat.PDF])
        document = router.create_document(source_path=temp_test_file)

        with pytest.raises(ParserError) as raised:
            router.route_document(document)

        assert raised.value.message == "All parsers failed for document format pdf"
        assert raised.value.details["errors"] == [
            "Optional: skipped, does not support pdf files",
            "Failing: Mock parsing failed",
        ]
