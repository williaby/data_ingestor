"""Tests for building one file's chunk set (docling-serve and the tokenizer are faked)."""

from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from data_ingestor.cli.main import cli
from data_ingestor.conversion import ConversionResult
from data_ingestor.core.exceptions import ChunkingError
from tests.docling_fixtures import WordTokenizer, blank_docling, build_sample_docling_json

pytestmark = pytest.mark.unit

DOC_ID = "0b1c2d3e-4f50-4a61-8b72-93a4b5c6d7e8"
ENTITY_ID = "11111111-1111-1111-1111-111111111111"


def _serve(monkeypatch: pytest.MonkeyPatch, docling_json: dict[str, Any]) -> None:
    """Make docling-serve return the given tree and use an offline tokenizer."""

    class FakeClient:
        @classmethod
        def from_settings(cls, _settings: object) -> "FakeClient":
            return cls()

        def __enter__(self) -> "FakeClient":
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def convert(self, path: Path) -> ConversionResult:
            return ConversionResult(docling_json, "success", path.name)

    monkeypatch.setattr("data_ingestor.conversion.DoclingServeClient", FakeClient)
    monkeypatch.setattr(
        "data_ingestor.chunking.hybrid_chunker.load_tokenizer",
        lambda *_args, **_kwargs: WordTokenizer(max_tokens=64),
    )


def _source(tmp_path: Path) -> Path:
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-1.4 synthetic")
    return source


def test_conversion_without_text_never_replaces_a_stored_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A blank result (an OCR outage, say) must not read as "remove what you indexed"."""
    out = tmp_path / "out"
    args = ["chunk", str(_source(tmp_path)), "--document-id", DOC_ID, "--entity-id", ENTITY_ID]
    args += ["--output-dir", str(out)]
    _serve(monkeypatch, build_sample_docling_json())
    assert CliRunner().invoke(cli, args).exit_code == 0
    stored = (out / f"{DOC_ID}.json").read_bytes()

    _serve(monkeypatch, blank_docling(pages=1).export_to_dict())
    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 1
    assert "no indexable text" in " ".join(result.output.split())
    assert (out / f"{DOC_ID}.json").read_bytes() == stored


def _build(tmp_path: Path, **kwargs: Any) -> dict[str, Any]:
    from data_ingestor.core.config import Settings
    from data_ingestor.pipeline.chunk_job import build_document_chunk_set

    fields = {"sha256": "a" * 64, "entity_id": ENTITY_ID, "is_confidential": True, "consent_on_file": False}
    return build_document_chunk_set(Settings(), _source(tmp_path), document_id=DOC_ID, document_fields=fields, **kwargs)


def test_conversion_without_text_is_a_chunking_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, blank_docling(pages=1).export_to_dict())
    with pytest.raises(ChunkingError, match="no indexable text"):
        _build(tmp_path)


def test_a_prebuilt_chunker_is_used_and_no_tokenizer_is_loaded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from data_ingestor.chunking import HybridDocumentChunker

    def no_load(*_args: object, **_kwargs: object) -> None:
        pytest.fail("the tokenizer must not be loaded again")

    _serve(monkeypatch, build_sample_docling_json())
    monkeypatch.setattr("data_ingestor.chunking.hybrid_chunker.load_tokenizer", no_load)

    chunk_set = _build(tmp_path, chunker=HybridDocumentChunker(WordTokenizer(max_tokens=512)))

    assert chunk_set["total_chunks"] == len(chunk_set["chunks"]) == 3
