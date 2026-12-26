"""PDF parser implementations."""

import logging
import os
import re
import time
import unicodedata
from collections import Counter
from contextlib import closing
from functools import lru_cache
from itertools import chain, groupby
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

import fitz  # PyMuPDF  # type: ignore[import-untyped]

from data_ingestor.core.base import BaseParser
from data_ingestor.core.exceptions import ConversionError, ParserError
from data_ingestor.core.models import (
    Document,
    DocumentElement,
    DocumentFormat,
    ElementMetadata,
    ElementType,
    ParserResult,
)
from data_ingestor.parsers import pymupdf4llm_fixes
from data_ingestor.utils.llm_endpoint import (
    is_loopback_host,
    is_loopback_url,
    proxy_applies,
    require_local_llm_endpoint,
)
from data_ingestor.utils.pdf_forms import read_form_values

# #CRITICAL: Privacy: ONNX Runtime, which Marker loads, reports usage to Microsoft as soon as it is
# imported. This has to be set before that import; a value the operator chose is kept.
# #VERIFY: tests/unit/test_marker_llm_guard.py::test_onnx_runtime_telemetry_is_off
os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")

logger = logging.getLogger(__name__)

# Marker's paginate_output writes "{N}" and a row of dashes before each page, N counting from 0
_PAGE_MARKER = re.compile(r"^\{(\d+)\}-{10,}$")
_RULE = re.compile(r"^-{10,}$")
_HEADING = re.compile(r"^(#{1,6})\s+(\S.*)$")
_TABLE_SEPARATOR = re.compile(r"^\|?(\s*:?-+:?\s*\|)+(\s*:?-+:?\s*)?$")
# A picture with no description: a link to an image file, with no words in it
_IMAGES_ONLY = re.compile(r"^(!\[\]\([^)]*\)\s*)+$")
# Markdown markup with letters of its own that are not text of the page: cell line breaks and link targets
_MARKDOWN_ONLY = re.compile(r"<br>|\]\([A-Za-z][A-Za-z0-9+.-]*:(?:[^()\n]|\([^()\n]*\))*\)")


# MuPDF messages that mean part of a page was not read: it goes on without raising or counting a repair
_UNREADABLE = ("zlib error", "read error", "syntax error", "premature end of data", "invalid character in hex")


# C0, DEL and C1 control characters, which a crafted PDF can put in its document information
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_MAX_INFORMATION_CHARS = 4096


def _information_value(value: object) -> str:
    """Make one document information value safe to carry into the output."""
    return _CONTROL_CHARACTERS.sub(" ", str(value or "")).strip()[:_MAX_INFORMATION_CHARS]


def _open_pdf(path: str) -> fitz.Document:
    """Open a PDF with MuPDF's message buffer emptied, so that _report_gaps reads only this file's."""
    fitz.TOOLS.reset_mupdf_warnings()
    return fitz.open(path)


def _is_table_row(line: str) -> bool:
    return len(line) > 1 and line.startswith("|") and line.endswith("|")


def _report_gaps(
    pdf_doc: fitz.Document,
    elements: list[DocumentElement],
    metadata: dict[str, Any],
    warnings: list[str],
) -> None:
    """Record what a parse of this open PDF may have lost, for the router to flag for review.

    # #CRITICAL: Data Integrity: MuPDF repairs a truncated file and skips unreadable content without
    # raising, and a page that gives nothing leaves no trace in the elements
    # #VERIFY: tests/test_router.py::TestIncompleteParseNeedsReview

    Args:
        pdf_doc: The PDF that was parsed, still open, as _open_pdf gave it
        elements: Elements the parser extracted, with page numbers
        metadata: Result metadata; gets page_count, pages_without_text, pdf_repaired and pdf_read_errors
        warnings: Result warnings; gets a line for each problem
    """
    # The larger count wins: the parser's own figure can stop at its last page with text, and
    # Marker reads the file with another library, which may find more pages in a damaged one
    page_count = max(len(pdf_doc), metadata.get("page_count") or 0)
    metadata["page_count"] = page_count
    found = {element.page_number for element in elements}
    empty = [number for number in range(1, page_count + 1) if number not in found]
    if empty:
        metadata["pages_without_text"] = empty
        pages = ", ".join(map(str, empty))
        warnings.append(f"No text was extracted from page(s) {pages}: they may be blank or need OCR")
    if pdf_doc.is_repaired:
        metadata["pdf_repaired"] = True
        warnings.append("The PDF is damaged and was repaired to open it: text or whole pages may be missing")
    messages = fitz.TOOLS.mupdf_warnings()
    if any(sign in messages for sign in _UNREADABLE):
        metadata["pdf_read_errors"] = True
        warnings.append("MuPDF could not read part of the PDF: text may be missing")


def _letters(text: str) -> str:
    """The letters and digits of a text, which markdown markup, spacing and ligatures do not change."""
    plain = unicodedata.normalize("NFKC", _MARKDOWN_ONLY.sub(" ", text)).casefold()
    return "".join(filter(str.isalnum, plain))


def _table_letters(markdown: str) -> str:
    """The letters of a table, read cell by cell, so that no link target is read across two of them."""
    return "".join(map(_letters, markdown.split("|")))


def _text_layer_lines(page: fitz.Page) -> list[list[str]]:
    """The lines with letters or digits of each text block of a page.

    A line drawn again on top of itself (a fake bold or a shadow) is counted once.
    """
    blocks: list[list[str]] = []
    drawn: set[tuple[str, int, int]] = set()
    near = range(-3, 4)  # points: less than any line is high, more than a bold or shadow is shifted
    # Ligatures are spelled out, so that "office" can be found by searching for it
    for block in page.get_text("dict", flags=fitz.TEXTFLAGS_TEXT & ~fitz.TEXT_PRESERVE_LIGATURES)["blocks"]:
        lines: list[str] = []
        for line in block["lines"]:
            text = "".join(span["text"] for span in line["spans"]).strip()
            x, y = round(line["bbox"][0]), round(line["bbox"][1])
            if _letters(text) and not any((text, x + dx, y + dy) in drawn for dx in near for dy in near):
                lines.append(text)
                drawn.add((text, x, y))
        blocks.append(lines)
    return blocks


def _unmatched_lines(blocks: list[list[str]], kept: str) -> list[list[str]]:
    """The lines of each block that the kept letters do not hold, using each part of them only once.

    A short line also occurs inside longer ones, so the longest are matched first and what they
    matched cannot be matched again.
    """
    lines = [(b, n, _letters(line)) for b, block in enumerate(blocks) for n, line in enumerate(block)]
    matched: set[tuple[int, int]] = set()
    for b, n, letters in sorted(lines, key=lambda entry: len(entry[2]), reverse=True):
        at = kept.find(letters)
        if at >= 0:
            matched.add((b, n))
            kept = f"{kept[:at]} {kept[at + len(letters) :]}"  # no letters hold a space: parts cannot join
    return [[line for n, line in enumerate(block) if (b, n) not in matched] for b, block in enumerate(blocks)]


