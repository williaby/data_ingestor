"""Comprehensive tests for PDF parser implementations."""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import fitz  # PyMuPDF  # type: ignore[import-untyped]
import pytest

from data_ingestor.chunking import TokenChunker
from data_ingestor.core.base import BaseParser
from data_ingestor.core.exceptions import ParserError
from data_ingestor.core.models import Document, DocumentElement, DocumentFormat, ElementType, ProcessingStatus
from data_ingestor.parsers import pymupdf4llm_fixes
from data_ingestor.parsers.pdf_parser import MarkerParser, PyMuPDF4LLMParser, PyMuPDFParser
from data_ingestor.parsers.pymupdf4llm_fixes import HYPHEN_MARK
from data_ingestor.pipeline.router import DocumentRouter

# The marker-pdf package is an optional extra (advanced-pdf) that is not always
# installed. Tests that import or patch the real marker package require it.
requires_marker = pytest.mark.skipif(
    importlib.util.find_spec("marker") is None,
    reason="marker-pdf not installed (optional advanced-pdf extra)",
)


def _fake_marker_modules() -> dict[str, MagicMock]:
    """Stand-ins for the marker modules MarkerParser imports, for environments without the extra."""
    names = ("marker", "marker.config", "marker.config.parser", "marker.converters", "marker.converters.pdf")
    modules = {name: MagicMock() for name in (*names, "marker.models", "marker.settings", "surya", "surya.settings")}
    modules["surya.settings"].settings.SURYA_INFERENCE_URL = None
    modules["surya.settings"].settings.SURYA_INFERENCE_HOST = "127.0.0.1"
    return modules


class TestPyMuPDFParser:
    """Tests for PyMuPDFParser."""

    def test_initialization(self) -> None:
        """Test parser initialization."""
        parser = PyMuPDFParser()
        assert parser.name == "PyMuPDFParser"

    def test_initialization_with_config(self) -> None:
        """Test parser initialization with config."""
        config = {"max_file_size_mb": 100}
        parser = PyMuPDFParser(config)
        assert parser.config == config

    def test_supports_format_pdf(self) -> None:
        """Test that parser supports PDF format."""
        parser = PyMuPDFParser()
        assert parser.supports_format(DocumentFormat.PDF) is True

    def test_supports_format_docx(self) -> None:
        """Test that parser doesn't support DOCX format."""
        parser = PyMuPDFParser()
        assert parser.supports_format(DocumentFormat.DOCX) is False

    def test_parse_without_source_path(self) -> None:
        """Test parse raises error without source path."""
        parser = PyMuPDFParser()
        doc = Document(source_path=None, format=DocumentFormat.PDF)

        with pytest.raises(ParserError) as exc_info:
            parser.parse(doc)

        assert "Source path required" in str(exc_info.value)

    @patch("data_ingestor.parsers.pdf_parser.fitz")
    def test_parse_basic_pdf(self, mock_fitz, temp_test_file: Path) -> None:
        """Test parsing basic PDF."""
        # Setup mock PDF document
        mock_pdf = MagicMock()
        mock_pdf.metadata = {"title": "Test Document"}
        mock_pdf.__len__.return_value = 1

        # Setup mock page
        mock_page = MagicMock()
        mock_page.get_text.return_value = {
            "blocks": [
                {
                    "type": 0,
                    "lines": [
                        {
                            "spans": [
                                {"text": "Test content", "size": 12},
                            ],
                        },
                    ],
                    "bbox": (0, 0, 100, 100),
                },
            ],
        }
        mock_page.get_images.return_value = []
        mock_pdf.__getitem__.return_value = mock_page

        mock_fitz.open.return_value = mock_pdf

        parser = PyMuPDFParser()
        doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)

        result = parser.parse(doc)

        assert result.success is True
        assert len(result.elements) > 0
        assert result.parser_name == "PyMuPDFParser"

    @patch("data_ingestor.parsers.pdf_parser.fitz")
    def test_parse_with_images(self, mock_fitz, temp_test_file: Path) -> None:
        """Test parsing PDF with images."""
        # Setup mock PDF with images
        mock_pdf = MagicMock()
        mock_pdf.metadata = {}
        mock_pdf.__len__.return_value = 1

        mock_page = MagicMock()
        mock_page.get_text.return_value = {"blocks": []}
        mock_page.get_images.return_value = [1, 2]  # Two images
        mock_pdf.__getitem__.return_value = mock_page

        mock_fitz.open.return_value = mock_pdf

        parser = PyMuPDFParser()
        doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)

        result = parser.parse(doc)

        assert result.success is True
        assert len(result.warnings) > 0
        assert "images" in result.warnings[0].lower()

    @patch("data_ingestor.parsers.pdf_parser.fitz")
    def test_parse_exception_handling(self, mock_fitz, temp_test_file: Path) -> None:
        """Test parse handles exceptions."""
        mock_fitz.open.side_effect = Exception("Test error")

        parser = PyMuPDFParser()
        doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)

        result = parser.parse(doc)

        assert result.success is False
        assert "Failed to parse PDF" in result.error_message

    def test_classify_text_block_large_font(self) -> None:
        """Test text classification with large font."""
        parser = PyMuPDFParser()
        element_type = parser._classify_text_block("Test Title", 18)
        assert element_type == ElementType.TITLE

    def test_classify_text_block_medium_font(self) -> None:
        """Test text classification with medium font."""
        parser = PyMuPDFParser()
        element_type = parser._classify_text_block("Test Heading", 15)
        assert element_type == ElementType.HEADING

    def test_classify_text_block_uppercase(self) -> None:
        """Test text classification for uppercase text."""
        parser = PyMuPDFParser()
        element_type = parser._classify_text_block("HEADING TEXT", 12)
        assert element_type == ElementType.HEADING

    def test_classify_text_block_paragraph(self) -> None:
        """Test text classification for paragraph."""
        parser = PyMuPDFParser()
        element_type = parser._classify_text_block("Normal paragraph text here", 12)
        assert element_type == ElementType.PARAGRAPH

    @patch("data_ingestor.parsers.pdf_parser.fitz")
    def test_health_check_success(self, mock_fitz) -> None:
        """Test health check when PyMuPDF is available."""
        mock_fitz.version = "1.0.0"

        parser = PyMuPDFParser()
        assert parser.health_check() is True

    @patch("data_ingestor.parsers.pdf_parser.fitz")
    def test_health_check_failure(self, mock_fitz) -> None:
        """Test health check when PyMuPDF fails."""
        type(mock_fitz).version = property(lambda self: (_ for _ in ()).throw(Exception("Test error")))

        parser = PyMuPDFParser()
        assert parser.health_check() is False


class TestPyMuPDF4LLMParser:
    """Tests for PyMuPDF4LLMParser."""

    def test_initialization(self) -> None:
        """Test parser initialization."""
        parser = PyMuPDF4LLMParser()
        assert parser.name == "PyMuPDF4LLMParser"

    def test_supports_format_pdf(self) -> None:
        """Test that parser supports PDF format."""
        parser = PyMuPDF4LLMParser()
        assert parser.supports_format(DocumentFormat.PDF) is True

    def test_parse_without_source_path(self) -> None:
        """Test parse raises error without source path."""
        parser = PyMuPDF4LLMParser()
        doc = Document(source_path=None, format=DocumentFormat.PDF)

        with pytest.raises(ParserError):
            parser.parse(doc)

    @patch("data_ingestor.parsers.pdf_parser.pymupdf4llm", create=True)
    def test_parse_success(self, mock_pymupdf4llm, temp_test_file: Path) -> None:
        """Test parsing with PyMuPDF4LLM."""
        mock_pymupdf4llm.to_markdown.return_value = "# Test Title\n\nTest paragraph"

        parser = PyMuPDF4LLMParser()
        doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)

        result = parser.parse(doc)

        assert result.success is True
        assert len(result.elements) > 0
        assert result.parser_name == "PyMuPDF4LLMParser"

    def test_parse_import_error(self, temp_test_file: Path) -> None:
        """Test parse handles ImportError gracefully."""
        with patch.dict("sys.modules", {"pymupdf4llm": None}):
            parser = PyMuPDF4LLMParser()
            doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)

            result = parser.parse(doc)

            assert result.success is False
            assert "not installed" in result.error_message

    def test_markdown_to_elements_heading(self) -> None:
        """Test markdown to elements conversion for headings."""
        parser = PyMuPDF4LLMParser()
        markdown = "# Title\n## Heading\nParagraph text"

        elements = parser._markdown_to_elements(markdown)

        assert len(elements) == 3
        assert elements[0].element_type == ElementType.TITLE
        assert elements[1].element_type == ElementType.HEADING
        assert elements[2].element_type == ElementType.PARAGRAPH

    def test_markdown_to_elements_empty_lines(self) -> None:
        """Test markdown to elements skips empty lines."""
        parser = PyMuPDF4LLMParser()
        markdown = "# Title\n\n\nParagraph"

        elements = parser._markdown_to_elements(markdown)

        assert len(elements) == 2

    @patch("data_ingestor.parsers.pdf_parser.pymupdf4llm", create=True)
    def test_health_check_success(self, mock_pymupdf4llm) -> None:
        """Test health check when PyMuPDF4LLM is available."""
        mock_pymupdf4llm.__version__ = "1.0.0"

        parser = PyMuPDF4LLMParser()
        assert parser.health_check() is True

    def test_health_check_import_error(self) -> None:
        """Test health check when PyMuPDF4LLM is not available."""
        with patch.dict("sys.modules", {"pymupdf4llm": None}):
            parser = PyMuPDF4LLMParser()
            assert parser.health_check() is False


class TestPyMuPDF4LLMHealthCheck:
    """A health check must not change how the next parser reads text."""

    @pytest.mark.parametrize("skipped_before", [False, True])
    def test_quad_correction_setting_is_left_as_it_was(
        self,
        monkeypatch: pytest.MonkeyPatch,
        skipped_before: bool,
    ) -> None:
        # pymupdf4llm sets this while it is imported, so the import has to run again here
        for name in [m for m in sys.modules if m.split(".")[0] == "pymupdf4llm"]:
            monkeypatch.delitem(sys.modules, name)
        original = fitz.TOOLS.unset_quad_corrections()
        fitz.TOOLS.unset_quad_corrections(skipped_before)
        try:
            assert PyMuPDF4LLMParser().health_check()
            assert bool(fitz.TOOLS.unset_quad_corrections()) is skipped_before
        finally:
            fitz.TOOLS.unset_quad_corrections(original)


