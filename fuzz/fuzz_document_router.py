#!/usr/bin/env python3
"""Fuzz the document router: format detection, duplicate check and parser fallback.

Arbitrary bytes, or a damaged copy of a small valid PDF, go in under a chosen extension. A first
parser that cannot read the file may stand before the PDF parser. The router may refuse a file with a DataIngestorError. Anything else is a
finding, also when the router or the parser caught it (see hidden_errors).
"""

import contextlib
import sys
import tempfile
from pathlib import Path

import atheris
import pymupdf

with atheris.instrument_imports():
    from hidden_errors import surfaced_errors

    from data_ingestor.core.base import BaseParser
    from data_ingestor.core.exceptions import DataIngestorError, ParserError
    from data_ingestor.core.models import Document, DocumentFormat, ParserResult
    from data_ingestor.parsers.pdf_parser import PyMuPDFParser
    from data_ingestor.pipeline.router import DocumentRouter

EXTENSIONS = (".pdf", ".docx", ".html", ".txt", ".xml", ".json", ".md", "")
# What a parser tried before PyMuPDFParser does; "" is no such parser
FIRST_CHOICES = ("", "raises", "fails", "finds nothing")


class FirstChoice(BaseParser):
    """A preferred parser that cannot read the file, so that the router has to fall back."""

    def __init__(self, outcome: str) -> None:
        super().__init__({"priority": 1})
        self.outcome = outcome

    def supports_format(self, document_format: DocumentFormat) -> bool:
        return document_format == DocumentFormat.PDF

    def health_check(self) -> bool:
        return True

    def parse(self, document: Document) -> ParserResult:
        if self.outcome == "raises":
            raise ParserError(message="cannot read this file", parser_name=self.name)
        return ParserResult(success=self.outcome == "finds nothing", parser_name=self.name, processing_time=0.0)


def _base_pdf() -> bytes:
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Body text of a made-up document.")
        return pdf.tobytes()


# Arbitrary bytes almost never make a PDF with text, so damaged copies of this one reach the parser
BASE_PDF = _base_pdf()

# Damaged files are the point: printing MuPDF's complaint about each one would bury the log
pymupdf.TOOLS.mupdf_display_errors(False)
pymupdf.TOOLS.mupdf_display_warnings(False)


def TestOneInput(data: bytes) -> None:
    """Route one file of arbitrary content, twice, so the duplicate check runs too."""
    fdp = atheris.FuzzedDataProvider(data)
    extension = EXTENSIONS[fdp.ConsumeIntInRange(0, len(EXTENSIONS) - 1)]
    first_choice = FIRST_CHOICES[fdp.ConsumeIntInRange(0, len(FIRST_CHOICES) - 1)]
    if fdp.ConsumeBool():
        content = bytearray(BASE_PDF)
        for _ in range(fdp.ConsumeIntInRange(0, 16)):
            content[fdp.ConsumeIntInRange(0, len(content) - 1)] = fdp.ConsumeIntInRange(0, 255)
    else:
        content = bytearray(fdp.ConsumeBytes(fdp.remaining_bytes()))

    router = DocumentRouter()
    router.parser_registry.register(PyMuPDFParser(), [DocumentFormat.PDF])
    if first_choice:
        router.parser_registry.register(FirstChoice(first_choice), [DocumentFormat.PDF])
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / f"input{extension}"
        path.write_bytes(bytes(content))
        with surfaced_errors(), contextlib.suppress(DataIngestorError):
            router.process_document(path)
            router.process_document(path)


def check_base_pdf() -> None:
    """Route the undamaged file: if no parse succeeded, every failure would pass for a refused file."""
    router = DocumentRouter()
    router.parser_registry.register(PyMuPDFParser(), [DocumentFormat.PDF])
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "base.pdf"
        path.write_bytes(BASE_PDF)
        document, _ = router.process_document(path)
    if not document.elements:
        msg = "the undamaged PDF was routed to an empty document"
        raise AssertionError(msg)


def main() -> None:
    """Run the fuzzer."""
    check_base_pdf()
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