def _without_copies(page: fitz.Page, found: list[DocumentElement], printed: str) -> str:
    """The printed letters of a page, without what its tables print that is not on the page.

    pymupdf4llm prints a page's tables with PyMuPDF, which fills a cell covered by a merged one with
    the text left of it or above it, and names a column without a heading "Col" and its number. These
    copies are not on the page, so they must not stand in for a line that the markdown lacks. Each
    printed table is exchanged, as a whole, for the same table printed without them: a single cell
    cannot be told apart, as its text may hold a bar and may be read differently as a heading.
    """
    tables = [element.content for element in found if element.element_type == ElementType.TABLE]
    cells = Counter(_letters(cell) for table in tables for cell in table.split("|"))
    # A copy is a second cell with the same text, so the tables are searched only if there is one. The
    # copy of a heading that runs over two lines can have the text in another order
    if not (
        any(letters and (count > 1 or letters.startswith("col")) for letters, count in cells.items())
        or any("<br>" in table.split("\n", 1)[0] for table in tables)
    ):
        return printed
    # The tables pymupdf4llm prints: found the same way, and none with a single row or column
    swaps: list[tuple[str, str]] = []  # what each table printed, and what it should have
    for table in page.find_tables(strategy="lines_strict").tables:
        if table.row_count < 2 or table.col_count < 2:
            continue
        filled = on_page = _table_letters(table.to_markdown())
        names = table.header.names
        if not all(names) or any(cell is None for row in table.rows for cell in row.cells):
            headings = _table_letters("|".join(name or f"Col{i + 1}" for i, name in enumerate(names)))
            unfilled = _table_letters(table.to_markdown(fill_empty=False))[len(headings) :]
            on_page = _table_letters("|".join(name or "" for name in names)) + unfilled
        swaps.append((filled, on_page))
    # A short table can read like a part of a longer one. The longest are placed first, and each keeps
    # its place as a character that no letters match until all are placed
    swaps.sort(key=lambda swap: len(swap[0]), reverse=True)
    for place, (filled, _) in enumerate(swaps):
        printed = printed.replace(filled, chr(0xE000 + place), 1)
    for place, (_, on_page) in enumerate(swaps):
        printed = printed.replace(chr(0xE000 + place), on_page)
    return printed


def _left_out_elements(page: fitz.Page, page_number: int, found: list[DocumentElement]) -> list[DocumentElement]:
    """Paragraphs for the text of a page that its markdown left out, one for each text block.

    # #CRITICAL: Data Integrity: pymupdf4llm drops text lying over a picture or shading, sideways text
    # and hidden text, sometimes a few lines of a page and sometimes all of it
    # #VERIFY: tests/test_pdf_parsers.py::TestPyMuPDF4LLMKeepsTextLayer

    Args:
        page: The page, from the open PDF
        page_number: Its number, from 1
        found: The elements made from the page's markdown

    Returns:
        Elements to add to the page; empty if the markdown holds the letters and words of the text layer
    """
    blocks = _text_layer_lines(page)
    layer = Counter(_letters("".join(chain.from_iterable(blocks))))
    printed = "".join(
        (_table_letters if element.element_type == ElementType.TABLE else _letters)(element.content)
        for element in found
    )
    kept = _without_copies(page, found, printed)
    missing = _unmatched_lines(blocks, kept)
    # A line that only moved, as between table cells, is neither short of letters nor has an unknown word.
    # A copy may be the only place that has a word of a heading in the page's order
    unknown = any(_letters(word) not in printed for line in chain.from_iterable(missing) for word in line.split())
    if not (unknown or layer - Counter(kept)):
        return []
    return [
        DocumentElement(
            element_type=ElementType.PARAGRAPH,
            content="\n".join(lines),
            metadata=ElementMetadata(page_number=page_number, extra={"from_text_layer": True}),
        )
        for lines in missing
        if lines
    ]


def markdown_to_elements(
    markdown: str,
    page_number: int | None = None,
    *,
    page_markers: bool = False,
) -> list[DocumentElement]:
    """Convert the markdown of PyMuPDF4LLM or Marker to document elements.

    # #ASSUME: Markdown Format: headings, tables, lists and formulas start on their own lines
    # #VERIFY: tests/test_pdf_parsers.py::TestMarkdownToElements

    Args:
        markdown: Markdown text
        page_number: Page the text starts on
        page_markers: Whether the text holds Marker's page separators, which move to another page

    Returns:
        List of document elements
    """
    elements: list[DocumentElement] = []
    lines = [line.strip() for line in markdown.split("\n")]
    index = 0

    def add(element_type: ElementType, content: str, depth: int | None = None) -> None:
        metadata = ElementMetadata(page_number=page_number, category_depth=depth)
        elements.append(DocumentElement(element_type=element_type, content=content, metadata=metadata))

    while index < len(lines):
        line = lines[index]
        index += 1

        if page_markers and (marker := _PAGE_MARKER.match(line)):
            page_number = int(marker.group(1)) + 1
            continue
        if not line or _RULE.match(line) or _IMAGES_ONLY.match(line):
            continue

        # A table stays one element, so that no row is ever parted from its column names
        outer_pipes = _is_table_row(line)
        if outer_pipes or ("|" in line and index < len(lines) and _TABLE_SEPARATOR.match(lines[index])):
            rows = [line]
            while index < len(lines) and (_is_table_row(lines[index]) if outer_pipes else "|" in lines[index]):
                rows.append(lines[index])
                index += 1
            add(ElementType.TABLE, "\n".join(rows))
        elif line.startswith("$$") and line.endswith("$$"):
            # Marker writes "$$$$" for an empty formula block
            if formula := line[2:-2].strip():
                add(ElementType.FORMULA, formula)
        elif heading := _HEADING.match(line):
            level = len(heading.group(1))
            add(ElementType.TITLE if level == 1 else ElementType.HEADING, heading.group(2).strip(), level)
        elif line.startswith(("- ", "* ")):
            add(ElementType.LIST, line)
        else:
            add(ElementType.PARAGRAPH, line)

    return elements


@lru_cache(maxsize=1)
def _language_detector() -> Any:
    """Build the shared Lingua language detector once.

    #CRITICAL: Library Dependency: lingua-language-detector may not be installed
    #ASSUME: Low accuracy mode is enough for the ~1000 character samples used here.
    It needs about 66 MB and 0.3 s to start, against about 910 MB and 5 s for the
    default mode (measured with lingua-language-detector 2.1.1, all languages).

    Returns:
        A Lingua LanguageDetector.

    Raises:
        ImportError: If lingua-language-detector is not installed.
    """
    from lingua import LanguageDetectorBuilder

    return LanguageDetectorBuilder.from_all_languages().with_low_accuracy_mode().build()