class TestMarkerParser:
    """Tests for MarkerParser."""

    def test_initialization_without_marker(self) -> None:
        """Test parser initialization when marker is not available."""
        with patch.dict("sys.modules", {"marker": None}):
            parser = MarkerParser()
            assert parser.name == "MarkerParser"
            assert parser._marker_available is False

    @requires_marker
    def test_initialization_with_gpu(self) -> None:
        """Test parser initialization with GPU available."""
        # torch is imported inside MarkerParser.__init__, so patching a module
        # attribute has no effect; replace it in sys.modules instead.
        mock_torch = MagicMock()
        mock_torch.cuda.is_available.return_value = True
        mock_torch.version.cuda = "11.0"

        with patch.dict("sys.modules", {"torch": mock_torch}):
            parser = MarkerParser()

        assert parser._marker_available is True
        assert parser._gpu_available is True

    def test_supports_format_without_marker(self) -> None:
        """Test supports_format when marker is not available."""
        with patch.dict("sys.modules", {"marker": None}):
            parser = MarkerParser()
            assert parser.supports_format(DocumentFormat.PDF) is False

    def test_parse_without_source_path(self) -> None:
        """Test parse raises error without source path."""
        parser = MarkerParser()
        doc = Document(source_path=None, format=DocumentFormat.PDF)

        with pytest.raises(ParserError):
            parser.parse(doc)

    def test_parse_without_marker_available(self, temp_test_file: Path) -> None:
        """Test parse when marker is not available."""
        with patch.dict("sys.modules", {"marker": None}):
            parser = MarkerParser()
            doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)

            result = parser.parse(doc)

            assert result.success is False
            assert "not installed" in result.error_message

    def test_markdown_to_elements_table(self) -> None:
        """Test markdown to elements conversion for tables."""
        parser = MarkerParser()
        markdown = "| Header 1 | Header 2 |\n| Cell 1 | Cell 2 |"

        elements = parser._markdown_to_elements(markdown)

        assert len(elements) > 0
        assert any(el.element_type == ElementType.TABLE for el in elements)

    def test_markdown_to_elements_formula(self) -> None:
        """Test markdown to elements conversion for formulas."""
        parser = MarkerParser()
        markdown = "$$E = mc^2$$"

        elements = parser._markdown_to_elements(markdown)

        assert len(elements) == 1
        assert elements[0].element_type == ElementType.FORMULA

    def test_markdown_to_elements_with_page_markers(self) -> None:
        """Test markdown parsing with page markers."""
        parser = MarkerParser()
        markdown = "{0}\n# Title on page 1\n{1}\nContent on page 2"

        elements = parser._markdown_to_elements(markdown)

        # Should parse elements and track pages
        assert len(elements) >= 1

    def test_extract_toc_from_elements(self) -> None:
        """Test TOC extraction from elements."""
        parser = MarkerParser()
        elements = [
            DocumentElement(element_type=ElementType.TITLE, content="Title 1"),
            DocumentElement(element_type=ElementType.HEADING, content="Heading 1"),
            DocumentElement(element_type=ElementType.PARAGRAPH, content="Content"),
        ]

        toc = parser._extract_toc_from_elements(elements)

        assert len(toc) == 2
        assert toc[0]["title"] == "Title 1"
        assert toc[1]["title"] == "Heading 1"

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("The quarterly report shows revenue increased by twelve percent compared to last year.", "en"),
            (
                "El informe trimestral muestra que los ingresos aumentaron un doce por ciento respecto al año pasado.",
                "es",
            ),
            (
                "Der Quartalsbericht zeigt, dass die Einnahmen im Vergleich zum Vorjahr um zwölf Prozent gestiegen sind.",
                "de",
            ),
        ],
    )
    def test_detect_languages_real_detector(self, text: str, expected: str) -> None:
        """Run the real Lingua detector so a broken import cannot pass silently."""
        pytest.importorskip("lingua")
        parser = MarkerParser()
        elements = [DocumentElement(element_type=ElementType.PARAGRAPH, content=text)]

        assert parser._detect_languages(elements) == [expected]

    def test_detect_languages_import_error(self) -> None:
        """Test language detection when lingua-language-detector is not available."""
        from data_ingestor.parsers.pdf_parser import _language_detector

        _language_detector.cache_clear()
        try:
            with patch.dict("sys.modules", {"lingua": None}):
                parser = MarkerParser()
                elements = [
                    DocumentElement(element_type=ElementType.PARAGRAPH, content="Test content"),
                ]

                languages = parser._detect_languages(elements)

            assert languages == []
        finally:
            _language_detector.cache_clear()

    def test_enhance_element_metadata(self) -> None:
        """Test element metadata enhancement."""
        parser = MarkerParser()
        elements = [
            DocumentElement(element_type=ElementType.TITLE, content="Title"),
            DocumentElement(element_type=ElementType.PARAGRAPH, content="Content"),
        ]

        enhanced = parser._enhance_element_metadata(elements, {})

        assert enhanced[0].metadata.category_depth == 1
        assert enhanced[0].metadata.detection_class_prob is not None

    def test_estimate_confidence_formula(self) -> None:
        """Test confidence estimation for formulas."""
        parser = MarkerParser()
        element = DocumentElement(element_type=ElementType.FORMULA, content="E = mc^2")

        confidence = parser._estimate_confidence(element)

        assert confidence >= 0.9

    def test_estimate_confidence_short_content(self) -> None:
        """Test confidence estimation for short content."""
        parser = MarkerParser()
        element = DocumentElement(element_type=ElementType.PARAGRAPH, content="Hi")

        confidence = parser._estimate_confidence(element)

        assert confidence < 0.85

    def test_get_priority(self) -> None:
        """Test get_priority returns correct value."""
        parser = MarkerParser()
        assert parser.get_priority() == 10

    def test_get_priority_custom(self) -> None:
        """Test get_priority with custom config."""
        parser = MarkerParser({"priority": 5})
        assert parser.get_priority() == 5

    def test_health_check_without_marker(self) -> None:
        """Test health check when marker is not available."""
        with patch.dict("sys.modules", {"marker": None}):
            parser = MarkerParser()
            assert parser.health_check() is False


class TestMarkerParserExtended:
    """Extended tests for MarkerParser to improve coverage."""

    def test_markdown_to_elements_list_items(self) -> None:
        """Test markdown parsing with list items."""
        parser = MarkerParser()
        markdown = "- Item 1\n- Item 2\n* Item 3"

        elements = parser._markdown_to_elements(markdown)

        assert len(elements) > 0
        assert any(el.element_type == ElementType.LIST for el in elements)

    def test_markdown_to_elements_separator_lines(self) -> None:
        """Test markdown parsing skips separator lines."""
        parser = MarkerParser()
        markdown = "{0}\n----------\n# Title"

        elements = parser._markdown_to_elements(markdown)

        # Should skip page marker and separator
        assert all(el.content != "----------" for el in elements)

    def test_markdown_to_elements_table_flush(self) -> None:
        """Test table flushing on empty line."""
        parser = MarkerParser()
        markdown = "| Header |\n| Cell |\n\nParagraph"

        elements = parser._markdown_to_elements(markdown)

        # Should have table and paragraph
        assert any(el.element_type == ElementType.TABLE for el in elements)
        assert any(el.element_type == ElementType.PARAGRAPH for el in elements)

    def test_enhance_element_metadata_with_hierarchy(self) -> None:
        """Test metadata enhancement with heading hierarchy."""
        parser = MarkerParser()
        elements = [
            DocumentElement(element_type=ElementType.TITLE, content="Title"),
            DocumentElement(element_type=ElementType.HEADING, content="Section"),
            DocumentElement(element_type=ElementType.TABLE, content="| A | B |"),
            DocumentElement(element_type=ElementType.FORMULA, content="E=mc^2"),
        ]

        enhanced = parser._enhance_element_metadata(elements, {})

        # Title should have category_depth 1
        assert enhanced[0].metadata.category_depth == 1
        # Heading should have category_depth 2
        assert enhanced[1].metadata.category_depth == 2
        # Table and formula should have parent_id from heading
        assert enhanced[2].metadata.parent_id is not None
        assert enhanced[3].metadata.parent_id is not None

    def test_estimate_confidence_long_content(self) -> None:
        """Test confidence estimation for long content."""
        parser = MarkerParser()
        element = DocumentElement(
            element_type=ElementType.PARAGRAPH,
            content="This is a long paragraph with substantial content that exceeds 100 characters and should get a confidence boost.",
        )

        confidence = parser._estimate_confidence(element)

        assert confidence > 0.85

    def test_extract_toc_with_category_depth(self) -> None:
        """Test TOC extraction with category_depth."""
        parser = MarkerParser()
        elements = [
            DocumentElement(element_type=ElementType.TITLE, content="Main Title"),
            DocumentElement(element_type=ElementType.HEADING, content="Section 1"),
        ]

        # Set category_depth manually
        elements[0].metadata.category_depth = 1
        elements[1].metadata.category_depth = 2

        toc = parser._extract_toc_from_elements(elements)

        assert len(toc) == 2
        assert toc[0]["level"] == 1
        assert toc[1]["level"] == 2

    def test_detect_languages_with_multiple_elements(self) -> None:
        """Only text elements are sampled and the sample is capped."""
        pytest.importorskip("lingua")
        parser = MarkerParser()
        english = "The committee approved the annual budget after a long discussion. "
        elements = [
            DocumentElement(element_type=ElementType.PARAGRAPH, content=english * 8),
            DocumentElement(element_type=ElementType.PARAGRAPH, content=english * 8),
            DocumentElement(element_type=ElementType.TABLE, content="Tabla"),  # Should be skipped
        ]

        assert parser._detect_languages(elements) == ["en"]

    def test_detect_languages_insufficient_text(self) -> None:
        """Test language detection with insufficient text."""
        parser = MarkerParser()
        elements = []  # No elements

        languages = parser._detect_languages(elements)

        assert languages == []

    def test_health_check_passes_when_the_modules_parse_uses_are_importable(self) -> None:
        """The check must import what parse() imports, not modules that Marker removed."""
        parser = MarkerParser()
        parser._marker_available = True

        with patch.dict(sys.modules, _fake_marker_modules()):
            assert parser.health_check() is True

    @pytest.mark.parametrize("missing", ["marker.config.parser", "marker.converters.pdf", "marker.models"])
    def test_health_check_fails_when_a_needed_module_is_missing(self, missing: str) -> None:
        parser = MarkerParser()
        parser._marker_available = True

        with patch.dict(sys.modules, {**_fake_marker_modules(), missing: None}):
            assert parser.health_check() is False

    def test_debug_dumps_stay_off(self, tmp_path: Path) -> None:
        """Marker's debug option writes page images and text to disk, so it must never be passed."""
        pdf = tmp_path / "doc.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        modules = _fake_marker_modules()
        parser = MarkerParser()
        parser._marker_available = True

        with patch.dict(sys.modules, modules):
            parser.parse(Document(source_path=str(pdf), format=DocumentFormat.PDF))

        (config,) = modules["marker.config.parser"].ConfigParser.call_args.args
        assert config["paginate_output"] is True  # the config really is the one parse() built
        assert not [key for key in config if "debug" in key]

    def test_estimate_confidence_table(self) -> None:
        """Test confidence for table elements."""
        parser = MarkerParser()
        element = DocumentElement(element_type=ElementType.TABLE, content="| A | B |")

        confidence = parser._estimate_confidence(element)

        assert confidence >= 0.90

    def test_markdown_to_elements_remaining_table_flush(self) -> None:
        """Test flushing remaining table at end of document."""
        parser = MarkerParser()
        markdown = "| Header |\n| Cell |"  # Table at end, no trailing newline

        elements = parser._markdown_to_elements(markdown)

        assert len(elements) > 0
        assert elements[0].element_type == ElementType.TABLE


class TestPyMuPDFParserExtended:
    """Extended tests for PyMuPDFParser to improve coverage."""

    @patch("data_ingestor.parsers.pdf_parser.fitz")
    def test_extract_metadata_with_full_metadata(self, mock_fitz, temp_test_file: Path) -> None:
        """Test metadata extraction with all fields populated."""
        mock_pdf = MagicMock()
        mock_pdf.metadata = {
            "title": "Test Title",
            "author": "Test Author",
            "subject": "Test Subject",
            "keywords": "test, keywords",
            "creator": "Test Creator",
            "producer": "Test Producer",
            "creationDate": "2024-01-01",
            "modDate": "2024-01-02",
        }
        mock_pdf.__len__.return_value = 5
        mock_pdf.__getitem__.return_value = MagicMock()
        mock_fitz.open.return_value = mock_pdf

        parser = PyMuPDFParser()
        metadata = parser._extract_metadata(mock_pdf)

        assert metadata["title"] == "Test Title"
        assert metadata["author"] == "Test Author"
        assert metadata["page_count"] == 5

    @patch("data_ingestor.parsers.pdf_parser.fitz")
    def test_parse_multiplePages(self, mock_fitz, temp_test_file: Path) -> None:
        """Test parsing PDF with multiple pages."""
        mock_pdf = MagicMock()
        mock_pdf.metadata = {}
        mock_pdf.__len__.return_value = 3

        # Create mock pages
        mock_pages = []
        for i in range(3):
            mock_page = MagicMock()
            mock_page.get_text.return_value = {
                "blocks": [
                    {
                        "type": 0,
                        "lines": [{"spans": [{"text": f"Page {i} content", "size": 12}]}],
                        "bbox": (0, 0, 100, 100),
                    },
                ],
            }
            mock_page.get_images.return_value = []
            mock_pages.append(mock_page)

        mock_pdf.__getitem__.side_effect = mock_pages
        mock_fitz.open.return_value = mock_pdf

        parser = PyMuPDFParser()
        doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)

        result = parser.parse(doc)

        assert result.success is True
        assert len(result.elements) == 3

    @pytest.mark.parametrize(
        ("text", "font_size", "expected_type", "reason"),
        [
            ("Huge Title", 20, ElementType.TITLE, "large_font_size"),
            ("Exact Boundary", 15, ElementType.HEADING, "heading_threshold"),
            (
                "THIS IS A LONG HEADING THAT EXCEEDS THE 100 CHARACTER LIMIT" * 3,
                12,
                ElementType.PARAGRAPH,
                "long_caps_text",
            ),
            ("Short", 12, ElementType.PARAGRAPH, "short_mixed_case"),
            ("VERY SHORT CAPS", 12, ElementType.HEADING, "short_all_caps"),
            ("", 12, ElementType.PARAGRAPH, "empty_string"),
            ("Medium Text", 14, ElementType.PARAGRAPH, "below_heading_threshold"),
            ("ALL CAPS", 16, ElementType.HEADING, "caps_large_font"),
        ],
        ids=lambda x: x if isinstance(x, str) and len(x) < 30 else str(x)[:20] if isinstance(x, str) else str(x),
    )
    @patch("data_ingestor.parsers.pdf_parser.fitz")
    def test_classify_text_variations(self, mock_fitz, text, font_size, expected_type, reason) -> None:
        """Test text classification with various inputs."""
        parser = PyMuPDFParser()
        result = parser._classify_text_block(text, font_size)
        assert result == expected_type, f"Failed for case: {reason}"


