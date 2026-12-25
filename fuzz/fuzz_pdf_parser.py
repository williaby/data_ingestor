#!/usr/bin/env python3
"""Fuzz the PyMuPDF parser with damaged PDFs.

Half the inputs are a small valid PDF with some bytes overwritten, which gets past the file
header and into text extraction; the rest are the raw fuzz bytes. The parser may refuse a file
with a DataIngestorError or report failure in its result. Anything else is a finding, also
when the parser caught it (see hidden_errors).
"""

import contextlib
import sys
import tempfile
from pathlib import Path

import atheris
import pymupdf

with atheris.instrument_imports():
    from hidden_errors import surfaced_errors

    from data_ingestor.core.exceptions import DataIngestorError
    from data_ingestor.core.models import Document, DocumentFormat
    from data_ingestor.parsers.pdf_parser import PyMuPDFParser


def _base_pdf() -> bytes:
    with pymupdf.open() as pdf:
        for number in (1, 2):
            page = pdf.new_page()
            page.insert_text((72, 72), f"Heading on page {number}", fontsize=18)
            page.insert_text((72, 110), "Body text of a made-up document.", fontsize=11)
        return pdf.tobytes()


BASE_PDF = _base_pdf()

# Damaged files are the point: printing MuPDF's complaint about each one would bury the log
pymupdf.TOOLS.mupdf_display_errors(False)
pymupdf.TOOLS.mupdf_display_warnings(False)


def TestOneInput(data: bytes) -> None:
    """Parse one damaged or arbitrary file."""
    fdp = atheris.FuzzedDataProvider(data)
    if fdp.ConsumeBool():
        payload = bytearray(BASE_PDF)
        for _ in range(fdp.ConsumeIntInRange(0, 16)):
            payload[fdp.ConsumeIntInRange(0, len(payload) - 1)] = fdp.ConsumeIntInRange(0, 255)
    else:
        payload = bytearray(fdp.ConsumeBytes(fdp.remaining_bytes()))

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "input.pdf"
        path.write_bytes(bytes(payload))
        document = Document(format=DocumentFormat.PDF, source_path=str(path))
        with surfaced_errors(), contextlib.suppress(DataIngestorError):
            PyMuPDFParser().parse(document)


def check_base_pdf() -> None:
    """Parse the undamaged file: if no parse succeeded, every failure would pass for a refused file."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "base.pdf"
        path.write_bytes(BASE_PDF)
        result = PyMuPDFParser().parse(Document(format=DocumentFormat.PDF, source_path=str(path)))
    if not (result.success and result.elements):
        msg = f"the undamaged PDF was not parsed: {result.error_message}"
        raise AssertionError(msg)


def main() -> None:
    """Run the fuzzer."""
    check_base_pdf()
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