class PyMuPDFParser(BaseParser):
    """PDF parser using PyMuPDF library."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        """Initialize PyMuPDF parser.

        Args:
            config: Optional configuration dictionary
        """
        super().__init__(config)
        self.name = "PyMuPDFParser"

    def supports_format(self, document_format: DocumentFormat) -> bool:
        """Check if this parser supports PDF format.

        Args:
            document_format: Format to check

        Returns:
            True if PDF, False otherwise
        """
        return document_format == DocumentFormat.PDF

    def parse(self, document: Document) -> ParserResult:
        """Parse PDF document and extract text and structure.

        # #CRITICAL: Memory Management: Large PDFs can exhaust memory
        # #VERIFY: Process page-by-page to limit memory usage

        Args:
            document: Document to parse

        Returns:
            ParserResult with extracted elements

        Raises:
            ParserError: If parsing fails
        """
        if not document.source_path:
            raise ParserError(
                message="Source path required for PDF parsing",
                parser_name=self.name,
            )

        start_time = time.time()
        elements: list[DocumentElement] = []
        warnings: list[str] = []

        try:
            # Open PDF document
            # #CRITICAL: External Resources: File may be corrupted or password-protected
            # #VERIFY: Handle encryption and corruption gracefully
            with closing(_open_pdf(document.source_path)) as pdf_doc:
                # MuPDF also opens images, SVG and e-books, whatever the file is called
                if not pdf_doc.is_pdf:
                    msg = "the file is not a PDF"
                    raise ValueError(msg)

                # Extract metadata
                metadata = self._extract_metadata(pdf_doc)

                # Process each page
                for page_num in range(len(pdf_doc)):
                    page = pdf_doc[page_num]

                    # Extract text blocks with position information
                    blocks = page.get_text("dict")["blocks"]

                    for block in blocks:
                        if block["type"] == 0:  # Text block
                            for line in block.get("lines", []):
                                text_content = ""
                                before: tuple[float, float] | None = None  # size and right edge of the text before
                                for span in line.get("spans", []):
                                    text = span.get("text", "")
                                    if not text.strip():
                                        text_content += text
                                        continue
                                    left, _, right, _ = span.get("bbox", (0.0, 0.0, 0.0, 0.0))
                                    # a footnote number must not read as part of the amount before it
                                    if before and pymupdf4llm_fixes.is_raised_small(span, left, before):
                                        start = pymupdf4llm_fixes.note_start(text)
                                        word_end, note = text[:start], text[start:]
                                        text_content += f"{word_end}[{note}]" if note.strip() else text
                                        before = (before[0], right)
                                    else:
                                        text_content += text
                                        attached = text == text.rstrip()  # a mark touches its word
                                        before = (span.get("size", 0.0), right) if attached else None

                                if text_content.strip():
                                    # Determine element type based on font size
                                    # #ASSUME: Format Detection: Font size heuristic may misclassify headers
                                    # #VERIFY: Should use more sophisticated layout analysis
                                    font_size = span.get("size", 12) if line.get("spans") else 12
                                    element_type = self._classify_text_block(text_content, font_size)

                                    element = DocumentElement(
                                        element_type=element_type,
                                        content=text_content.strip(),
                                        page_number=page_num + 1,
                                        bbox=(
                                            block["bbox"][0],
                                            block["bbox"][1],
                                            block["bbox"][2],
                                            block["bbox"][3],
                                        ),
                                        metadata=ElementMetadata(extra={"font_size": font_size}),
                                    )
                                    elements.append(element)

                    # Extract images. They are only counted, so failing to list them must not lose the text:
                    # PyMuPDF raises TypeError or RecursionError on some damaged image entries
                    try:
                        image_list = page.get_images()
                    except Exception:
                        warnings.append(f"Page {page_num + 1}: its images could not be listed")
                    else:
                        if image_list:
                            warnings.append(f"Page {page_num + 1} contains {len(image_list)} images (not extracted)")

                _report_gaps(pdf_doc, elements, metadata, warnings)
            _add_form_values(Path(document.source_path), elements, metadata, warnings)

            processing_time = time.time() - start_time

            return ParserResult(
                success=True,
                elements=elements,
                metadata=metadata,
                parser_name=self.name,
                processing_time=processing_time,
                warnings=warnings,
            )

        except Exception as e:
            processing_time = time.time() - start_time
            error_msg = f"Failed to parse PDF: {e!s}"
            logger.error(error_msg)

            return ParserResult(
                success=False,
                parser_name=self.name,
                processing_time=processing_time,
                error_message=error_msg,
            )

    def _extract_metadata(self, pdf_doc: fitz.Document) -> dict[str, Any]:
        """Extract metadata from PDF document.

        Args:
            pdf_doc: PyMuPDF document object

        Returns:
            Dictionary with metadata
        """
        metadata = pdf_doc.metadata or {}

        keys = {
            "title": "title",
            "author": "author",
            "subject": "subject",
            "keywords": "keywords",
            "creator": "creator",
            "producer": "producer",
            "creation_date": "creationDate",
            "modification_date": "modDate",
        }
        information: dict[str, Any] = {name: _information_value(metadata.get(key)) for name, key in keys.items()}
        information["page_count"] = len(pdf_doc)
        return information

    def _classify_text_block(self, text: str, font_size: float) -> ElementType:
        """Classify text block based on content and formatting.

        # #ASSUME: Format Detection: Simple heuristics may misclassify elements
        # #VERIFY: Use more sophisticated NLP-based classification

        Args:
            text: Text content
            font_size: Font size in points

        Returns:
            Classified element type
        """
        # Large font = likely heading or title
        if font_size > 16:
            return ElementType.TITLE
        if font_size > 14:
            return ElementType.HEADING

        # All caps and short = likely heading
        if text.isupper() and len(text) < 100:
            return ElementType.HEADING

        # Default to paragraph
        return ElementType.PARAGRAPH

    def health_check(self) -> bool:
        """Check if PyMuPDF is working correctly.

        Returns:
            True if operational
        """
        try:
            # Try to access PyMuPDF version
            _ = fitz.version
            return True
        except Exception as e:
            logger.error(f"PyMuPDF health check failed: {e}")
            return False


class PyMuPDF4LLMParser(BaseParser):
    """PDF parser using PyMuPDF4LLM for LLM-optimized extraction."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        """Initialize PyMuPDF4LLM parser.

        Args:
            config: Optional configuration dictionary
        """
        super().__init__(config)
        self.name = "PyMuPDF4LLMParser"

    def supports_format(self, document_format: DocumentFormat) -> bool:
        """Check if this parser supports PDF format.

        Args:
            document_format: Format to check

        Returns:
            True if PDF, False otherwise
        """
        return document_format == DocumentFormat.PDF

    def parse(self, document: Document) -> ParserResult:
        """Parse PDF using PyMuPDF4LLM for better structure preservation.

        # #CRITICAL: Library Dependency: pymupdf4llm may not be installed
        # #VERIFY: Gracefully degrade if library unavailable

        Args:
            document: Document to parse

        Returns:
            ParserResult with extracted elements

        Raises:
            ParserError: If parsing fails
        """
        if not document.source_path:
            raise ParserError(
                message="Source path required for PDF parsing",
                parser_name=self.name,
            )

        start_time = time.time()

        try:
            import pymupdf4llm  # type: ignore[import-untyped]

            pymupdf4llm_fixes.apply()

            # Extract markdown from PDF, one chunk per page so that every element can be cited
            # #ASSUME: Library Contract: each chunk has its 1-based page in metadata["page"]
            # #VERIFY: tests/test_pdf_parsers.py::TestPyMuPDF4LLMPagesAndTables
            metadata: dict[str, Any] = {}
            warnings: list[str] = []
            # pymupdf4llm turns a MuPDF correction off when imported, which scrambles the commas and
            # points of amounts in a table's first row
            fitz.TOOLS.unset_quad_corrections(False)
            with closing(_open_pdf(document.source_path)) as pdf_doc:
                pymupdf4llm_fixes.upright_cropped_pages(pdf_doc)
                pages = pymupdf4llm.to_markdown(pdf_doc, page_chunks=True)
                elements: list[DocumentElement] = []
                page_texts: list[str] = []
                text_layer_pages: list[int] = []

                # Convert markdown to elements
                # #ASSUME: Format Conversion: Markdown parsing accurately preserves structure
                # #VERIFY: Validate structure preservation with test documents
                for page in pages:
                    number, text = page["metadata"]["page"], page["text"].replace(pymupdf4llm_fixes.HYPHEN_MARK, "")
                    found = self._markdown_to_elements(text, number)
                    if left_out := _left_out_elements(pdf_doc[number - 1], number, found):
                        found.extend(left_out)
                        text += "".join(f"{element.content}\n\n" for element in left_out)
                        text_layer_pages.append(number)
                    elements.extend(found)
                    page_texts.append(text)
                md_text = "".join(page_texts)

                _report_gaps(pdf_doc, elements, metadata, warnings)
                if text_layer_pages:
                    metadata["pages_from_text_layer"] = text_layer_pages
                    listed = ", ".join(map(str, text_layer_pages))
                    warnings.append(
                        f"Markdown extraction left out text of page(s) {listed}: "
                        "it was added from the text layer at the end of the page, outside its section "
                        "and without headings or tables",
                    )
            _add_form_values(Path(document.source_path), elements, metadata, warnings)

            processing_time = time.time() - start_time

            return ParserResult(
                success=True,
                elements=elements,
                raw_content=md_text,
                metadata=metadata,
                parser_name=self.name,
                processing_time=processing_time,
                warnings=warnings,
            )

        except ImportError:
            # Library not available
            error_msg = "pymupdf4llm not installed"
            logger.warning(error_msg)
            return ParserResult(
                success=False,
                parser_name=self.name,
                processing_time=time.time() - start_time,
                error_message=error_msg,
            )

        except Exception as e:
            processing_time = time.time() - start_time
            error_msg = f"Failed to parse PDF with PyMuPDF4LLM: {e!s}"
            logger.error(error_msg)

            return ParserResult(
                success=False,
                parser_name=self.name,
                processing_time=processing_time,
                error_message=error_msg,
            )

    def _markdown_to_elements(self, markdown: str, page_number: int | None = None) -> list[DocumentElement]:
        """Convert one page of markdown to document elements.

        Args:
            markdown: Markdown text
            page_number: Page the text is on

        Returns:
            List of document elements
        """
        return markdown_to_elements(markdown, page_number)

    def health_check(self) -> bool:
        """Check if PyMuPDF4LLM is available.

        Returns:
            True if operational
        """
        # The import turns a MuPDF correction off for the whole process (see parse), so a check must
        # not leave it off for the parser that runs next
        skipped = fitz.TOOLS.unset_quad_corrections()
        try:
            import pymupdf4llm

            _ = pymupdf4llm.__version__
            return True
        except ImportError:
            logger.warning("pymupdf4llm not available")
            return False
        except Exception as e:
            logger.error(f"PyMuPDF4LLM health check failed: {e}")
            return False
        finally:
            fitz.TOOLS.unset_quad_corrections(skipped)


def _ocr_server_exposure() -> str | None:
    """Why page images sent to Marker's OCR server (Surya) could leave this machine, or None.

    Marker's "balanced" mode, its default with a CUDA GPU, posts page images to that server. Surya builds
    its own HTTP clients, which read the proxy settings, and takes the address from its own settings
    (the environment or a local.env file).
    """
    from surya.settings import settings  # type: ignore[import-not-found,unused-ignore]

    url, host = settings.SURYA_INFERENCE_URL, settings.SURYA_INFERENCE_HOST
    if not (is_loopback_url(url) if url else is_loopback_host(host)):
        return "SURYA_INFERENCE_URL or SURYA_INFERENCE_HOST names another machine"
    # Without a URL, Surya starts its own server on that host and speaks plain HTTP to it
    scheme = "http"
    if url:
        parts = urlparse(url)
        scheme, host = parts.scheme, str(parts.hostname)
    if proxy_applies(scheme, host):
        return "a proxy setting applies to it (add 127.0.0.1 and localhost to NO_PROXY)"
    return None


def _form_value_elements(path: Path) -> list[DocumentElement]:
    """Elements listing a PDF's filled form values, under a heading for each page.

    Raises:
        ConversionError: If a field that holds a value cannot be read
    """
    elements: list[DocumentElement] = []
    for page_number, on_page in groupby(read_form_values(path), key=lambda value: value.page):
        heading = ElementMetadata(page_number=page_number, category_depth=1, extra={"from_form_fields": True})
        elements.append(
            DocumentElement(
                element_type=ElementType.HEADING,
                content=f"Form field values (page {page_number})",
                metadata=heading,
            ),
        )
        elements += [
            DocumentElement(
                element_type=ElementType.PARAGRAPH,
                content=f"{field.label}: {field.value}",
                metadata=ElementMetadata(page_number=page_number, extra={"from_form_fields": True}),
            )
            for field in on_page
        ]
    return elements


def _add_form_values(
    path: Path,
    elements: list[DocumentElement],
    metadata: dict[str, Any],
    warnings: list[str],
) -> None:
    """Add a PDF's filled form values to what a parser read from its pages.

    Call it after the gap report, which has to describe what the parser itself read.

    # #CRITICAL: Data Integrity: Marker reads no field drawings, and MuPDF only what a field draws, which may
    # be nothing or an earlier value. Nothing is added to an empty result: that makes the router try a parser
    # that may read the pages
    # #VERIFY: tests/unit/test_pdf_forms.py::test_every_pdf_parser_adds_the_form_values

    Args:
        path: The PDF that was parsed
        elements: Elements the parser read; the form values are added to them
        metadata: Result metadata; gets form_values_unread if a field with a value cannot be read
        warnings: Result warnings; gets a line in that case
    """
    if not elements:
        return
    try:
        elements += _form_value_elements(path)
    except ConversionError:
        metadata["form_values_unread"] = True
        warnings.append("A filled form field could not be read: typed values may be missing")


class _UnavailableOcrModel:
    """Stands in for Marker's OCR model, which sends page images to a server.

    Every call raises Surya's SpawnError. Marker takes that to mean its server could not start, and reads
    with its in-process OCR instead, so nothing is sent.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        self.disable_tqdm = False  # Marker sets this before each call

    def __call__(self, *_args: Any, **_kwargs: Any) -> Any:
        from surya.inference.backends.spawn import SpawnError  # type: ignore[import-not-found,unused-ignore]

        raise SpawnError(self.reason)