@requires_marker
class TestMarkerParserParseMethod:
    """Comprehensive tests for MarkerParser.parse() method with LLM processing."""

    @patch("data_ingestor.parsers.pdf_parser.Path")
    @patch("data_ingestor.parsers.pdf_parser.time")
    def test_parse_with_llm_success(self, mock_time, mock_path_cls, temp_test_file: Path) -> None:
        """Test successful parse with LLM enhancement (primary model)."""
        mock_time.time.side_effect = [100.0, 105.0]  # start, end
        mock_path_cls.return_value.name = "test.pdf"

        # Create mock output from Marker
        mock_output = MagicMock()
        mock_output.markdown = "# Title\n\nContent"
        mock_output.images = []
        mock_output.metadata = {"pages": 1, "toc": [], "languages": ["en"], "version": "1.10"}

        with (
            patch.object(MarkerParser, "_process_with_llm", return_value=mock_output) as mock_process_llm,
            patch.object(MarkerParser, "_markdown_to_elements") as mock_md_to_elements,
            patch.object(MarkerParser, "_enhance_element_metadata") as mock_enhance,
            patch("marker.models.create_model_dict") as mock_create_model,
        ):

            # Setup mocks
            mock_create_model.return_value = {"test": "model"}
            mock_elements = [DocumentElement(element_type=ElementType.TITLE, content="Title")]
            mock_md_to_elements.return_value = mock_elements
            mock_enhance.return_value = mock_elements

            # Create parser with LLM enabled
            parser = MarkerParser()
            parser.use_llm = True
            parser.openrouter_api_key = "test-key"
            parser.llm_model_primary = "test/primary"

            doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)
            result = parser.parse(doc)

            # Verify result
            assert result.success is True
            assert result.parser_name == "MarkerParser"
            assert result.processing_time == 5.0
            assert len(result.elements) == 1
            assert result.metadata["llm_enhanced"] is True
            assert result.metadata["llm_model"] == "test/primary"

            # Verify LLM was called
            mock_process_llm.assert_called_once()

    @patch("data_ingestor.parsers.pdf_parser.Path")
    @patch("data_ingestor.parsers.pdf_parser.time")
    def test_parse_with_llm_fallback_success(self, mock_time, mock_path_cls, temp_test_file: Path) -> None:
        """Test parse where primary LLM fails with API error, fallback succeeds."""
        mock_time.time.side_effect = [100.0, 105.0]
        mock_path_cls.return_value.name = "test.pdf"

        mock_output = MagicMock()
        mock_output.markdown = "# Title"
        mock_output.images = []
        mock_output.metadata = {"pages": 1, "version": "1.10"}

        with (
            patch.object(MarkerParser, "_process_with_llm") as mock_process_llm,
            patch.object(MarkerParser, "_markdown_to_elements") as mock_md_to_elements,
            patch.object(MarkerParser, "_enhance_element_metadata") as mock_enhance,
            patch.object(MarkerParser, "_extract_toc_from_elements", return_value=[]),
            patch.object(MarkerParser, "_detect_languages", return_value=["en"]),
            patch("marker.models.create_model_dict") as mock_create_model,
        ):

            # Primary fails with API error, fallback succeeds
            mock_process_llm.side_effect = [
                Exception("API connection timeout"),
                mock_output,  # Fallback succeeds
            ]

            mock_create_model.return_value = {"test": "model"}
            mock_elements = [DocumentElement(element_type=ElementType.TITLE, content="Title")]
            mock_md_to_elements.return_value = mock_elements
            mock_enhance.return_value = mock_elements

            parser = MarkerParser()
            parser.use_llm = True
            parser.openrouter_api_key = "test-key"
            parser.llm_model_primary = "test/primary"
            parser.llm_model_fallback = "test/fallback"
            parser.enable_fallback = True

            doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)
            result = parser.parse(doc)

            assert result.success is True
            assert result.metadata["llm_model"] == "test/fallback"
            assert result.metadata["llm_fallback_used"] is True

    @patch("data_ingestor.parsers.pdf_parser.Path")
    @patch("data_ingestor.parsers.pdf_parser.time")
    def test_parse_with_llm_both_fail_process_without(self, mock_time, mock_path_cls, temp_test_file: Path) -> None:
        """Test parse where both primary and fallback fail, processes without LLM."""
        mock_time.time.side_effect = [100.0, 105.0]
        mock_path_cls.return_value.name = "test.pdf"

        mock_output = MagicMock()
        mock_output.markdown = "# Title"
        mock_output.images = []
        mock_output.metadata = {"pages": 1, "version": "1.10"}

        with (
            patch.object(MarkerParser, "_process_with_llm") as mock_process_llm,
            patch.object(MarkerParser, "_process_without_llm", return_value=mock_output) as mock_process_no_llm,
            patch.object(MarkerParser, "_markdown_to_elements") as mock_md_to_elements,
            patch.object(MarkerParser, "_enhance_element_metadata") as mock_enhance,
            patch.object(MarkerParser, "_extract_toc_from_elements", return_value=[]),
            patch.object(MarkerParser, "_detect_languages", return_value=["en"]),
            patch("marker.models.create_model_dict") as mock_create_model,
        ):

            # Both primary and fallback fail
            mock_process_llm.side_effect = [
                Exception("API 429 rate limit"),
                Exception("Fallback also failed"),
            ]

            mock_create_model.return_value = {"test": "model"}
            mock_elements = [DocumentElement(element_type=ElementType.TITLE, content="Title")]
            mock_md_to_elements.return_value = mock_elements
            mock_enhance.return_value = mock_elements

            parser = MarkerParser()
            parser.use_llm = True
            parser.openrouter_api_key = "test-key"
            parser.enable_fallback = True

            doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)
            result = parser.parse(doc)

            assert result.success is True
            # Should have processed without LLM
            mock_process_no_llm.assert_called_once()

    @patch("data_ingestor.parsers.pdf_parser.Path")
    @patch("data_ingestor.parsers.pdf_parser.time")
    def test_parse_without_llm_configured(self, mock_time, mock_path_cls, temp_test_file: Path) -> None:
        """Test parse when LLM is not configured (use_llm=False)."""
        mock_time.time.side_effect = [100.0, 105.0]
        mock_path_cls.return_value.name = "test.pdf"

        mock_output = MagicMock()
        mock_output.markdown = "# Title\n\nContent"
        mock_output.images = []
        mock_output.metadata = {"pages": 2, "toc": ["Section 1"], "languages": ["en"], "version": "1.10"}

        with (
            patch.object(MarkerParser, "_process_without_llm", return_value=mock_output) as mock_process_no_llm,
            patch.object(MarkerParser, "_markdown_to_elements") as mock_md_to_elements,
            patch.object(MarkerParser, "_enhance_element_metadata") as mock_enhance,
            patch("marker.models.create_model_dict") as mock_create_model,
        ):

            mock_create_model.return_value = {"test": "model"}
            mock_elements = [
                DocumentElement(element_type=ElementType.TITLE, content="Title"),
                DocumentElement(element_type=ElementType.PARAGRAPH, content="Content"),
            ]
            mock_md_to_elements.return_value = mock_elements
            mock_enhance.return_value = mock_elements

            # No LLM configured
            parser = MarkerParser(config={"use_llm": False})

            doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)
            result = parser.parse(doc)

            assert result.success is True
            assert result.metadata["llm_enhanced"] is False
            assert result.metadata["llm_model"] is None
            mock_process_no_llm.assert_called_once()

    @patch("data_ingestor.parsers.pdf_parser.Path")
    @patch("data_ingestor.parsers.pdf_parser.time")
    def test_parse_import_error(self, mock_time, mock_path_cls, temp_test_file: Path) -> None:
        """Test parse handles ImportError for missing Marker dependencies."""
        mock_time.time.side_effect = [100.0, 102.0]
        mock_path_cls.return_value.name = "test.pdf"

        with patch("marker.models.create_model_dict", side_effect=ImportError("Marker not installed")):
            parser = MarkerParser()
            doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)
            result = parser.parse(doc)

            assert result.success is False
            assert "Marker dependencies not available" in result.error_message
            assert result.processing_time == 2.0

    @patch("data_ingestor.parsers.pdf_parser.Path")
    @patch("data_ingestor.parsers.pdf_parser.time")
    def test_parse_general_exception(self, mock_time, mock_path_cls, temp_test_file: Path) -> None:
        """Test parse handles general exceptions during processing."""
        mock_time.time.side_effect = [100.0, 103.0]
        mock_path_cls.return_value.name = "test.pdf"

        with patch("marker.models.create_model_dict", side_effect=RuntimeError("Unexpected error")):
            parser = MarkerParser()
            doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)
            result = parser.parse(doc)

            assert result.success is False
            assert "Failed to parse PDF with Marker" in result.error_message
            assert result.processing_time == 3.0

    @patch("data_ingestor.parsers.pdf_parser.Path")
    @patch("data_ingestor.parsers.pdf_parser.time")
    def test_parse_with_max_pages_config(self, mock_time, mock_path_cls, temp_test_file: Path) -> None:
        """Test parse respects max_pages configuration."""
        mock_time.time.side_effect = [100.0, 105.0]
        mock_path_cls.return_value.name = "test.pdf"

        mock_output = MagicMock()
        mock_output.markdown = "# Title"
        mock_output.images = []
        mock_output.metadata = {"pages": 5, "version": "1.10"}

        with (
            patch.object(MarkerParser, "_process_without_llm", return_value=mock_output) as mock_process,
            patch.object(MarkerParser, "_markdown_to_elements") as mock_md_to_elements,
            patch.object(MarkerParser, "_enhance_element_metadata") as mock_enhance,
            patch.object(MarkerParser, "_extract_toc_from_elements", return_value=[]),
            patch.object(MarkerParser, "_detect_languages", return_value=["en"]),
            patch("marker.models.create_model_dict") as mock_create_model,
        ):

            mock_create_model.return_value = {"test": "model"}
            mock_elements = [DocumentElement(element_type=ElementType.TITLE, content="Title")]
            mock_md_to_elements.return_value = mock_elements
            mock_enhance.return_value = mock_elements

            parser = MarkerParser(config={"max_pages": 10})
            doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)
            result = parser.parse(doc)

            assert result.success is True
            # Verify config was passed through
            call_args = mock_process.call_args
            config_arg = call_args[0][2]
            assert config_arg.get("max_pages") == 10

    @patch("data_ingestor.parsers.pdf_parser.Path")
    @patch("data_ingestor.parsers.pdf_parser.time")
    def test_parse_non_api_error_with_fallback_disabled(self, mock_time, mock_path_cls, temp_test_file: Path) -> None:
        """Test parse handles non-API errors when fallback is disabled (outer handler catches)."""
        mock_time.time.side_effect = [100.0, 102.0]
        mock_path_cls.return_value.name = "test.pdf"

        with (
            patch.object(MarkerParser, "_process_with_llm", side_effect=ValueError("Invalid input")),
            patch("marker.models.create_model_dict", return_value={"test": "model"}),
        ):

            parser = MarkerParser()
            parser.use_llm = True
            parser.openrouter_api_key = "test-key"
            parser.enable_fallback = False

            doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)
            result = parser.parse(doc)

            # Outer exception handler catches the error
            assert result.success is False
            assert "Invalid input" in result.error_message

    @patch("data_ingestor.parsers.pdf_parser.Path")
    @patch("data_ingestor.parsers.pdf_parser.time")
    def test_parse_non_api_error_with_fallback_enabled(self, mock_time, mock_path_cls, temp_test_file: Path) -> None:
        """Test parse processes without LLM for non-API errors when fallback enabled."""
        mock_time.time.side_effect = [100.0, 105.0]
        mock_path_cls.return_value.name = "test.pdf"

        mock_output = MagicMock()
        mock_output.markdown = "# Title"
        mock_output.images = []
        mock_output.metadata = {"pages": 1, "version": "1.10"}

        with (
            patch.object(MarkerParser, "_process_with_llm", side_effect=ValueError("Invalid input")),
            patch.object(MarkerParser, "_process_without_llm", return_value=mock_output) as mock_no_llm,
            patch.object(MarkerParser, "_markdown_to_elements") as mock_md_to_elements,
            patch.object(MarkerParser, "_enhance_element_metadata") as mock_enhance,
            patch.object(MarkerParser, "_extract_toc_from_elements", return_value=[]),
            patch.object(MarkerParser, "_detect_languages", return_value=["en"]),
            patch("marker.models.create_model_dict", return_value={"test": "model"}),
        ):

            mock_elements = [DocumentElement(element_type=ElementType.TITLE, content="Title")]
            mock_md_to_elements.return_value = mock_elements
            mock_enhance.return_value = mock_elements

            parser = MarkerParser()
            parser.use_llm = True
            parser.openrouter_api_key = "test-key"
            parser.enable_fallback = True

            doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)
            result = parser.parse(doc)

            assert result.success is True
            mock_no_llm.assert_called_once()

    @patch("data_ingestor.parsers.pdf_parser.Path")
    @patch("data_ingestor.parsers.pdf_parser.time")
    def test_parse_calculates_page_count_from_elements(self, mock_time, mock_path_cls, temp_test_file: Path) -> None:
        """Test parse calculates page_count from elements when metadata doesn't provide it."""
        mock_time.time.side_effect = [100.0, 105.0]
        mock_path_cls.return_value.name = "test.pdf"

        mock_output = MagicMock()
        mock_output.markdown = "# Title"
        mock_output.images = []
        mock_output.metadata = {"pages": 0, "version": "1.10"}  # No page count

        with (
            patch.object(MarkerParser, "_process_without_llm", return_value=mock_output),
            patch.object(MarkerParser, "_markdown_to_elements") as mock_md_to_elements,
            patch.object(MarkerParser, "_enhance_element_metadata") as mock_enhance,
            patch.object(MarkerParser, "_extract_toc_from_elements", return_value=[]),
            patch.object(MarkerParser, "_detect_languages", return_value=["en"]),
            patch("marker.models.create_model_dict", return_value={"test": "model"}),
        ):

            # Elements with page numbers
            from data_ingestor.core.models import ElementMetadata

            mock_elements = [
                DocumentElement(
                    element_type=ElementType.TITLE,
                    content="Title",
                    metadata=ElementMetadata(page_number=1),
                ),
                DocumentElement(
                    element_type=ElementType.PARAGRAPH,
                    content="Content",
                    metadata=ElementMetadata(page_number=3),
                ),
            ]
            mock_md_to_elements.return_value = mock_elements
            mock_enhance.return_value = mock_elements

            parser = MarkerParser()
            doc = Document(source_path=str(temp_test_file), format=DocumentFormat.PDF)
            result = parser.parse(doc)

            assert result.success is True
            # Should calculate page count as max page number
            assert result.metadata["page_count"] == 3


