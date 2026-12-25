#!/usr/bin/env python3
"""Fuzz the token and by-title chunkers with arbitrary elements and settings.

For valid settings neither chunker may raise, exceed the chunk size, or cite pages backwards,
so nothing is caught here: any exception is a finding.
"""

import os
import sys
from pathlib import Path

import atheris

# In the single-file build, tiktoken finds its encoding inside the bundle (see .clusterfuzzlite/build.sh)
if hasattr(sys, "_MEIPASS"):
    os.environ["TIKTOKEN_CACHE_DIR"] = str(Path(sys._MEIPASS) / "tiktoken_cache")

with atheris.instrument_imports():
    from data_ingestor.chunking.by_title_chunker import ByTitleChunker
    from data_ingestor.chunking.token_chunker import TokenChunker
    from data_ingestor.core.models import (
        Document,
        DocumentElement,
        DocumentFormat,
        ElementMetadata,
        ElementType,
    )

ELEMENT_TYPES = tuple(ElementType)
MAX_ELEMENTS = 20
MAX_CONTENT = 400


def _build_elements(fdp: "atheris.FuzzedDataProvider") -> list[DocumentElement]:
    elements: list[DocumentElement] = []
    page = 1
    for _ in range(fdp.ConsumeIntInRange(1, MAX_ELEMENTS)):
        element_type = ELEMENT_TYPES[fdp.ConsumeIntInRange(0, len(ELEMENT_TYPES) - 1)]
        page += fdp.ConsumeIntInRange(0, 1)  # pages never go backwards in a real document
        has_page = fdp.ConsumeBool()
        content = fdp.ConsumeUnicodeNoSurrogates(fdp.ConsumeIntInRange(1, MAX_CONTENT))
        if not content.strip():  # an element cannot be blank
            continue
        metadata = ElementMetadata(page_number=page if has_page else None)
        elements.append(DocumentElement(element_type=element_type, content=content, metadata=metadata))
    return elements


def TestOneInput(data: bytes) -> None:
    """Chunk a generated document with both chunkers and check what must always hold."""
    fdp = atheris.FuzzedDataProvider(data)
    chunk_size = fdp.ConsumeIntInRange(32, 256)
    overlap = fdp.ConsumeIntInRange(0, chunk_size - 1)
    preserve_tables = fdp.ConsumeBool()
    if fdp.ConsumeBool():
        chunker: TokenChunker | ByTitleChunker = TokenChunker(
            chunk_size=chunk_size,
            chunk_overlap=overlap,
            preserve_tables=preserve_tables,
        )
    else:
        chunker = ByTitleChunker(
            chunk_size=chunk_size,
            chunk_overlap=overlap,
            preserve_tables=preserve_tables,
            combine_text_under_n_chars=fdp.ConsumeIntInRange(0, 500) or None,
            respect_page_boundaries=fdp.ConsumeBool(),
        )

    elements = _build_elements(fdp)
    document = Document(document_id="fuzz", format=DocumentFormat.PDF, elements=elements)
    for chunk in chunker.chunk_document(document):
        if chunk.token_count > chunk_size:
            msg = f"chunk of {chunk.token_count} tokens with chunk_size {chunk_size}"
            raise AssertionError(msg)
        if chunk.start_page and chunk.end_page and chunk.start_page > chunk.end_page:
            msg = f"chunk cites pages {chunk.start_page} to {chunk.end_page}"
            raise AssertionError(msg)


def main() -> None:
    """Run the fuzzer."""
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