class MarkerParser(BaseParser):
    """PDF parser using Marker for advanced extraction with tables and formulas.

    Marker provides high-quality PDF-to-Markdown conversion with:
    - Accurate table structure preservation
    - Formula extraction (LaTeX format)
    - Multi-column layout handling
    - Image extraction and positioning
    - Better handling of complex PDFs
    """

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        """Initialize Marker parser.

        # #CRITICAL: GPU Availability: Marker performs best with GPU
        # #VERIFY: Must detect GPU and configure appropriately

        Args:
            config: Optional configuration dictionary
        """
        super().__init__(config)
        self.name = "MarkerParser"
        self._marker_available = False
        self._gpu_available = False

        # LLM configuration with fallback support
        # #CRITICAL: Model Fallback: Primary (free) model may have rate limits or availability issues
        # #VERIFY: Fallback to paid model ensures reliability
        self.use_llm = os.getenv("MARKER_USE_LLM", "false").lower() == "true"
        self.openrouter_api_key = os.getenv("OPENROUTER_API_KEY")

        # #CRITICAL: Privacy: LLM calls carry document text, so the endpoint must be local
        # #VERIFY: Refuse to start rather than fall back to a remote endpoint
        self.llm_base_url = os.getenv("MARKER_LLM_BASE_URL")
        if self.use_llm:
            require_local_llm_endpoint(self.llm_base_url)

        # Primary model (free tier - Llama 4 Maverick)
        self.llm_model_primary = os.getenv("MARKER_LLM_MODEL", "meta-llama/llama-4-maverick:free")

        # Fallback model (paid tier - Gemini 2.5 Flash Lite)
        self.llm_model_fallback = os.getenv("MARKER_LLM_FALLBACK_MODEL", "google/gemini-2.5-flash-lite")

        # Enable/disable fallback
        self.enable_fallback = os.getenv("MARKER_ENABLE_FALLBACK", "true").lower() == "true"

        # Rate limiting configuration
        # #CRITICAL: Rate Limit Compliance: OpenRouter enforces 20 RPM for :free models
        # #VERIFY: Must rate limit to avoid 429 errors and API blocks
        from data_ingestor.core.config import Settings
        from data_ingestor.utils.rate_limiter import OpenRouterRateLimiter

        settings = Settings()
        self.enable_rate_limiting = settings.openrouter_enable_rate_limiting
        self.rate_limit_timeout = settings.openrouter_rate_limit_timeout
        self.openrouter_tier = settings.openrouter_tier

        # Initialize rate limiter if enabled
        self.rate_limiter: OpenRouterRateLimiter | None = None
        if self.enable_rate_limiting and self.use_llm:
            self.rate_limiter = OpenRouterRateLimiter(tier=self.openrouter_tier)  # type: ignore[arg-type]
            logger.info(f"OpenRouter rate limiting enabled ({self.openrouter_tier} tier)")

        if self.use_llm:
            if not self.openrouter_api_key:
                logger.warning("MARKER_USE_LLM enabled but OPENROUTER_API_KEY not found. Disabling LLM.")
                self.use_llm = False
            else:
                logger.info(f"Marker LLM enabled with primary model: {self.llm_model_primary}")
                if self.enable_fallback:
                    logger.info(f"Fallback model configured: {self.llm_model_fallback}")

        # Check availability
        try:
            import marker

            self._marker_available = True

            # Check GPU availability
            # #CRITICAL: GPU Detection: Must handle various CUDA configurations
            # #VERIFY: Test on CPU-only systems for graceful degradation
            try:
                import torch

                self._gpu_available = torch.cuda.is_available()
                if self._gpu_available:
                    logger.info(f"Marker: GPU available (CUDA {torch.version.cuda})")
                else:
                    logger.info("Marker: Running in CPU mode")
            except ImportError:
                logger.warning("torch not available, Marker will use CPU")

        except ImportError:
            logger.warning("marker-pdf not installed. Install with: uv sync --extra advanced-pdf")

    def supports_format(self, document_format: DocumentFormat) -> bool:
        """Check if this parser supports PDF format.

        Args:
            document_format: Format to check

        Returns:
            True if PDF and Marker is available, False otherwise
        """
        return document_format == DocumentFormat.PDF and self._marker_available

    def parse(self, document: Document) -> ParserResult:
        """Parse PDF using Marker for high-quality extraction.

        # #CRITICAL: Memory Management: Marker loads models which consume significant memory
        # #VERIFY: Monitor memory usage and implement resource limits

        # #CRITICAL: Processing Time: Marker is slower than simple parsers
        # #VERIFY: Consider async processing or timeout limits

        Args:
            document: Document to parse

        Returns:
            ParserResult with extracted elements

        Raises:
            ParserError: If parsing fails
        """
        if not document.source_path:
            raise ParserError(
                message="Source path required for PDF parsing",
                parser_name=self.name,
            )

        if not self._marker_available:
            return ParserResult(
                success=False,
                parser_name=self.name,
                processing_time=0.0,
                error_message="marker-pdf not installed",
            )

        start_time = time.time()

        try:
            # Marker 2.x API (the converter interface has been stable since 1.x)
            from marker.config.parser import ConfigParser
            from marker.converters.pdf import PdfConverter
            from marker.models import create_model_dict
            from marker.settings import settings as marker_settings

            # Load Marker models
            # #CRITICAL: Model Loading: First-time model download can take minutes (~2GB)
            # #VERIFY: Implement model caching and pre-loading strategy
            logger.info("Loading Marker models...")

            # Create model dict with GPU if available
            device = "cuda" if self._gpu_available else "cpu"
            dtype_str = "float16" if self._gpu_available else "float32"

            model_dict = create_model_dict(device=device, dtype=dtype_str)

            # #CRITICAL: Privacy: page images must not go to a proxy or another machine. When they could,
            # Marker gets an OCR model that cannot send them, and reads them as it does when its server cannot
            # start. (Its "indra" backend leaves pages with a bad text layer unread, and its "fast" mode
            # crashes on a blank page.)
            # #VERIFY: tests/unit/test_marker_llm_guard.py::test_an_exposed_ocr_server_is_not_used
            server_notice = None
            exposure = _ocr_server_exposure()
            if exposure:
                model_dict["recognition_model"] = _UnavailableOcrModel(exposure)
                # Only "balanced" mode, Marker's default with a CUDA GPU, would have used the server
                if marker_settings.TORCH_DEVICE_MODEL == "cuda":
                    server_notice = f"Marker's OCR server was not used, because {exposure}"
                    logger.warning(server_notice)

            # Create converter with default config
            # #ASSUME: Marker Configuration: Default configuration suitable for most PDFs
            # #VERIFY: May need custom config for specific document types
            logger.info(f"Processing {Path(document.source_path).name} with Marker...")

            config = {}
            if self.config.get("max_pages"):
                config["max_pages"] = self.config.get("max_pages")

            # Quality and accuracy improvements
            # #ASSUME: Quality Settings: These settings improve accuracy without issues
            # #VERIFY: Monitor processing time and quality improvements
            config["paginate_output"] = True  # Add page separators for page tracking
            config["force_ocr"] = False  # Disabled: Too slow for real-world PDFs (was causing 20+ min hangs)
            # #CRITICAL: Confidentiality: Marker's "debug" option is not a log level. It writes every page
            # as an image, plus the extracted text, next to the installed package, so it must stay off.
            # #VERIFY: tests/test_pdf_parsers.py::TestMarkerParser::test_debug_dumps_stay_off

            # Configure LLM enhancement with fallback support
            # #CRITICAL: LLM API Configuration: API key must be valid
            # #VERIFY: Test with actual OpenRouter API key
            output = None
            llm_model_used = None

            if self.use_llm and self.openrouter_api_key:
                # Try primary model first
                try:
                    logger.info(f"Attempting LLM enhancement with primary model: {self.llm_model_primary}")
                    output = self._process_with_llm(
                        document.source_path,
                        model_dict,
                        config.copy(),
                        self.llm_model_primary,
                    )
                    llm_model_used = self.llm_model_primary
                    logger.info(f"✓ Successfully processed with primary model: {self.llm_model_primary}")

                except Exception as e:
                    # Check if it's an API-related error that warrants fallback
                    # #CRITICAL: Error Classification: Distinguish OpenRouter vs downstream provider errors
                    # #VERIFY: Different error codes have different retry/fallback strategies
                    error_str = str(e).lower()

                    # Categorize error types
                    is_rate_limit_error = any(
                        keyword in error_str for keyword in ["rate limit", "429", "too many requests"]
                    )

                    is_auth_error = any(
                        keyword in error_str
                        for keyword in ["auth", "authentication", "401", "403", "unauthorized", "forbidden"]
                    )

                    is_downstream_provider_error = any(
                        keyword in error_str
                        for keyword in ["400", "bad request", "invalid request", "model not found", "model unavailable"]
                    )

                    is_server_error = any(
                        keyword in error_str
                        for keyword in ["500", "502", "503", "504", "internal server error", "gateway"]
                    )

                    is_connection_error = any(
                        keyword in error_str for keyword in ["connection", "timeout", "network", "unreachable"]
                    )

                    # Log detailed error classification
                    if is_rate_limit_error:
                        logger.warning(f"Rate limit error detected (429): {e}")
                    elif is_auth_error:
                        logger.error(f"Authentication error (401/403): Check OPENROUTER_API_KEY. Error: {e}")
                    elif is_downstream_provider_error:
                        logger.warning(
                            f"Downstream provider error (400/model unavailable): "
                            f"Likely from OpenAI/model provider, not OpenRouter. Error: {e}",
                        )
                    elif is_server_error:
                        logger.warning(f"Server error (5xx): Temporary issue. Error: {e}")
                    elif is_connection_error:
                        logger.warning(f"Connection error: Network issue. Error: {e}")

                    # Determine if we should fallback
                    is_api_error = (
                        is_rate_limit_error
                        or is_auth_error
                        or is_downstream_provider_error
                        or is_server_error
                        or is_connection_error
                    )

                    if is_api_error and self.enable_fallback:
                        logger.warning(f"Primary model ({self.llm_model_primary}) failed with API error: {e}")
                        logger.info(f"Attempting fallback to: {self.llm_model_fallback}")

                        try:
                            output = self._process_with_llm(
                                document.source_path,
                                model_dict,
                                config.copy(),
                                self.llm_model_fallback,
                            )
                            llm_model_used = self.llm_model_fallback
                            logger.info(f"✓ Successfully processed with fallback model: {self.llm_model_fallback}")

                        except Exception as fallback_error:
                            logger.error(f"Fallback model also failed: {fallback_error}")
                            logger.info("Processing without LLM enhancement")
                            # Process without LLM as last resort
                            output = self._process_without_llm(document.source_path, model_dict, config.copy())
                    else:
                        # Non-API error or fallback disabled, re-raise
                        logger.error(f"LLM processing failed: {e}")
                        if self.enable_fallback:
                            logger.info("Error not API-related, processing without LLM")
                            output = self._process_without_llm(document.source_path, model_dict, config.copy())
                        else:
                            raise

            if output is None:
                # No LLM configured, process normally
                output = self._process_without_llm(document.source_path, model_dict, config.copy())

            # Extract markdown string and metadata from MarkdownOutput
            full_text = output.markdown
            images = output.images
            metadata = output.metadata

            llm_failure = None
            if failed := metadata.get("llm_failed_requests"):
                answered = metadata.get("llm_answered_requests", 0)
                llm_failure = (
                    f"{failed} of {failed + answered} requests to the local LLM server got no usable answer: "
                    "those corrections are missing from the output (see the log)"
                )
                logger.warning(llm_failure)
                if not answered:
                    llm_model_used = None

            # Convert markdown to elements
            elements = self._markdown_to_elements(full_text)

            # Fix 4: Enhance element metadata (confidence, parent_id, category_depth)
            elements = self._enhance_element_metadata(elements, metadata)

            # Enhance metadata
            # Fix 1: Calculate page_count from elements if Marker doesn't provide it
            page_count = metadata.get("pages", 0)
            if page_count == 0 and elements:
                # Calculate from max page number in elements
                page_numbers = [el.metadata.page_number for el in elements if el.metadata.page_number is not None]
                page_count = max(page_numbers) if page_numbers else 0

            # Fix 2: Extract TOC from headings if Marker doesn't provide it
            toc = metadata.get("toc", [])
            if not toc:
                toc = self._extract_toc_from_elements(elements)

            # Fix 3: Detect languages if Marker doesn't provide them
            languages = metadata.get("languages", [])
            if not languages and elements:
                languages = self._detect_languages(elements)

            enhanced_metadata = {
                "page_count": page_count,
                "toc": toc,
                "languages": languages,
                "images_extracted": len(images),
                "marker_version": metadata.get("version", "unknown"),
                "gpu_used": self._gpu_available,
                "llm_enhanced": self.use_llm and llm_model_used is not None,
                "llm_model": llm_model_used,
                "llm_fallback_used": llm_model_used == self.llm_model_fallback if llm_model_used else False,
            }
            warnings: list[str] = []
            if server_notice:
                warnings.append(server_notice)
            if llm_failure:
                warnings.append(llm_failure)
            with closing(_open_pdf(document.source_path)) as pdf_doc:
                _report_gaps(pdf_doc, elements, enhanced_metadata, warnings)
            _add_form_values(Path(document.source_path), elements, enhanced_metadata, warnings)

            processing_time = time.time() - start_time
            logger.info(f"Marker processing completed in {processing_time:.2f}s")

            return ParserResult(
                success=True,
                elements=elements,
                raw_content=full_text,
                metadata=enhanced_metadata,
                parser_name=self.name,
                processing_time=processing_time,
                warnings=warnings,
            )

        except ImportError as e:
            error_msg = f"Marker dependencies not available: {e}"
            logger.error(error_msg)
            return ParserResult(
                success=False,
                parser_name=self.name,
                processing_time=time.time() - start_time,
                error_message=error_msg,
            )

        except Exception as e:
            processing_time = time.time() - start_time
            error_msg = f"Failed to parse PDF with Marker: {e!s}"
            logger.error(error_msg)

            return ParserResult(
                success=False,
                parser_name=self.name,
                processing_time=processing_time,
                error_message=error_msg,
            )

    def _process_with_llm(self, source_path: str, model_dict: dict, config: dict, llm_model: str) -> Any:
        """Process PDF with LLM enhancement using specified model.

        # #CRITICAL: Rate Limiting: Must acquire rate limit permission before API call
        # #VERIFY: Implement exponential backoff on 429 errors

        Args:
            source_path: Path to PDF file
            model_dict: Marker model dictionary
            config: Configuration dictionary
            llm_model: LLM model to use

        Returns:
            MarkdownOutput object from Marker

        Raises:
            Exception: If processing fails or rate limit exceeded
        """
        # Re-checked here because use_llm can be flipped after construction.
        require_local_llm_endpoint(self.llm_base_url)

        from marker.config.parser import ConfigParser
        from marker.converters.pdf import PdfConverter

        # Acquire rate limit permission if enabled
        if self.rate_limiter is not None:
            logger.info(f"Acquiring rate limit permission for {llm_model}...")
            try:
                acquired = self.rate_limiter.acquire(
                    model=llm_model,
                    timeout=self.rate_limit_timeout,
                )
                if not acquired:
                    raise ValueError(
                        f"Rate limit timeout ({self.rate_limit_timeout}s) exceeded. "
                        "Too many concurrent requests or daily limit reached.",
                    )
                logger.info("✓ Rate limit permission acquired")

                # Log rate limiter stats
                stats = self.rate_limiter.get_stats()
                logger.debug(f"Rate limiter stats: {stats}")

            except ValueError as e:
                # Daily limit exceeded or timeout
                logger.error(f"Rate limit error: {e}")
                raise

        logger.info(f"Configuring LLM enhancement with model: {llm_model}")
        config["use_llm"] = True
        # Marker's own service would send loopback requests to a proxy named in the environment
        config["llm_service"] = "data_ingestor.parsers.local_llm_service.LocalOpenAIService"
        config["openai_api_key"] = self.openrouter_api_key
        config["openai_base_url"] = self.llm_base_url
        config["openai_model"] = llm_model
        config["redo_inline_math"] = True  # Highest quality inline math with LLM
        # #CRITICAL: Concurrency: Marker renders page crops with pdfium from its LLM threads without a
        # lock, which can crash the whole process on a document with two tables. One call at a time.
        # #VERIFY: tests/unit/test_marker_llm_guard.py::test_local_endpoint_is_passed_to_marker_and_no_hosted_url_remains
        config["max_concurrency"] = 1
        requests: Counter[str] = Counter()
        config["request_counts"] = requests  # filled by LocalOpenAIService

        # Create ConfigParser and converter
        config_parser = ConfigParser(config)
        converter = PdfConverter(
            artifact_dict=model_dict,
            config=config_parser.generate_config_dict(),
            llm_service=config_parser.get_llm_service(),
        )

        # Convert PDF (with exponential backoff on rate limit errors)
        max_retries = 3
        base_delay = 1.0

        for attempt in range(max_retries):
            try:
                output = converter(source_path)
                if requests["failed"]:
                    output.metadata["llm_failed_requests"] = requests["failed"]
                    output.metadata["llm_answered_requests"] = requests["answered"]
                return output

            except Exception as e:
                error_str = str(e).lower()

                # Check if it's a rate limit error (429)
                if "429" in error_str or "rate limit" in error_str or "too many requests" in error_str:
                    if attempt < max_retries - 1:
                        # Exponential backoff: 1s, 2s, 4s
                        delay = base_delay * (2**attempt)
                        logger.warning(
                            f"Rate limit error (429) on attempt {attempt + 1}/{max_retries}. "
                            f"Retrying in {delay}s...",
                        )
                        time.sleep(delay)
                        continue
                    logger.error("Rate limit error persists after retries")
                    raise

                # Non-rate-limit error, re-raise immediately
                raise

        # Should not reach here
        raise RuntimeError("Unexpected code path in rate limiting retry logic")

    def _process_without_llm(self, source_path: str, model_dict: dict, config: dict) -> Any:
        """Process PDF without LLM enhancement.

        Args:
            source_path: Path to PDF file
            model_dict: Marker model dictionary
            config: Configuration dictionary

        Returns:
            MarkdownOutput object from Marker

        Raises:
            Exception: If processing fails
        """
        from marker.config.parser import ConfigParser
        from marker.converters.pdf import PdfConverter

        logger.info("Processing without LLM enhancement")
        config["use_llm"] = False

        # Create ConfigParser and converter
        config_parser = ConfigParser(config)
        converter = PdfConverter(
            artifact_dict=model_dict,
            config=config_parser.generate_config_dict(),
            llm_service=None,
        )

        # Convert PDF
        return converter(source_path)

    def _markdown_to_elements(self, markdown: str) -> list[DocumentElement]:
        """Convert Marker's paginated markdown output to document elements.

        Args:
            markdown: Markdown text from Marker

        Returns:
            List of document elements
        """
        return markdown_to_elements(markdown, 1, page_markers=True)

    def health_check(self) -> bool:
        """Check if Marker is available and operational.

        Returns:
            True if operational
        """
        if not self._marker_available:
            return False

        try:
            # The modules parse() uses; importing them does not download models
            from marker.config.parser import ConfigParser
            from marker.converters.pdf import PdfConverter
            from marker.models import create_model_dict

            return True
        except ImportError as e:
            logger.error(f"Marker health check failed: {e}")
            return False
        except Exception as e:
            logger.error(f"Marker health check error: {e}")
            return False

    def _extract_toc_from_elements(self, elements: list[DocumentElement]) -> list[dict[str, Any]]:
        """Extract table of contents from document elements.

        # #ASSUME: Document Structure: Headings represent document hierarchy
        # #VERIFY: May need more sophisticated logic for complex documents

        Args:
            elements: List of document elements

        Returns:
            Table of contents as list of dictionaries with title, level, and page
        """
        toc: list[dict[str, Any]] = []

        for element in elements:
            # Include titles and headings in TOC
            if element.element_type in (ElementType.TITLE, ElementType.HEADING):
                # Determine level: Title = 1, Heading = 2 (can be refined)
                level = 1 if element.element_type == ElementType.TITLE else 2

                # Use category_depth if available for more precise levels
                if element.metadata.category_depth is not None:
                    level = element.metadata.category_depth

                toc_entry = {
                    "title": element.content[:100],  # Limit to 100 chars
                    "level": level,
                    "page": element.metadata.page_number or 0,
                    "element_id": element.metadata.element_id,
                }
                toc.append(toc_entry)

        logger.debug(f"Extracted {len(toc)} TOC entries from elements")
        return toc

    def _detect_languages(self, elements: list[DocumentElement]) -> list[str]:
        """Detect languages present in document elements.

        # #CRITICAL: Library Dependency: lingua-language-detector may not be installed
        # #VERIFY: Gracefully degrade if library unavailable

        Args:
            elements: List of document elements

        Returns:
            List of detected language codes (ISO 639-1)
        """
        try:
            # Sample text from elements (combine up to 1000 chars for better accuracy)
            sample_texts: list[str] = []
            total_chars = 0
            max_chars = 1000

            for element in elements:
                # Only detect from text content (paragraphs, headings)
                if element.element_type in (
                    ElementType.PARAGRAPH,
                    ElementType.NARRATIVE_TEXT,
                    ElementType.HEADING,
                    ElementType.TITLE,
                ):
                    sample_texts.append(element.content)
                    total_chars += len(element.content)
                    if total_chars >= max_chars:
                        break

            if not sample_texts:
                return []

            # Combine samples
            combined_text = " ".join(sample_texts)[:max_chars]

            # Detect language
            # #ASSUME: Language Detection: Single language detection sufficient
            # #VERIFY: May need multi-language detection for multilingual docs
            language = _language_detector().detect_language_of(combined_text)
            if language is None:
                logger.warning("Language detection failed - insufficient or ambiguous text")
                return []
            detected_lang = str(language.iso_code_639_1.name).lower()
            logger.debug(f"Detected language: {detected_lang}")
            return [detected_lang]

        except ImportError:
            logger.debug("lingua-language-detector not installed, skipping language detection")
            return []
        except Exception as e:
            logger.warning(f"Language detection failed: {e}")
            return []

    def _enhance_element_metadata(
        self,
        elements: list[DocumentElement],
        marker_metadata: dict[str, Any],
    ) -> list[DocumentElement]:
        """Enhance element metadata with additional information.

        # Fix 4: Add confidence scores and improve metadata fields

        Args:
            elements: List of document elements
            marker_metadata: Metadata from Marker

        Returns:
            Enhanced list of document elements
        """
        # Build hierarchy for parent_id assignment
        heading_stack: list[tuple[int, DocumentElement]] = []  # (level, element)

        for _i, element in enumerate(elements):
            # Fix: Add confidence score based on element type
            # #ASSUME: Confidence Estimation: Element type indicates extraction confidence
            # #VERIFY: May need actual ML model confidence if available
            confidence = self._estimate_confidence(element)
            element.metadata.detection_class_prob = confidence

            # Fix: Assign category_depth for headings/titles
            if element.element_type in (ElementType.TITLE, ElementType.HEADING):
                # The markdown gives the level; without one a title is 1 and a heading 2
                level = element.metadata.category_depth or (1 if element.element_type == ElementType.TITLE else 2)
                element.metadata.category_depth = level
                # Pop headings of same or deeper level
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                heading_stack.append((level, element))

            # Fix: Assign parent_id based on heading hierarchy
            if element.element_type in (
                ElementType.PARAGRAPH,
                ElementType.NARRATIVE_TEXT,
                ElementType.TABLE,
                ElementType.FORMULA,
                ElementType.LIST,
            ):
                # Assign to most recent heading
                if heading_stack:
                    element.metadata.parent_id = heading_stack[-1][1].metadata.element_id

            # Note: coordinates would require position info from Marker
            # Marker's current API doesn't provide bounding boxes in structured form
            # This would need additional integration with Marker's layout detection

        return elements

    def _estimate_confidence(self, element: DocumentElement) -> float:
        """Estimate confidence score for element extraction.

        # #ASSUME: Confidence Heuristics: Element properties indicate quality
        # #VERIFY: Compare with actual extraction accuracy metrics

        Args:
            element: Document element

        Returns:
            Confidence score between 0.0 and 1.0
        """
        # Base confidence by element type
        type_confidence = {
            ElementType.FORMULA: 0.95,  # LaTeX formulas are high confidence
            ElementType.TABLE: 0.90,  # Marker excels at tables
            ElementType.TITLE: 0.95,  # Clear structure
            ElementType.HEADING: 0.90,
            ElementType.PARAGRAPH: 0.85,
            ElementType.NARRATIVE_TEXT: 0.85,
            ElementType.LIST: 0.85,
        }

        base_confidence = type_confidence.get(element.element_type, 0.80)

        # Adjust based on content length (very short elements may be misclassified)
        content_length = len(element.content.strip())
        if content_length < 5:
            base_confidence *= 0.7  # Reduce confidence for very short content
        elif content_length > 100:
            base_confidence = min(base_confidence + 0.05, 1.0)  # Boost for substantial content

        return round(base_confidence, 2)

    def get_priority(self) -> int:
        """Get parser priority.

        Marker has high priority (10) due to superior quality,
        but falls back to simpler parsers on failure.

        Returns:
            Priority value (10 = high priority)
        """
        return cast(int, self.config.get("priority", 10))