class TestMarkerParserHelperMethods:
    """Tests for MarkerParser helper methods to improve coverage."""

    @requires_marker
    def test_process_with_llm_configures_service(self, temp_test_file: Path) -> None:
        """Test _process_with_llm configures LLM service correctly."""
        with (
            patch("marker.config.parser.ConfigParser") as mock_config_parser,
            patch("marker.converters.pdf.PdfConverter") as mock_converter,
        ):

            # Setup mocks
            mock_parser_instance = MagicMock()
            mock_converter_instance = MagicMock()
            mock_output = MagicMock()

            mock_config_parser.return_value = mock_parser_instance
            mock_parser_instance.generate_config_dict.return_value = {}
            mock_parser_instance.get_llm_service.return_value = MagicMock()
            mock_converter.return_value = mock_converter_instance
            mock_converter_instance.return_value = mock_output

            parser = MarkerParser()
            parser.openrouter_api_key = "test-key"
            parser.llm_base_url = "http://127.0.0.1:8081/v1"  # LLM mode only talks to a local endpoint

            result = parser._process_with_llm(
                str(temp_test_file),
                {"model": "dict"},
                {},
                "test/model",
            )

            # Verify LLM config was set
            mock_config_parser.assert_called_once()
            assert result == mock_output

    @requires_marker
    def test_process_without_llm_disables_llm(self, temp_test_file: Path) -> None:
        """Test _process_without_llm disables LLM correctly."""
        with (
            patch("marker.config.parser.ConfigParser") as mock_config_parser,
            patch("marker.converters.pdf.PdfConverter") as mock_converter,
        ):

            # Setup mocks
            mock_parser_instance = MagicMock()
            mock_converter_instance = MagicMock()
            mock_output = MagicMock()

            mock_config_parser.return_value = mock_parser_instance
            mock_parser_instance.generate_config_dict.return_value = {}
            mock_converter.return_value = mock_converter_instance
            mock_converter_instance.return_value = mock_output

            parser = MarkerParser()

            result = parser._process_without_llm(
                str(temp_test_file),
                {"model": "dict"},
                {},
            )

            # Verify converter was called with llm_service=None
            call_kwargs = mock_converter.call_args[1]
            assert call_kwargs.get("llm_service") is None
            assert result == mock_output

    def test_markdown_to_elements_formula_handling(self) -> None:
        """Test formula element creation from markdown."""
        parser = MarkerParser()
        markdown = "$$E=mc^2$$\n\nText after formula"

        elements = parser._markdown_to_elements(markdown)

        # Should have formula and paragraph
        assert any(el.element_type == ElementType.FORMULA for el in elements)
        assert any(el.element_type == ElementType.PARAGRAPH for el in elements)

    def test_markdown_to_elements_table_rows(self) -> None:
        """Test table parsing with multiple rows."""
        parser = MarkerParser()
        markdown = "| Col1 | Col2 |\n| Val1 | Val2 |\n| Val3 | Val4 |"

        elements = parser._markdown_to_elements(markdown)

        # Should create table element
        table_elements = [el for el in elements if el.element_type == ElementType.TABLE]
        assert len(table_elements) == 1
        assert "Col1" in table_elements[0].content
        assert "Val1" in table_elements[0].content

    def test_markdown_to_elements_mixed_headings(self) -> None:
        """Test parsing markdown with different heading levels."""
        parser = MarkerParser()
        markdown = "# H1\n## H2\n### H3\nText"

        elements = parser._markdown_to_elements(markdown)

        # Should have titles and headings
        titles = [el for el in elements if el.element_type == ElementType.TITLE]
        headings = [el for el in elements if el.element_type == ElementType.HEADING]

        assert len(titles) > 0  # # creates TITLE
        assert len(headings) > 0  # ## and ### create HEADING

    def test_markdown_to_elements_page_markers(self) -> None:
        """Test page marker detection in markdown."""
        parser = MarkerParser()
        markdown = "{0}\nPage 1 content\n{1}\nPage 2 content"

        elements = parser._markdown_to_elements(markdown)

        # Page markers should update current_page
        # Elements should have correct page numbers
        if elements:
            # Just verify parsing doesn't crash
            assert len(elements) > 0


def _write_report_pdf(path: Path) -> None:
    """Three made-up pages: headings and a seven-row ruled table first, then one line of text each."""
    rows = [("Box", "Description", "Amount")]
    rows += [(str(number), f"Made-up item {number}", f"{number * 100}.00") for number in range(1, 8)]
    columns = [72, 150, 350, 450]
    with fitz.open() as pdf:
        page = pdf.new_page()
        for y, size, text in [(60, 24, "Made Up Statement"), (90, 14, "Fourth Level Heading")]:
            page.insert_text((72, y), text, fontsize=size)
        for number in range(8):
            line = f"Ordinary body text line {number} of the statement."
            page.insert_text((72, 120 + number * 14), line, fontsize=10)
        top = 260
        for r, row in enumerate(rows):
            for c, cell in enumerate(row):
                page.insert_text((columns[c] + 4, top + r * 18 + 13), cell, fontsize=10)
        for r in range(len(rows) + 1):
            page.draw_line((columns[0], top + r * 18), (columns[-1], top + r * 18))
        for x in columns:
            page.draw_line((x, top), (x, top + len(rows) * 18))
        pdf.new_page().insert_text((72, 100), "Words on the second page.", fontsize=10)
        pdf.new_page().insert_text((72, 100), "Words on the third page.", fontsize=10)
        pdf.save(path)


class TestPyMuPDF4LLMPagesAndTables:
    """The default parser's output can be cited by page and keeps tables whole."""

    def test_elements_and_chunks_carry_page_numbers(self, tmp_path: Path) -> None:
        """Every element and chunk knows its page, and page_count is recorded."""
        pdf_path = tmp_path / "report.pdf"
        _write_report_pdf(pdf_path)
        document = Document(source_path=str(pdf_path), format=DocumentFormat.PDF)

        result = PyMuPDF4LLMParser().parse(document)

        assert result.success is True, result.error_message
        assert result.metadata["page_count"] == 3
        pages = {e.content: e.page_number for e in result.elements}
        assert pages["Words on the second page."] == 2
        assert pages["Words on the third page."] == 3
        assert {e.metadata.page_number for e in result.elements} == {1, 2, 3}
        assert "Words on the third page." in (result.raw_content or "")

        document.elements = result.elements
        chunks = TokenChunker(chunk_size=40, chunk_overlap=0).chunk_document(document)
        assert chunks
        # TokenChunker keeps a table chunk's page in its metadata, not in start_page
        assert all(chunk.start_page or chunk.metadata.get("page_number") for chunk in chunks)

    def test_table_is_one_element_and_every_row_keeps_its_header(self, tmp_path: Path) -> None:
        """A table is one element; larger than the chunk size, it is split between rows under its header."""
        pdf_path = tmp_path / "report.pdf"
        _write_report_pdf(pdf_path)
        document = Document(source_path=str(pdf_path), format=DocumentFormat.PDF)

        document.elements = PyMuPDF4LLMParser().parse(document).elements

        tables = [e for e in document.elements if e.element_type == ElementType.TABLE]
        assert len(tables) == 1
        lines = tables[0].content.split("\n")
        assert lines[0] == "|Box|Description|Amount|"
        assert lines[-1] == "|7|Made-up item 7|700.00|"

        chunks = TokenChunker(chunk_size=40, chunk_overlap=0).chunk_document(document)
        holders = [[c for c in chunks if row in c.content] for row in lines[2:]]
        assert [len(found) for found in holders] == [1] * len(holders)
        assert all(lines[0] in found[0].content for found in holders)
        assert len({found[0].chunk_id for found in holders}) > 1
        assert all(chunk.token_count <= 40 for chunk in chunks)


class TestMarkdownToElements:
    """One markdown reader for both markdown-producing parsers; none of this needs Marker installed."""

    @pytest.mark.parametrize("line", ["{2023} is the tax year shown", "{5} dependents claimed", "{0}"])
    def test_braces_in_text_are_not_a_page_marker(self, line: str) -> None:
        """Only Marker's separator, braces followed by a row of dashes, moves to another page."""
        separator = "-" * 48
        markdown = f"{{0}}{separator}\n\n{line}\n\nNext paragraph\n\n{{1}}{separator}\n\nSecond page"

        elements = MarkerParser()._markdown_to_elements(markdown)

        assert [(e.content, e.page_number) for e in elements] == [
            (line, 1),
            ("Next paragraph", 1),
            ("Second page", 2),
        ]

    def test_page_markers_are_read_only_from_marker_output(self) -> None:
        """PyMuPDF4LLM is given each page number, so a marker-like line there is text."""
        line = "{7}" + "-" * 48

        elements = PyMuPDF4LLMParser()._markdown_to_elements(line, 2)

        assert [(e.content, e.page_number) for e in elements] == [(line, 2)]

    @pytest.mark.parametrize("formula", ["$$", "$$$$", "$$   $$"])
    def test_empty_math_is_skipped(self, formula: str) -> None:
        """An empty formula block must not fail the whole parse."""
        elements = MarkerParser()._markdown_to_elements(f"Before\n\n{formula}\n\nAfter")

        assert [e.content for e in elements] == ["Before", "After"]

    @pytest.mark.parametrize("parser_class", [PyMuPDF4LLMParser, MarkerParser])
    def test_heading_levels_one_to_six(self, parser_class: type) -> None:
        """Deeper headings are headings, without their hashes, and keep their level."""
        markdown = "\n".join(f"{'#' * level} Level {level}" for level in range(1, 7)) + "\n#hashtag\n####### seven"

        elements = parser_class()._markdown_to_elements(markdown)

        assert [(e.element_type, e.content, e.metadata.category_depth) for e in elements[:6]] == [
            (ElementType.TITLE if level == 1 else ElementType.HEADING, f"Level {level}", level) for level in range(1, 7)
        ]
        assert [e.element_type for e in elements[6:]] == [ElementType.PARAGRAPH, ElementType.PARAGRAPH]

    def test_marker_keeps_heading_levels_when_enhancing_metadata(self) -> None:
        """A level read from the markdown is not flattened to 2, and nests the text under it."""
        parser = MarkerParser()
        elements = parser._markdown_to_elements("## Two\n### Three\nUnder three\n## Other\nUnder other")

        enhanced = parser._enhance_element_metadata(elements, {})

        assert [e.metadata.category_depth for e in enhanced] == [2, 3, None, 2, None]
        assert enhanced[2].metadata.parent_id == enhanced[1].metadata.element_id
        assert enhanced[4].metadata.parent_id == enhanced[3].metadata.element_id

    def test_a_pipe_in_a_sentence_is_not_a_table(self) -> None:
        """A table has outer pipes or a separator row."""
        line = "Name: Jane Example | Reference 000-00"

        elements = MarkerParser()._markdown_to_elements(f"{line}\n\n---\n")

        assert [(e.element_type, e.content) for e in elements] == [
            (ElementType.PARAGRAPH, line),
            (ElementType.PARAGRAPH, "---"),
        ]

    def test_table_without_outer_pipes(self) -> None:
        """A header followed by a separator row is a table."""
        elements = MarkerParser()._markdown_to_elements("Box | Amount\n--- | ---\n1 | 100.00\nAfter the table")

        assert [(e.element_type, e.content) for e in elements] == [
            (ElementType.TABLE, "Box | Amount\n--- | ---\n1 | 100.00"),
            (ElementType.PARAGRAPH, "After the table"),
        ]

    def test_image_links_are_not_text(self) -> None:
        """Marker writes a link for each picture; on a scanned page it is the only line."""
        separator = "-" * 48

        elements = MarkerParser()._markdown_to_elements(f"{{0}}{separator}\n\n![](_page_0_Picture_1.jpeg)\n")

        assert elements == []


class TestMarkerReportsGaps:
    """Marker's result names pages it gave no text for, like the other parsers."""

    def test_page_with_only_a_picture_is_reported(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """page_count comes from the file, so a last page Marker skipped is not forgotten."""
        monkeypatch.delenv("MARKER_USE_LLM", raising=False)
        pdf_path = tmp_path / "two.pdf"
        with fitz.open() as pdf:
            pdf.new_page().insert_text((72, 100), "Made-up words")
            pdf.new_page()
            pdf.save(pdf_path)
        separator = "-" * 48
        markdown = f"{{0}}{separator}\n\nMade-up words\n\n{{1}}{separator}\n\n![](_page_1_Picture_0.jpeg)"
        output = MagicMock(markdown=markdown, images={}, metadata={})

        with patch.dict(sys.modules, _fake_marker_modules()):
            parser = MarkerParser()
            parser._marker_available = True
            with patch.object(parser, "_process_without_llm", return_value=output):
                result = parser.parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        assert result.success is True, result.error_message
        assert result.metadata["page_count"] == 2
        assert result.metadata["pages_without_text"] == [2]
        assert "page(s) 2" in result.warnings[0]


class TestPyMuPDF4LLMKeepsTextLayer:
    """A page the markdown extraction returns nothing for is not lost if it has a text layer."""

    def test_searchable_scan_and_shaded_pages_keep_their_text(self, tmp_path: Path) -> None:
        """pymupdf4llm skips text lying over a picture or shading; the plain text layer is used."""
        pdf_path = tmp_path / "packet.pdf"
        picture = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 80), False)
        picture.clear_with(200)
        with fitz.open() as pdf:
            pdf.new_page().insert_text((72, 100), "Made-up cover letter")
            scan = pdf.new_page()
            scan.insert_image(scan.rect, pixmap=picture)
            scan.insert_text((72, 100), "Made-up scanned wages", render_mode=3)  # invisible OCR layer
            shaded = pdf.new_page()
            for row in range(5):
                shaded.draw_rect(fitz.Rect(60, 86 + row * 20, 400, 104 + row * 20), fill=(0.9, 0.9, 0.9))
                shaded.insert_text((72, 100 + row * 20), f"Made-up shaded amount {row}")
            pdf.save(pdf_path)

        router = DocumentRouter()
        router.parser_registry.register(PyMuPDF4LLMParser(), [DocumentFormat.PDF])
        document, result = router.process_document(source_path=pdf_path)

        by_page = {page: " ".join(e.content for e in result.elements if e.page_number == page) for page in (1, 2, 3)}
        assert by_page[1] == "Made-up cover letter"
        assert by_page[2] == "Made-up scanned wages"
        assert all(f"Made-up shaded amount {row}" in by_page[3] for row in range(5))
        assert "Made-up scanned wages" in (result.raw_content or "")
        assert document.status == ProcessingStatus.REQUIRES_REVIEW
        assert document.metadata["pages_from_text_layer"] == [2, 3]
        assert "pages_without_text" not in document.metadata
        assert "page(s) 2, 3" in document.metadata["parser_warnings"][0]

    def test_lines_left_out_of_a_page_are_added_to_it(self, tmp_path: Path) -> None:
        """Part of a page can go missing: a sideways label and text over a picture, beside text that is kept."""
        pdf_path = tmp_path / "form.pdf"
        _write_report_pdf(pdf_path)
        picture = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 80), False)
        picture.clear_with(200)
        with fitz.open(pdf_path) as pdf:
            pdf[1].insert_text((40, 500), "Made-up sideways label 4321", rotate=90)
            pdf[2].insert_image(fitz.Rect(50, 300, 550, 700), pixmap=picture)
            pdf[2].insert_text((72, 400), "Made-up account over the picture 7788")
            pdf.saveIncr()

        router = DocumentRouter()
        router.parser_registry.register(PyMuPDF4LLMParser(), [DocumentFormat.PDF])
        document, result = router.process_document(source_path=pdf_path)

        by_page = {page: "\n".join(e.content for e in result.elements if e.page_number == page) for page in (1, 2, 3)}
        assert "Made-up sideways label 4321" in by_page[2]
        assert "Made-up account over the picture 7788" in by_page[3]
        assert by_page[2].count("Words on the second page.") == 1
        assert by_page[3].count("Words on the third page.") == 1
        assert "Made-up sideways label 4321" in (result.raw_content or "")
        assert [e.element_type for e in result.elements].count(ElementType.TABLE) == 1
        assert document.status == ProcessingStatus.REQUIRES_REVIEW
        assert document.metadata["pages_from_text_layer"] == [2, 3]

    @pytest.mark.parametrize(
        "label",
        [
            "Deceased filed",  # its letters also occur in the cell
            "Capital schedule",  # its words do too
            "capital gain",  # it is inside the cell, so a second copy of the cell seems to hold it
        ],
    )
    def test_repeated_merged_cells_do_not_hide_a_left_out_line(self, tmp_path: Path, label: str) -> None:
        """Markdown writes a merged cell once for each column, and the copies must not stand in for lost text."""
        pdf_path = tmp_path / "merged.pdf"
        columns, rows = [72, 220, 370, 520], [100, 122, 144, 166]
        with fitz.open() as pdf:
            page = pdf.new_page()
            for y in rows:
                page.draw_line((columns[0], y), (columns[-1], y))
            for x in columns:
                page.draw_line((x, rows[0]), (x, rows[2] if x in columns[1:-1] else rows[-1]))  # last row is one cell
            for r, row in enumerate([("Box", "Item", "Amount"), ("7", "Fees", "100")]):
                for c, cell in enumerate(row):
                    page.insert_text((columns[c] + 4, rows[r] + 15), cell)
            page.insert_text((76, rows[2] + 15), "Qualified dividends and capital gain schedule")
            page.insert_text((40, 500), label, rotate=90)
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        assert result.elements[0].content.count("Qualified dividends") == 3  # what hides the loss
        assert [e.content for e in result.elements[1:]] == [label]
        assert result.metadata["pages_from_text_layer"] == [1]

    @pytest.mark.parametrize(
        ("merged", "elsewhere", "lost"),
        [
            (["12,500"], ["Adjusted gross income 12,500"], "2,500"),  # inside an amount printed twice
            (["Not", "applicable"], ["Not filed", "State rules applicable"], "Not applicable"),
            (["Amended return"], [], "Amended return"),  # the same text as the merged cell
            (["Interest | Tips"], [], "Interest | Tips"),  # the markdown splits it into two cells
        ],
        ids=["amount-printed-twice", "wrapped-cell-words-elsewhere", "equal-to-the-cell", "a-bar-in-the-cell"],
    )
    def test_a_copy_of_a_merged_cell_does_not_stand_in_for_a_left_out_line(
        self,
        tmp_path: Path,
        merged: list[str],
        elsewhere: list[str],
        lost: str,
    ) -> None:
        """The cell is printed once more for the column it also covers, and that copy is not on the page."""
        pdf_path = tmp_path / "refund.pdf"
        columns, rows = [72, 220, 370, 520], [100, 122, 144, 151 + 15 * len(merged)]
        with fitz.open() as pdf:
            page = pdf.new_page()
            for y in rows:
                page.draw_line((columns[0], y), (columns[-1], y))
            for i, x in enumerate(columns):
                page.draw_line((x, rows[0]), (x, rows[2] if i == 2 else rows[3]))  # one cell for both states
            for r, row in enumerate([["Item", "Federal", "State"], ["Wages", "900", "800"]]):
                for c, cell in enumerate(row):
                    page.insert_text((columns[c] + 4, rows[r] + 15), cell)
            page.insert_text((columns[0] + 4, rows[2] + 15), "Refund")
            for line, text in enumerate(merged):
                page.insert_text((columns[1] + 4, rows[2] + 15 + 15 * line), text)
            for line, text in enumerate(elsewhere):
                page.insert_text((72, 250 + 30 * line), text)
            page.insert_text((40, 500), lost, rotate=90)
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        # By words: a wrapped cell's own lines may be what is added where the lost line was found in the cell
        added = [" ".join(e.content.split()) for e in result.elements if e.metadata.extra.get("from_text_layer")]
        assert added == [lost]
        assert result.metadata["pages_from_text_layer"] == [1]

    @staticmethod
    def _ruled_table(
        page: fitz.Page,
        cells: dict[tuple[int, int], str],
        joined: tuple[int, int, int, int],
        *,
        width: int = 110,
        origin: tuple[int, int] = (72, 100),
    ) -> None:
        """A table of 40 point rows whose one merged cell runs from ``joined[:2]`` to ``joined[2:]``."""
        first_row, first_column, last_row, last_column = joined
        rows = 1 + max(row for row, _ in cells)
        columns = 1 + max(last_column, *(column for _, column in cells))
        for row in range(rows):
            for column in range(columns):
                merged = first_row <= row <= last_row and first_column <= column <= last_column
                if merged and (row, column) != (first_row, first_column):
                    continue
                below, beside = (last_row, last_column) if merged else (row, column)
                corner = fitz.Point(origin[0] + column * width, origin[1] + row * 40)
                opposite = fitz.Point(origin[0] + (beside + 1) * width, origin[1] + (below + 1) * 40)
                page.draw_rect(fitz.Rect(corner, opposite), width=0.7)
        for (row, column), text in cells.items():
            page.insert_text((origin[0] + column * width + 3, origin[1] + row * 40 + 12), text, fontsize=9)

    @pytest.mark.parametrize("rise", [0.0, 4.0], ids=["level", "raised-mark"])
    @pytest.mark.parametrize("lost", [None, "Employer(a)"], ids=["nothing-lost", "same-text-outside"])
    def test_a_heading_merged_over_two_rows(self, rise: float, lost: str | None, tmp_path: Path) -> None:
        """It is printed as the column's name and again as the fill, whose letters can come out in another order."""
        pdf_path = tmp_path / "wages.pdf"
        cells = {(0, 1): "Wages", (0, 2): "Tips", (1, 1): "Box", (1, 2): "Box", (2, 0): "Alpha", (2, 1): "100"}
        with fitz.open() as pdf:
            page = pdf.new_page()
            self._ruled_table(page, cells, joined=(0, 0, 1, 0))
            page.insert_text((75, 130), "Employer", fontsize=10)
            page.insert_text((76 + fitz.get_text_length("Employer", fontsize=10), 130 - rise), "(a)", fontsize=10)
            if lost:
                page.insert_text((40, 500), lost, rotate=90)
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        assert any(e.element_type == ElementType.TABLE for e in result.elements)
        # A lost line is added. The heading, which is printed with the mark first, may be added with it
        added = {e.content for e in result.elements if e.metadata.extra.get("from_text_layer")}
        assert added == ({lost} if lost else set())

    def test_each_table_loses_only_its_own_copies(self, tmp_path: Path) -> None:
        """A small table can read like the start of a larger one that is printed before it."""
        pdf_path = tmp_path / "two.pdf"
        small = {(0, 0): "Code", (0, 1): "Box", (1, 0): "Fee"}
        large = {(0, 0): "Code", (0, 1): "Box", (1, 0): "Fee", (1, 1): "Fee", (2, 0): "Due"}
        with fitz.open() as pdf:
            page = pdf.new_page()
            self._ruled_table(page, small, joined=(1, 0, 1, 1), width=60, origin=(400, 100))
            self._ruled_table(page, large, joined=(2, 0, 2, 1), width=100, origin=(72, 130))
            page.insert_text((40, 500), "Due", rotate=90)
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        tables = [e.content for e in result.elements if e.element_type == ElementType.TABLE]
        assert [table.count("Due") for table in tables] == [2, 0]  # the larger one is printed first
        assert [e.content for e in result.elements if e.metadata.extra.get("from_text_layer")] == ["Due"]

    def test_link_like_text_in_two_cells_does_not_hide_the_cells_between(self, tmp_path: Path) -> None:
        """Read across a whole row, "](b:" and a later ")" look like the target of one markdown link."""
        pdf_path = tmp_path / "keys.pdf"
        cells = {(0, 0): "Key", (0, 1): "Text", (0, 2): "Note", (1, 0): "a](b:", (1, 1): "middle words", (1, 2): "c)"}
        with fitz.open() as pdf:
            page = pdf.new_page()
            for x in (72, 182, 292, 402):
                page.draw_line((x, 100), (x, 180))
            for y in (100, 140, 180):
                page.draw_line((72, y), (402, y))
            for (row, column), text in cells.items():
                page.insert_text((75 + column * 110, 112 + row * 40), text, fontsize=9)
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        assert any(e.element_type == ElementType.TABLE for e in result.elements)
        assert [e.content for e in result.elements if e.metadata.extra.get("from_text_layer")] == []

    def test_a_label_in_a_table_that_is_in_no_cell_is_kept(self, tmp_path: Path) -> None:
        """A totals row ruled only under its amounts leaves the label inside the table's outline."""
        pdf_path = tmp_path / "fees.pdf"
        with fitz.open() as pdf:
            page = pdf.new_page()
            for y in (100, 130, 160):
                page.draw_line((72, y), (460, y))
            page.draw_line((200, 190), (460, 190))
            for x in (72, 200, 330, 460):
                page.draw_line((x, 100), (x, 160 if x == 72 else 190))
            rows = [("Fee", "2024", "2025"), ("Total advisory fees", "1,100.00", "1,250.00")]
            rows.append(("", "1,400.00", "1,610.00"))
            for n, row in enumerate(rows):
                for x, text in zip((75, 203, 333), row, strict=True):
                    page.insert_text((x, 118 + 30 * n), text, fontsize=9)
            page.insert_text((75, 178), "Total", fontsize=9)
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        assert any(e.element_type == ElementType.TABLE for e in result.elements)
        assert "Total" in [e.content for e in result.elements if e.metadata.extra.get("from_text_layer")]

    def test_a_cell_holding_a_bar_adds_nothing(self, tmp_path: Path) -> None:
        """The markdown splits the cell at its bar, and a later cell shares what follows the bar."""
        pdf_path = tmp_path / "status.pdf"
        cells = {(0, 0): "Item", (0, 1): "Value", (1, 0): "Single|Joint", (2, 0): "Head|Joint", (2, 1): "900"}
        with fitz.open() as pdf:
            self._ruled_table(pdf.new_page(), cells, joined=(1, 0, 1, 1), width=150)
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        assert any(e.element_type == ElementType.TABLE for e in result.elements)
        assert [e.content for e in result.elements if e.metadata.extra.get("from_text_layer")] == []

    @pytest.mark.parametrize("lost", [None, "Total due"], ids=["nothing-lost", "a-hidden-line"])
    def test_a_rotated_page_with_a_table(self, lost: str | None, tmp_path: Path) -> None:
        """pymupdf4llm turns the page upright, and its table positions are in the upright coordinates."""
        pdf_path = tmp_path / "turned.pdf"
        with fitz.open() as pdf:
            page = pdf.new_page()
            cells = {(0, 0): "Total", (0, 1): "due", (1, 1): "900", (2, 2): "50"}
            self._ruled_table(page, cells, joined=(1, 0, 2, 0))
            if lost:
                page.insert_text((72, 500), lost, render_mode=3)
            page.set_rotation(90)
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        assert any(e.element_type == ElementType.TABLE for e in result.elements)
        added = [e.content for e in result.elements if e.metadata.extra.get("from_text_layer")]
        assert added == ([lost] if lost else [])

    def test_an_equal_wrapped_and_unwrapped_cell_are_both_counted(self, tmp_path: Path) -> None:
        """One text written over two lines in one cell and over one in another is on the page twice."""
        pdf_path = tmp_path / "totals.pdf"
        columns, rows = [72, 220, 370], [100, 138, 160]
        with fitz.open() as pdf:
            page = pdf.new_page()
            for y in rows:
                page.draw_line((columns[0], y), (columns[-1], y))
            for x in columns:
                page.draw_line((x, rows[0]), (x, rows[-1]))
            for offset, words in [(15, ["Total", "Filing"]), (30, ["qualified", "status"])]:
                for c, word in enumerate(words):
                    page.insert_text((columns[c] + 4, rows[0] + offset), word)
            page.insert_text((columns[0] + 4, rows[1] + 15), "Total qualified")
            page.insert_text((columns[1] + 4, rows[1] + 15), "Single")
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        assert "|Total<br>qualified|" in result.elements[0].content
        assert "|Total qualified|" in result.elements[0].content
        assert len(result.elements) == 1
        assert result.warnings == []

    def test_equal_wrapped_cells_drawn_line_by_line_are_not_counted_as_left_out(self, tmp_path: Path) -> None:
        """Lines drawn across the columns part a wrapped cell in the text layer, though nothing is missing."""
        pdf_path = tmp_path / "wrapped.pdf"
        columns, rows = [72, 220, 370], [100, 122, 160]
        with fitz.open() as pdf:
            page = pdf.new_page()
            for y in rows:
                page.draw_line((columns[0], y), (columns[-1], y))
            for x in columns:
                page.draw_line((x, rows[0]), (x, rows[-1]))
            for c, heading in enumerate(["Federal", "State"]):
                page.insert_text((columns[c] + 4, rows[0] + 15), heading)
            for offset, words in [(15, "Not"), (30, "applicable")]:
                for c in range(2):
                    page.insert_text((columns[c] + 4, rows[1] + offset), words)
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        assert result.elements[0].content.count("Not<br>applicable") == 2
        assert len(result.elements) == 1
        assert result.warnings == []

    def test_a_link_target_is_not_read_as_part_of_the_line(self, tmp_path: Path) -> None:
        """A link's target is written inside the line, which must not make the line look left out."""
        pdf_path = tmp_path / "link.pdf"
        with fitz.open() as pdf:
            page = pdf.new_page()
            width = fitz.get_text_length("made-up guidance", fontname="hebo")
            page.insert_text((72, 100), "made-up guidance", fontname="hebo")
            page.insert_text((72 + width, 100), "-notes")  # one word across the link and the text after it
            box = fitz.Rect(72, 90, 72 + width, 104)
            page.insert_link({"kind": fitz.LINK_URI, "from": box, "uri": "https://example.test/a_(b)?q=1"})
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        assert "(https://example.test/a_(b)?q=1)" in result.elements[0].content
        assert len(result.elements) == 1
        assert result.warnings == []

    def test_text_drawn_twice_for_bold_or_shadow_is_not_counted_as_left_out(self, tmp_path: Path) -> None:
        """The text layer holds both copies of a doubled heading and the markdown one: nothing is missing."""
        pdf_path = tmp_path / "bold.pdf"
        with fitz.open() as pdf:
            page = pdf.new_page()
            page.insert_text((72, 100), "Made Up Shadow Heading", fontsize=18, color=(0.6, 0.6, 0.6))
            page.insert_text((73.5, 101.5), "Made Up Shadow Heading", fontsize=18)
            page.insert_text((72, 140), "Ordinary made-up body text.")
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        assert [e.content for e in result.elements].count("Ordinary made-up body text.") == 1
        assert sum("Shadow Heading" in e.content for e in result.elements) == 1
        assert result.warnings == []
        assert "pages_from_text_layer" not in result.metadata

    def test_a_left_out_stamp_whose_letters_are_in_the_body_adds_only_the_stamp(self, tmp_path: Path) -> None:
        """The stamp looks present in the body, which must not bring the whole page back a second time."""
        pdf_path = tmp_path / "will.pdf"
        body = ["Made-up last will of Jane Roe.", "Keep one copy with the executor.", "The house passes to Sam."]
        with fitz.open() as pdf:
            page = pdf.new_page()
            for number, line in enumerate(body):
                page.insert_text((72, 100 + number * 40), line)
            page.insert_text((40, 500), "COPY", rotate=90)
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        contents = [e.content for e in result.elements]
        assert contents.count("COPY") == 1
        assert [sum(content.count(line) for content in contents) for line in body] == [1, 1, 1]

    def test_a_left_out_amount_that_repeats_a_kept_one_is_the_only_one_added(self, tmp_path: Path) -> None:
        """Two boxes hold the same amount and one of them is dropped, with its label."""
        pdf_path = tmp_path / "statement.pdf"
        kept = ["Box 1 wages paid by Acme", "85,000.00", "Box 2 federal tax withheld", "12,400.00"]
        with fitz.open() as pdf:
            page = pdf.new_page()
            for number, line in enumerate(kept):
                page.insert_text((72, 100 + number * 30), line)
            for row, text in enumerate(["Box 3 social security wages", "85,000.00"]):
                page.draw_rect(fitz.Rect(66, 286 + row * 20, 300, 304 + row * 20), fill=(0.9, 0.9, 0.9))
                page.insert_text((72, 300 + row * 20), text)
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        text = "\n".join(e.content for e in result.elements)
        assert {line: text.count(line) for line in [*kept, "Box 3 social security wages"]} == {
            "Box 1 wages paid by Acme": 1,
            "85,000.00": 2,
            "Box 2 federal tax withheld": 1,
            "12,400.00": 1,
            "Box 3 social security wages": 1,
        }

    def test_text_added_from_the_text_layer_has_its_ligatures_spelled_out(self, tmp_path: Path) -> None:
        """A ligature character would keep the words from being found by a search."""
        pdf_path = tmp_path / "ligatures.pdf"
        font = fitz.Font("helv")
        with fitz.open() as pdf:
            page = pdf.new_page()
            writer = fitz.TextWriter(page.rect)
            writer.append((72, 90), "An ordinary line of made-up body text.", font=font, fontsize=11)
            for row, text in enumerate(["The \ufb01nancial of\ufb01ce reported 4,200", "Cash\ufb02ow bene\ufb01t"]):
                page.draw_rect(fitz.Rect(66, 186 + row * 20, 460, 204 + row * 20), fill=(0.9, 0.9, 0.9))
                writer.append((72, 200 + row * 20), text, font=font, fontsize=11)
            writer.write_text(page)
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        text = "\n".join(e.content for e in result.elements)
        assert result.metadata["pages_from_text_layer"] == [1]
        assert "financial office" in text
        assert "Cashflow benefit" in text

    def test_amounts_in_the_first_row_of_a_table_keep_their_commas_and_points(self, tmp_path: Path) -> None:
        """pymupdf4llm turns off a MuPDF correction, which scrambled the punctuation of a first row."""
        pdf_path = tmp_path / "schedule.pdf"
        rows = [("Interest, First Bank", "1,250.00", "1,310.25"), ("Total", "3,650.50", "3,823.00")]
        columns = [72, 260, 370, 480]
        with fitz.open() as pdf:
            page = pdf.new_page()
            for number in range(len(rows) + 1):
                page.draw_line((columns[0], 100 + number * 22), (columns[-1], 100 + number * 22))
            for x in columns:
                page.draw_line((x, 100), (x, 100 + len(rows) * 22))
            for number, row in enumerate(rows):
                for column, cell in enumerate(row):
                    page.insert_text((columns[column] + 4, 115 + number * 22), cell)
            pdf.save(pdf_path)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(pdf_path), format=DocumentFormat.PDF))

        text = "\n".join(e.content for e in result.elements)
        for cell in (cell for row in rows for cell in row):
            assert cell in text


def _with_a_damaged_image_entry(path: Path) -> None:
    """A readable page whose resources hold an image entry that is no dictionary and has a non-UTF-8 name."""
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((72, 72), "Made-up text that is perfectly readable.")
        kind, value = pdf.xref_get_key(page.xref, "Resources")
        target = (int(value.split()[0]), "XObject") if kind == "xref" else (page.xref, "Resources/XObject")
        pdf.xref_set_key(*target, "<</QQ 0>>")
        data = pdf.tobytes()
    assert b"/QQ 0" in data
    path.write_bytes(data.replace(b"/QQ 0", b"/\xe9Q 0"))


@pytest.mark.parametrize("failure", [None, RecursionError], ids=["a damaged entry", "forms nested too deeply"])
def test_images_that_cannot_be_listed_do_not_lose_the_text(
    failure: type[Exception] | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The images are only counted, so a page that cannot count them still has its text."""
    path = tmp_path / "odd-name.pdf"
    _with_a_damaged_image_entry(path)
    if failure:

        def listing(*args: object, **kwargs: object) -> list[object]:
            raise failure

        monkeypatch.setattr(fitz.Page, "get_images", listing)

    result = PyMuPDFParser().parse(Document(format=DocumentFormat.PDF, source_path=str(path)))

    assert result.success, result.error_message
    assert [element.content for element in result.elements] == ["Made-up text that is perfectly readable."]
    assert "Page 1: its images could not be listed" in result.warnings


class TestPyMuPDFParserUntrustedInput:
    """A file that only claims to be a PDF, and a PDF whose document information is hostile."""

    def test_a_file_that_is_not_a_pdf_is_refused(self, tmp_path: Path) -> None:
        # MuPDF opens SVG, EPUB and images too, whatever the file is called
        path = tmp_path / "drawing.pdf"
        path.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100">'
            '<text x="10" y="40">Made-up words</text></svg>',
            encoding="utf-8",
        )

        result = PyMuPDFParser().parse(Document(source_path=str(path), format=DocumentFormat.PDF))

        assert result.success is False
        assert result.elements == []
        assert "not a PDF" in (result.error_message or "")

    def test_control_characters_and_overlong_values_are_cleaned_from_the_information(self, tmp_path: Path) -> None:
        path = tmp_path / "hostile.pdf"
        with fitz.open() as pdf:
            pdf.new_page().insert_text((72, 100), "Made-up words.")
            pdf.set_metadata({"title": "Made\x00up\x1b[31m\x7f\x9btitle", "keywords": "k" * 100_000})
            pdf.save(path)

        result = PyMuPDFParser().parse(Document(source_path=str(path), format=DocumentFormat.PDF))

        assert result.success is True
        title = result.metadata["title"]
        assert not [char for char in title if ord(char) < 32 or 127 <= ord(char) < 160]
        assert title.startswith("Made")
        assert title.endswith("title")
        assert len(result.metadata["keywords"]) == 4096

    def test_a_failure_to_open_keeps_its_cause(self, tmp_path: Path) -> None:
        path = tmp_path / "broken.pdf"
        path.write_bytes(b"%PDF-1.7\n")

        with patch("data_ingestor.parsers.pdf_parser.fitz.open", side_effect=RuntimeError("synthetic cause")):
            result = PyMuPDFParser().parse(Document(source_path=str(path), format=DocumentFormat.PDF))

        assert result.success is False
        assert "synthetic cause" in (result.error_message or "")


def _write_page(path: Path, lines: list[str], *, font: str = "helv", leading: float = 14) -> None:
    """One page with the given lines, close enough together to be one text block."""
    pdf = fitz.open()
    page = pdf.new_page()
    writer = fitz.TextWriter(page.rect)
    face = fitz.Font(font)
    for number, line in enumerate(lines):
        writer.append((72, 100 + leading * number), line, font=face, fontsize=11)
    writer.write_text(page)
    pdf.save(path)
    pdf.close()


def _write_ruled_table(path: Path, *, merged: bool) -> None:
    """A ruled table of three columns. Merged: one cell of the last column covers the last two rows."""
    pdf = fitz.open()
    page = pdf.new_page()
    xs, ys = [72, 250, 360, 470], [100, 124, 148, 172]
    for y in (ys[0], ys[1], ys[3]):
        page.draw_line((xs[0], y), (xs[-1], y))
    page.draw_line((xs[0], ys[2]), (xs[2] if merged else xs[-1], ys[2]))
    for x in xs:
        page.draw_line((x, ys[0]), (x, ys[-1]))

    def cell(column: int, row: int, text: str, note: str = "") -> None:
        x, y = xs[column] + 4, ys[row] + 17
        page.insert_text((x, y), text, fontsize=10)
        if note:
            page.insert_text((x + fitz.get_text_length(text, fontsize=10), y - 4.5), note, fontsize=6)

    for column, heading in enumerate(["Tax year", "Deficiency", "Assessed"]):
        cell(column, 0, heading)
    cell(0, 1, "2022")
    cell(1, 1, "4,000", "" if merged else "1")
    cell(2, 1, "9,500")
    cell(0, 2, "2023")
    cell(1, 2, "5,500")
    if not merged:
        cell(2, 2, "18,000", "2")
    pdf.save(path)
    pdf.close()


def _write_runs(path: Path, lines: list[list[tuple]], strike: str = "") -> None:
    """One page of lines, each made of pieces set end to end: (text, font, size, rise, gap, colour).

    The last three default to 0, 0 and black. A line is drawn through the piece that reads ``strike``.
    """
    pdf = fitz.open()
    page = pdf.new_page()
    for number, pieces in enumerate(lines):
        x = 72.0
        for piece in pieces:
            text, font, size, rise, gap, colour = (*piece, 0, 0, (0, 0, 0))[:6]
            face = fitz.Font(font)
            writer = fitz.TextWriter(page.rect, color=colour)
            end = x + gap + face.text_length(text, fontsize=size)
            writer.append((x + gap, 100 + 40 * number - rise), text, font=face, fontsize=size)
            writer.write_text(page)
            if text == strike:  # short of the end, so that the next piece is not read as struck too
                page.draw_line((x + gap, 96 + 40 * number), (end - 1, 96 + 40 * number))
            x = end
    pdf.save(path)
    pdf.close()


def _parsed_text(path: Path, parser: BaseParser | None = None) -> str:
    result = (parser or PyMuPDF4LLMParser()).parse(Document(source_path=str(path), format=DocumentFormat.PDF))
    assert result.success is True, result.error_message
    return "\n".join(element.content for element in result.elements)


class TestPyMuPDF4LLMSaysWhatThePageSays:
    """Values the default parser used to change or lose."""

    @pytest.mark.parametrize(
        ("pieces", "kept"),
        [
            ([("Pay $500", "helv", 11), ("1", "helv", 6), (".", "helv", 11)], "$500 1."),
            ([("Balance due: $500.", "helv", 11), ("2", "helv", 6), (" See note.", "helv", 11)], "$500. 2 See"),
            ([("On lines 12,", "helv", 11), ("3", "helv", 6)], "12, 3"),
            ([("Account", "helv", 11), (" ", "helv", 3.5), ("holder", "hebo", 11)], "Account **holder**"),
            ([("Cost (500)", "helv", 11), ("2", "helv", 6)], "(500) 2"),
            ([("Total for the year ", "helv", 11), ("*", "helv", 8), ("500 estimated", "helv", 11)], "- 500"),
        ],
        ids=["note-then-period", "period-then-note", "comma-then-note", "tiny-space", "note-after-a-bracket", "star"],
    )
    def test_a_note_number_or_a_small_space_is_not_closed_up(
        self,
        tmp_path: Path,
        pieces: list[tuple],
        kept: str,
    ) -> None:
        _write_runs(tmp_path / "apart.pdf", [pieces])

        assert kept in _parsed_text(tmp_path / "apart.pdf")

    @pytest.mark.parametrize(
        ("left", "right"),
        [
            (" \u05d0\u05d1", "\u05d2\u05d3"),
            (" \u0627\u0628", "\u062c\u062f"),
            ("\u0661 ", "\u0662"),
            ("Total", "\ufffd500"),
        ],
        ids=["hebrew", "arabic", "arabic-digits", "unmapped-glyph"],
    )
    def test_spans_with_an_edge_that_cannot_be_read_are_left_as_they_are(self, left: str, right: str) -> None:
        """A space may be there unseen: at the far end of right-to-left text, or as a glyph with no character.

        A drawn page cannot make either: PyMuPDF puts each space in a span of its own.
        """
        spans = [
            {
                "flags": 0,
                "char_flags": 0,
                "color": 0,
                "block": 0,
                "line": 0,
                "font": "F",
                "size": 10.0,
                "text": text,
                "bbox": fitz.Rect(x, 90, x + 10, 102),
                "origin": (x, 100),
            }
            for text, x in ((left, 10), (right, 20))
        ]

        pymupdf4llm_fixes._join_touching(SimpleNamespace(extractDICT=lambda: {"blocks": []}), [[None, spans]])

        assert spans[1]["text"] == right

    @pytest.mark.parametrize(("render_mode", "offsets"), [(2, (0,)), (0, (0, 0.2))], ids=["outlined", "overprinted"])
    def test_a_note_number_drawn_heavier_is_not_closed_up(
        self,
        tmp_path: Path,
        render_mode: int,
        offsets: tuple[float, ...],
    ) -> None:
        """It has the amount's font and size, so only how it is drawn sets it apart."""
        pdf = fitz.open()
        page = pdf.new_page()
        page.insert_text((72, 100), "Total $500", fontsize=11)
        x = 72 + fitz.get_text_length("Total $500", fontsize=11)
        for offset in offsets:
            page.insert_text((x + offset, 100), "1", fontsize=11, render_mode=render_mode)
        pdf.save(tmp_path / "note.pdf")
        pdf.close()

        assert "$500 1" in _parsed_text(tmp_path / "note.pdf").replace("*", "")

    def test_two_linked_pieces_that_touch_keep_both_links(self, tmp_path: Path) -> None:
        pdf = fitz.open()
        page = pdf.new_page()
        x = 72.0
        for text, size, uri in (("Form1040", 11, "https://a.example/1040"), ("Guide", 10.5, "https://b.example/g")):
            width = fitz.get_text_length(text, fontsize=size)
            page.insert_text((x, 100), text, fontsize=size)
            page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(x, 88, x + width, 104), "uri": uri})
            x += width
        pdf.save(tmp_path / "links.pdf")
        pdf.close()

        text = _parsed_text(tmp_path / "links.pdf")

        assert "(https://a.example/1040)" in text, text
        assert "(https://b.example/g)" in text, text

    @pytest.mark.parametrize(
        ("lines", "kept"),
        [
            (["Returned deposit 1,250.00-", "Service fee 35.00-"], ["1,250.00-", "35.00-"]),
            (["The shares are on Schedule K-", "1 of the return."], ["Schedule K-"]),
            (["The open years are 2019-", "2023 for this filer."], ["2019-"]),
            (["The balance carried forward is -", "and no further entry."], ["is -"]),
        ],
        ids=["trailing-minus", "form-name", "range", "dash-alone"],
    )
    def test_a_hyphen_that_ends_a_line_is_kept(self, tmp_path: Path, lines: list[str], kept: list[str]) -> None:
        path = tmp_path / "hyphen.pdf"
        _write_page(path, lines)

        result = PyMuPDF4LLMParser().parse(Document(source_path=str(path), format=DocumentFormat.PDF))

        text = "\n".join(element.content for element in result.elements)
        assert all(part in text for part in kept), text
        # the mark that keeps the hyphen is taken out again
        assert HYPHEN_MARK not in text + result.raw_content

    def test_a_word_divided_at_a_line_end_is_still_joined(self, tmp_path: Path) -> None:
        _write_page(tmp_path / "word.pdf", ["The court held that the exam-", "ination was enough."], leading=13)

        assert "examination" in _parsed_text(tmp_path / "word.pdf")

    def test_a_box_a_dot_or_a_sign_that_starts_a_line_is_not_made_a_dash(self, tmp_path: Path) -> None:
        lines = ["■ No", "□ Yes, attach Form 8938", "● Single", "> $10,000 of assets", "† Estimated"]
        _write_page(tmp_path / "boxes.pdf", lines, font="china-s", leading=30)

        text = _parsed_text(tmp_path / "boxes.pdf")

        for line in lines:
            assert line in text, text

    def test_a_footnote_number_in_a_table_is_not_joined_to_the_amount(self, tmp_path: Path) -> None:
        _write_ruled_table(tmp_path / "notes.pdf", merged=False)

        text = _parsed_text(tmp_path / "notes.pdf")

        assert "|2022|4,000[1]|9,500|" in text, text
        assert "|2023|5,500|18,000[2]|" in text

    def test_a_covered_cell_takes_the_merged_cell_and_not_its_neighbour(self, tmp_path: Path) -> None:
        _write_ruled_table(tmp_path / "merged.pdf", merged=True)

        text = _parsed_text(tmp_path / "merged.pdf")

        assert "|2023|5,500|9,500|" in text, text

    @pytest.mark.parametrize("rotation", [90, 180, 270])
    def test_a_rotated_cropped_page_says_what_it_shows(self, tmp_path: Path, rotation: int) -> None:
        pdf = fitz.open()
        page = pdf.new_page(width=612, height=792)
        page.set_cropbox(fitz.Rect(36, 36, 576, 756))
        page.set_rotation(rotation)
        shown = ["Settlement summary", "Amount payable to client 48,250.00", "Fee retained (12,000.00)"]
        for number, line in enumerate(shown):
            at = fitz.Point(30, 60 + 30 * number) * page.derotation_matrix
            page.insert_text(at, line, fontsize=11, rotate=rotation)
        path = tmp_path / "cropped.pdf"
        pdf.save(path)
        pdf.close()
        with fitz.open(path) as saved:
            assert all(line in saved[0].get_text() for line in shown)

        text = _parsed_text(path)

        for line in shown:
            assert line in text, text

    @pytest.mark.parametrize(
        ("note_at", "crop", "rotation"),
        [((72, 30), (0, 60, 612, 792), 90), ((72, 770), (0, 0, 612, 740), 180), ((8, 400), (80, 0, 612, 792), 270)],
        ids=["top-90", "bottom-180", "left-270"],
    )
    def test_text_cropped_away_from_a_rotated_page_is_not_added(
        self,
        tmp_path: Path,
        note_at: tuple[int, int],
        crop: tuple[int, int, int, int],
        rotation: int,
    ) -> None:
        pdf = fitz.open()
        page = pdf.new_page(width=612, height=792)
        page.insert_text(note_at, "DRAFT", fontsize=11)
        page.insert_text((200, 200), "The filed figure is 48,250.00", fontsize=11)
        page.set_cropbox(fitz.Rect(*crop))
        page.set_rotation(rotation)
        path = tmp_path / "hidden.pdf"
        pdf.save(path)
        pdf.close()

        text = _parsed_text(path)

        assert "48,250.00" in text, text
        assert "DRAFT" not in text

    def test_the_fallback_parser_keeps_a_footnote_number_apart(self, tmp_path: Path) -> None:
        pdf = fitz.open()
        page = pdf.new_page()
        page.insert_text((72, 100), "The penalty is $1,000", fontsize=11)
        page.insert_text((72 + fitz.get_text_length("The penalty is $1,000", fontsize=11), 95.5), "1", fontsize=6)
        path = tmp_path / "raised.pdf"
        pdf.save(path)
        pdf.close()

        assert "$1,000[1]" in _parsed_text(path, PyMuPDFParser())

    @pytest.mark.parametrize("parser", [PyMuPDF4LLMParser, PyMuPDFParser], ids=["markdown", "fallback"])
    def test_a_value_that_only_sits_higher_than_its_label_is_not_bracketed(
        self,
        tmp_path: Path,
        parser: type[BaseParser],
    ) -> None:
        pdf = fitz.open()
        page = pdf.new_page()
        xs, ys = [72, 200, 300], [100, 124, 154]
        for y in ys:
            page.draw_line((xs[0], y), (xs[-1], y))
        for x in xs:
            page.draw_line((x, ys[0]), (x, ys[-1]))
        page.insert_text((76, 116), "Item", fontsize=10)
        page.insert_text((204, 116), "Amount", fontsize=10)
        # a label of two lines with the amount centred beside it, as HTML tables are printed
        for line, y in (("Gross wages reported by", 136), ("all employers this year", 148)):
            page.insert_text((xs[1] - 2 - fitz.get_text_length(line, fontsize=10), y), line, fontsize=10)
        page.insert_text((xs[1] + 2, 142), "1,250.00", fontsize=10)
        path = tmp_path / "centred.pdf"
        pdf.save(path)
        pdf.close()

        text = _parsed_text(path, parser())

        assert "1,250.00" in text, text
        assert "[1,250.00]" not in text

    def test_a_footnote_number_in_the_first_row_of_a_table_is_not_joined(self, tmp_path: Path) -> None:
        pdf = fitz.open()
        page = pdf.new_page()
        xs, ys = [72, 250, 360], [100, 124, 148]
        for y in ys:
            page.draw_line((xs[0], y), (xs[-1], y))
        for x in xs:
            page.draw_line((x, ys[0]), (x, ys[-1]))
        page.insert_text((76, 117), "Total tax due", fontsize=10)
        page.insert_text((254, 117), "4,000", fontsize=10)
        page.insert_text((254 + fitz.get_text_length("4,000", fontsize=10), 112.5), "1", fontsize=6)
        page.insert_text((76, 141), "Penalty", fontsize=10)
        page.insert_text((254, 141), "250", fontsize=10)
        path = tmp_path / "first-row.pdf"
        pdf.save(path)
        pdf.close()

        assert "|Total tax due|4,000[1]|" in _parsed_text(path)

    def test_an_all_capitals_word_divided_at_a_line_end_is_joined(self, tmp_path: Path) -> None:
        _write_page(tmp_path / "caps.pdf", ["ANY CLAIM FOR CONSEQUEN-", "TIAL DAMAGES IS WAIVED."], leading=13)

        assert "CONSEQUENTIAL DAMAGES" in _parsed_text(tmp_path / "caps.pdf")

    @pytest.mark.parametrize("rotation", [90, 270])
    def test_a_value_typed_onto_a_rotated_cropped_page_is_whole(self, tmp_path: Path, rotation: int) -> None:
        pdf = fitz.open()
        page = pdf.new_page(width=612, height=792)
        page.set_cropbox(fitz.Rect(1, 1, 611, 791))
        page.set_rotation(rotation)
        start = fitz.Point(72, 100) * page.derotation_matrix
        page.insert_text(start, "Settlement summary", fontsize=11, rotate=rotation)
        box = (fitz.Rect(72, 150, 372, 180) * page.derotation_matrix).normalize()
        page.add_freetext_annot(box, "Paid in full 4,500.00", fontsize=11, rotate=rotation)
        path = tmp_path / "typed.pdf"
        pdf.save(path)
        pdf.close()

        assert "Paid in full 4,500.00" in _parsed_text(path)

    @pytest.mark.parametrize("rotation", [90, 270])
    def test_a_rotated_sheet_split_in_two_shows_only_its_own_half(self, tmp_path: Path, rotation: int) -> None:
        pdf = fitz.open()
        page = pdf.new_page(width=1224, height=792)
        page.insert_text((72, 100), "Left half: amount due 100.00", fontsize=11)
        page.insert_text((700, 100), "Right half: balance of another client 999,999.99", fontsize=11)
        # split as tools do it: only the media box changes, and the crop box still names the whole sheet
        pdf.xref_set_key(page.xref, "CropBox", "[0 0 1224 792]")
        pdf.xref_set_key(page.xref, "MediaBox", "[0 0 612 792]")
        pdf.xref_set_key(page.xref, "Rotate", str(rotation))
        path = tmp_path / "split.pdf"
        pdf.save(path)
        pdf.close()

        text = _parsed_text(path)

        assert "amount due 100.00" in text, text
        assert "another client" not in text

    def test_a_rotated_page_under_an_inherited_crop_box_keeps_its_text(self, tmp_path: Path) -> None:
        pdf = fitz.open()
        page = pdf.new_page(width=612, height=792)
        page.insert_text((72, 100), "Opening line of the schedule", fontsize=11)
        page.insert_text((72, 760), "Closing total 48,250.00", fontsize=11)
        pages = int(pdf.xref_get_key(page.xref, "Parent")[1].split()[0])
        pdf.xref_set_key(pages, "CropBox", "[0 0 612 792]")
        page.set_rotation(90)
        path = tmp_path / "inherited.pdf"
        pdf.save(path)
        pdf.close()

        text = _parsed_text(path)

        assert "Opening line" in text, text
        assert "48,250.00" in text

    @pytest.mark.parametrize("parser", [PyMuPDF4LLMParser, PyMuPDFParser], ids=["markdown", "fallback"])
    def test_a_raised_ordinal_is_part_of_its_word_and_a_note_after_it_is_not(
        self,
        tmp_path: Path,
        parser: type[BaseParser],
    ) -> None:
        pdf = fitz.open()
        page = pdf.new_page()
        xs, ys = [72, 300], [100, 124, 148]
        for y in ys:
            page.draw_line((xs[0], y), (xs[-1], y))
        for x in (72, 180, 300):
            page.draw_line((x, ys[0]), (x, ys[-1]))
        page.insert_text((76, 117), "Form 1040", fontsize=10)
        page.insert_text((184, 117), "Status", fontsize=10)
        page.insert_text((76, 141), "Filing due", fontsize=10)
        x = 184.0
        for part, size, y in (("April 15", 10, 141), ("th", 6, 137), ("3", 6, 137)):
            page.insert_text((x, y), part, fontsize=size)
            x += fitz.get_text_length(part, fontsize=size)
        path = tmp_path / "ordinal.pdf"
        pdf.save(path)
        pdf.close()

        text = _parsed_text(path, parser())

        assert "April 15th[3]" in text, text

    def test_a_word_or_amount_in_two_sizes_or_styles_is_not_spaced(self, tmp_path: Path) -> None:
        lines = [
            [("The D", "tiro", 11), ("EFENDANT", "tiro", 8.5), (" moves.", "tiro", 11)],  # small capitals
            [("Re: ", "tiro", 11), ("M", "tibo", 11), ("EMORANDUM", "tibo", 8.5), (" filed.", "tiro", 11)],
            [("Total due $1,234", "helv", 11), (".56", "helv", 8), (" today.", "helv", 11)],  # small cents
            [("A ", "helv", 11), ("non", "hebo", 11), ("refundable deposit.", "helv", 11)],
            [("Id", "tiit", 11), (". at 5; (", "tiro", 11), ("see", "tiit", 11), (") too.", "tiro", 11)],
            # sizes a fraction apart, as some tools rewrite a page
            [("Tax year 20", "helv", 9.86), ("16 is open.", "helv", 9.89)],
            [("FEE $1,234", "cour", 11), (".56", "cour", 8)],  # a line written as code
        ]
        _write_runs(tmp_path / "runs.pdf", lines)

        result = PyMuPDF4LLMParser().parse(
            Document(source_path=str(tmp_path / "runs.pdf"), format=DocumentFormat.PDF),
        )

        text = "\n".join(element.content for element in result.elements)
        for expected in (
            "The DEFENDANT moves.",
            "Re: **MEMORANDUM** filed.",
            "Total due $1,234.56 today.",
            "A **non**refundable deposit.",
            "_Id_. at 5; (_see_) too.",
            "Tax year 2016 is open.",
            "FEE $1,234.56",
        ):
            assert expected in text, text
        assert not any("\U0010fff0" <= char <= "\U0010ffff" for char in text + result.raw_content)

    @pytest.mark.parametrize(
        ("pieces", "kept"),
        [
            ([("The fee is $500", "helv", 11), ("1", "helv", 6, 4.5)], "$500 [1]"),
            ([("Pay $500", "helv", 11), ("1", "helv", 6)], "$500 1"),
            ([("Line 4", "tiro", 11), ("500", "china-s", 11)], "Line 4 500"),
            ([("Signed by ", "hebo", 11), ("Jane Roe", "helv", 11)], "**Signed by** Jane Roe"),
            ([("Non", "hebo", 11), ("refundable", "helv", 11, 0, 1.3)], "**Non** refundable"),
            ([("Non", "hebo", 11), ("refundable", "helv", 11, 0, -3)], "**Non** refundable"),
            ([("Area x", "helv", 11), ("n", "helv", 7, -2.5)], "Area x n"),
            ([("Due", "helv", 11), ("1", "helv", 6, 4.5), ("a", "hebo", 6, 4.5)], "[1] **[a]**"),
            ([("Paid", "helv", 11), ("nothing", "hebo", 11, 0, 0, (1, 1, 1))], "Paid **nothing**"),
            ([("old", "helv", 11), ("new", "helv", 11)], "~~old~~ new"),
            ([("\u2022", "china-s", 11), ("500", "hebo", 11), (" shares", "helv", 11)], "- **500** shares"),
        ],
        ids=[
            "footnote-mark",
            "small-number-on-the-line",
            "numbers-in-two-typefaces",
            "space-before-a-new-style",
            "narrow-gap",
            "overprint",
            "subscript",
            "two-marks",
            "white-text",
            "struck-and-live",
            "bullet",
        ],
    )
    def test_what_a_page_shows_apart_stays_apart(self, tmp_path: Path, pieces: list[tuple], kept: str) -> None:
        _write_runs(tmp_path / "apart.pdf", [pieces], strike="old")

        text = _parsed_text(tmp_path / "apart.pdf")

        assert kept in text, text

    def test_text_added_after_the_page_is_not_joined_to_the_label_it_touches(self, tmp_path: Path) -> None:
        pdf = fitz.open()
        page = pdf.new_page()
        page.insert_text((72, 100), "Total", fontsize=10)
        page.insert_text((300, 100), "as filed and then amended", fontsize=10)
        page.insert_text((72, 200), "Signed by the filer", fontsize=10)
        # an entry stamped onto the form later, in another typeface, starting where the label ends
        page.insert_text((72 + fitz.get_text_length("Total", fontsize=10), 100), "500", fontsize=10, fontname="tiro")
        pdf.save(tmp_path / "stamped.pdf")
        pdf.close()

        assert "Total 500" in _parsed_text(tmp_path / "stamped.pdf")

    @pytest.mark.parametrize(
        ("pieces", "heading"),
        [
            ([("O", "tiro", 18), ("RDER", "tiro", 14)], "ORDER"),
            ([("(", "tiro", 11), ("Order)", "tiro", 18)], "(Order)"),
        ],
        ids=["small-capitals", "small-piece-first"],
    )
    def test_a_heading_in_two_sizes_stays_a_heading(
        self,
        tmp_path: Path,
        pieces: list[tuple],
        heading: str,
    ) -> None:
        body = [[("The motion to dismiss the petition is denied for the reasons stated.", "tiro", 11)]] * 3
        _write_runs(tmp_path / "heading.pdf", [pieces, *body])

        result = PyMuPDF4LLMParser().parse(
            Document(source_path=str(tmp_path / "heading.pdf"), format=DocumentFormat.PDF),
        )

        headings = [element.content for element in result.elements if element.element_type == ElementType.TITLE]
        assert headings == [heading], result.raw_content

    def test_a_damaged_page_does_not_stop_the_file_being_read(self, tmp_path: Path) -> None:
        pdf = fitz.open()
        for line in ("Amount payable 48,250.00", "Signed by the filer"):
            page = pdf.new_page(width=612, height=792)
            page.set_cropbox(fitz.Rect(1, 1, 611, 791))
            page.set_rotation(90)
            page.insert_text(fitz.Point(72, 100) * page.derotation_matrix, line, fontsize=11, rotate=90)
        pdf.save(tmp_path / "two.pdf", garbage=0, deflate=False)
        pdf.close()
        data = (tmp_path / "two.pdf").read_bytes()
        assert data.count(b"/Rotate 90") == 2
        cut = data.rindex(b"/Rotate 90") + len(b"/Rotate")  # one byte of the second page's dictionary
        (tmp_path / "damaged.pdf").write_bytes(data[:cut] + b"'" + data[cut + 1 :])

        assert "48,250.00" in _parsed_text(tmp_path / "damaged.pdf")
