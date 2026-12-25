"""Tests for chunk-set building, atomic writing and tax-return consent."""

import hashlib
import json
import logging
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import tiktoken
from click.testing import CliRunner
from pydantic import TypeAdapter, ValidationError

from data_ingestor.chunking import HybridDocumentChunker
from data_ingestor.cli.main import cli
from data_ingestor.conversion import ConversionResult, docling_json_to_document
from data_ingestor.core.exceptions import ChunkingError, ConversionError
from data_ingestor.core.models import Chunk
from data_ingestor.export import (
    ChunkDirectoryBusyError,
    ConsentAction,
    build_chunk_set,
    build_withdrawn_chunk_set,
    chunk_directory_lock,
    drop_stale_chunk_text,
    is_tax_return,
    reconcile_consent,
    stored_consent,
    stored_tax_return_ids,
    withdraw_stored_chunk_set,
    write_chunk_set,
)
from data_ingestor.export.chunk_set import LOCK_FILE_NAME
from tests.docling_fixtures import WordTokenizer, build_sample_docling_json

pytestmark = pytest.mark.unit

DOC_ID = "0b1c2d3e-4f50-4a61-8b72-93a4b5c6d7e8"
DOC_META = {
    "sha256": "a" * 64,
    "entity_id": "11111111-1111-1111-1111-111111111111",
    "document_type": "report",
    "category": "Synthetic",
    "is_confidential": False,
    "consent_on_file": False,
    "title": "Synthetic Sample Report",
    "document_date": "2024-01-31",
}
TAX_META = {**DOC_META, "category": "Tax Returns", "document_type": "tax_return", "consent_on_file": True}
CONTRACT_CHUNK_FIELDS = {
    "chunk_id",
    "document_id",
    "trace_id",
    "text",
    "page_range",
    "section_hierarchy",
    "trust_score",
    "ocr_engine_provenance",
    "chunk_strategy",
    "token_count",
    "source_track",
    "hallucination_risk",
}


def _chunks() -> list[Chunk]:
    document = docling_json_to_document(build_sample_docling_json(), document_id=DOC_ID, extra_metadata=DOC_META)
    return HybridDocumentChunker(WordTokenizer(max_tokens=64)).chunk_document(document)


def test_chunk_set_has_contract_shape() -> None:
    chunk_set = build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META)
    assert chunk_set["schema_version"] == "1.1"
    assert chunk_set["document_id"] == DOC_ID
    assert chunk_set["source_track"] == "document"
    assert chunk_set["total_chunks"] == len(chunk_set["chunks"]) > 3
    uuid.UUID(chunk_set["trace_id"])
    for entry in chunk_set["chunks"]:
        assert entry.keys() >= CONTRACT_CHUNK_FIELDS
        uuid.UUID(entry["chunk_id"])
        assert entry["trace_id"] == chunk_set["trace_id"]
        assert entry["chunk_strategy"] == "hybrid"
        assert len(entry["page_range"]) == 2
        assert 1 <= entry["page_range"][0] <= entry["page_range"][1] <= 3
        assert isinstance(entry["token_count"], int)
        assert isinstance(entry["section_hierarchy"], list)
        assert "audio_fields" not in entry


def test_unscored_fields_are_null() -> None:
    for entry in build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META)["chunks"]:
        assert entry["trust_score"] is None
        assert entry["ocr_engine_provenance"] is None
        assert entry["hallucination_risk"] is None


def test_chunks_carry_document_fields_and_no_embedding_fields() -> None:
    for entry in build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META)["chunks"]:
        for key, value in DOC_META.items():
            assert entry[key] == value
        assert "embedding_model" not in entry
        assert "embedded_at" not in entry


def test_section_hierarchy_comes_from_headings() -> None:
    hierarchies = [
        e["section_hierarchy"] for e in build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META)["chunks"]
    ]
    # the document title is the root of every heading path
    assert ["Synthetic Sample Report", "Introduction"] in hierarchies
    assert ["Synthetic Sample Report", "Findings"] in hierarchies


def test_same_document_gives_identical_chunk_set() -> None:
    first = build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META)
    second = build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META)
    assert first == second


def test_explicit_trace_id_is_used() -> None:
    trace = str(uuid.uuid4())
    chunk_set = build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META, trace_id=trace)
    assert chunk_set["trace_id"] == trace


@pytest.mark.parametrize("bad", ["doc-1", "", "1234"])
def test_non_uuid_document_id_is_an_error(bad: str) -> None:
    chunks = _chunks()
    with pytest.raises(ChunkingError):
        build_chunk_set(bad, chunks, "hybrid", document_fields=DOC_META)


def test_non_uuid_trace_id_is_an_error() -> None:
    chunks = _chunks()
    with pytest.raises(ChunkingError):
        build_chunk_set(DOC_ID, chunks, "hybrid", document_fields=DOC_META, trace_id="nope")


def test_chunk_without_page_fails() -> None:
    with pytest.raises(ChunkingError):
        build_chunk_set(DOC_ID, [Chunk(content="no page")], "hybrid", document_fields=DOC_META)


@pytest.mark.parametrize(("start", "end"), [(0, 1), (-1, 2), (3, 2)])
def test_invalid_page_range_fails(start: int, end: int) -> None:
    with pytest.raises(ChunkingError, match="page range"):
        build_chunk_set(
            DOC_ID,
            [Chunk(content="x", start_page=start, end_page=end)],
            "hybrid",
            document_fields=DOC_META,
        )


@pytest.mark.parametrize(
    "missing",
    [
        {"entity_id": None},
        {"entity_id": ""},
        {"entity_id": 7},
        {"sha256": None},
        {"sha256": "  "},
        {"is_confidential": None},
        {"is_confidential": "false"},
        {"is_confidential": 0},
    ],
)
def test_missing_document_fields_are_an_error(missing: dict[str, Any]) -> None:
    chunks = _chunks()
    with pytest.raises(ChunkingError):
        build_chunk_set(DOC_ID, chunks, "hybrid", document_fields={**DOC_META, **missing})


@pytest.mark.parametrize("key", ["entity_id", "sha256", "is_confidential"])
def test_absent_document_fields_are_an_error(key: str) -> None:
    chunks = _chunks()
    fields = {k: v for k, v in DOC_META.items() if k != key}
    with pytest.raises(ChunkingError):
        build_chunk_set(DOC_ID, chunks, "hybrid", document_fields=fields)


def test_token_count_uses_cl100k_base() -> None:
    text = "Synthetic sample sentence for counting tokens, with punctuation."
    chunk_set = build_chunk_set(
        DOC_ID,
        [Chunk(content=text, start_page=1, end_page=1)],
        "hybrid",
        document_fields=DOC_META,
    )
    expected = len(tiktoken.get_encoding("cl100k_base").encode(text))
    assert chunk_set["chunks"][0]["token_count"] == expected > 5


def test_unavailable_encoding_is_a_chunking_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def offline(_name: str) -> None:
        raise OSError("no network")

    monkeypatch.setattr(tiktoken, "get_encoding", offline)
    chunks = _chunks()
    with pytest.raises(ChunkingError, match="TIKTOKEN_CACHE_DIR"):
        build_chunk_set(DOC_ID, chunks, "hybrid", document_fields=DOC_META)


def test_ids_are_stable_across_releases() -> None:
    # Golden values: a change to the ID namespace or recipe re-keys every stored chunk.
    chunk_set = build_chunk_set(
        DOC_ID,
        [Chunk(content="golden text", start_page=1, end_page=1)],
        "hybrid",
        document_fields=DOC_META,
    )
    assert chunk_set["trace_id"] == "42c01810-6bab-5c65-b31e-1905510bec04"
    assert chunk_set["chunks"][0]["chunk_id"] == "136456d7-f796-54e1-a4a4-f3019b90e3d4"


def test_write_creates_named_file_without_temp_leftovers(tmp_path: Path) -> None:
    chunk_set = build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META)
    target = write_chunk_set(chunk_set, tmp_path / "chunks")
    assert target == tmp_path / "chunks" / f"{DOC_ID}.json"
    assert json.loads(target.read_text(encoding="utf-8")) == chunk_set
    assert [p.name for p in (tmp_path / "chunks").iterdir()] == [f"{DOC_ID}.json"]
    # null scores serialise as JSON null, not a number or a string
    raw = json.loads(target.read_text(encoding="utf-8"))
    assert raw["chunks"][0]["trust_score"] is None


def test_rewrite_replaces_the_file(tmp_path: Path) -> None:
    chunk_set = build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META)
    write_chunk_set(chunk_set, tmp_path)
    replaced = {**chunk_set, "chunk_strategy": "token"}
    target = write_chunk_set(replaced, tmp_path)
    assert json.loads(target.read_text(encoding="utf-8"))["chunk_strategy"] == "token"
    assert len(list(tmp_path.iterdir())) == 1


def test_failed_serialisation_leaves_the_old_file(tmp_path: Path) -> None:
    chunk_set = build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META)
    write_chunk_set(chunk_set, tmp_path)
    before = (tmp_path / f"{DOC_ID}.json").read_text(encoding="utf-8")
    broken = {**chunk_set, "chunks": [{"text": object()}]}  # not JSON serialisable
    with pytest.raises(TypeError):
        write_chunk_set(broken, tmp_path)
    assert (tmp_path / f"{DOC_ID}.json").read_text(encoding="utf-8") == before


def test_failed_write_leaves_no_partial_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chunk_set = build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META)
    write_chunk_set(chunk_set, tmp_path)
    before = (tmp_path / f"{DOC_ID}.json").read_text(encoding="utf-8")

    def failing_replace(_self: Path, _target: object) -> None:
        raise OSError("disk full")

    # the temp file exists by now, so this exercises the cleanup path
    monkeypatch.setattr(Path, "replace", failing_replace)
    replaced = {**chunk_set, "chunk_strategy": "token"}
    with pytest.raises(OSError, match="disk full"):
        write_chunk_set(replaced, tmp_path)
    assert (tmp_path / f"{DOC_ID}.json").read_text(encoding="utf-8") == before
    assert [p.name for p in tmp_path.iterdir()] == [f"{DOC_ID}.json"]


def test_write_sweeps_stale_temp_files_of_the_document(tmp_path: Path) -> None:
    stale = tmp_path / f".{DOC_ID}.killed.tmp"
    stale.write_text("consented chunk text", encoding="utf-8")
    other = tmp_path / ".00000000-0000-4000-8000-000000000000.keep.tmp"
    other.write_text("another document", encoding="utf-8")
    write_chunk_set(build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META), tmp_path)
    assert not stale.exists()
    assert other.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_written_file_mode_is_explicit(tmp_path: Path) -> None:
    chunk_set = build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META)
    target = write_chunk_set(chunk_set, tmp_path)
    assert target.stat().st_mode & 0o777 == 0o644
    target = write_chunk_set(chunk_set, tmp_path, file_mode=0o640)
    assert target.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("mode", [0o444, 0o755, 0o4600, 0o200])
def test_unsafe_file_mode_is_refused(tmp_path: Path, mode: int) -> None:
    chunk_set = build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META)
    with pytest.raises(ChunkingError, match="file_mode"):
        write_chunk_set(chunk_set, tmp_path, file_mode=mode)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "document_id",
    ["../escape", "../../etc/passwd", "a/b", "doc-1", DOC_ID.upper(), f"{{{DOC_ID}}}", 42],
)
def test_write_refuses_an_id_that_is_not_a_plain_uuid(tmp_path: Path, document_id: object) -> None:
    chunk_set = {**build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META), "document_id": document_id}
    out = tmp_path / "out"
    with pytest.raises(ChunkingError):
        write_chunk_set(chunk_set, out)
    assert not out.exists()
    assert list(tmp_path.rglob("*.json")) == []


def test_write_refuses_a_set_without_document_id(tmp_path: Path) -> None:
    with pytest.raises(ChunkingError, match="document_id"):
        write_chunk_set({"chunks": []}, tmp_path)


# --- chunk command -------------------------------------------------------------


class _FakeClient:
    """Stands in for DoclingServeClient; subclasses set the status or error to return."""

    status = "success"
    error: Exception | None = None
    created = 0

    @classmethod
    def from_settings(cls, _settings: object) -> "_FakeClient":
        cls.created += 1
        return cls()

    def __enter__(self) -> "_FakeClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def convert(self, path: Path) -> ConversionResult:
        if self.error is not None:
            raise self.error
        return ConversionResult(build_sample_docling_json(), self.status, path.name)


def _fake_client(status: str = "success", error: Exception | None = None) -> type[_FakeClient]:
    return type("FakeClient", (_FakeClient,), {"status": status, "error": error, "created": 0})


def _patch_pipeline(monkeypatch: pytest.MonkeyPatch, client: type[_FakeClient] | None = None) -> list[dict[str, Any]]:
    """Fake docling-serve and the tokenizer; return the recorded ``load_tokenizer`` calls."""
    calls: list[dict[str, Any]] = []

    def fake_load_tokenizer(name: str, max_tokens: int, revision: str | None = None) -> WordTokenizer:
        calls.append({"name": name, "max_tokens": max_tokens, "revision": revision})
        return WordTokenizer(max_tokens=64)

    monkeypatch.setattr("data_ingestor.conversion.DoclingServeClient", client or _fake_client())
    monkeypatch.setattr("data_ingestor.chunking.hybrid_chunker.load_tokenizer", fake_load_tokenizer)
    return calls


def _source(tmp_path: Path) -> Path:
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-1.4 synthetic")
    return source


def _chunk_args(source: Path, *extra: str, entity_id: str | None = DOC_META["entity_id"]) -> list[str]:
    args = ["chunk", str(source), "--document-id", DOC_ID, *extra]
    if entity_id is not None:
        args += ["--entity-id", entity_id]
    return args


def test_cli_chunk_writes_chunk_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _source(tmp_path)
    _patch_pipeline(monkeypatch)

    out = tmp_path / "out"
    result = CliRunner().invoke(cli, _chunk_args(source, "--output-dir", str(out), "--category", "Synthetic"))
    assert result.exit_code == 0, result.output
    data = json.loads((out / f"{DOC_ID}.json").read_text(encoding="utf-8"))
    assert data["chunks"][0]["category"] == "Synthetic"
    assert data["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert data["chunk_strategy"] == "hybrid"
    # no document store record is read, so consent is never on file
    assert data["consent_on_file"] is False
    assert all(entry["consent_on_file"] is False for entry in data["chunks"])
    # confidential unless the caller says otherwise
    assert data["is_confidential"] is True
    assert all(entry["is_confidential"] is True for entry in data["chunks"])


def test_cli_chunk_not_confidential_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_pipeline(monkeypatch)
    out = tmp_path / "out"
    result = CliRunner().invoke(cli, _chunk_args(_source(tmp_path), "--output-dir", str(out), "--not-confidential"))
    assert result.exit_code == 0, result.output
    assert json.loads((out / f"{DOC_ID}.json").read_text(encoding="utf-8"))["is_confidential"] is False


def test_cli_chunk_passes_the_tokenizer_revision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch_pipeline(monkeypatch)
    monkeypatch.setenv("DATA_INGESTOR_CHUNK_TOKENIZER_REVISION", "pinned-revision")
    monkeypatch.setenv("DATA_INGESTOR_CHUNK_MAX_TOKENS", "256")
    result = CliRunner().invoke(cli, _chunk_args(_source(tmp_path), "--output-dir", str(tmp_path / "o")))
    assert result.exit_code == 0, result.output
    assert [(c["revision"], c["max_tokens"]) for c in calls] == [("pinned-revision", 256)]


def test_cli_chunk_default_directory_comes_from_the_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_pipeline(monkeypatch)
    target_dir = tmp_path / "from-env"
    monkeypatch.setenv("DATA_INGESTOR_CHUNKS_DIR", str(target_dir))
    result = CliRunner().invoke(cli, _chunk_args(_source(tmp_path)))
    assert result.exit_code == 0, result.output
    assert (target_dir / f"{DOC_ID}.json").is_file()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_cli_chunk_file_mode_comes_from_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_pipeline(monkeypatch)
    monkeypatch.setenv("DATA_INGESTOR_CHUNKS_FILE_MODE", "640")
    out = tmp_path / "out"
    result = CliRunner().invoke(cli, _chunk_args(_source(tmp_path), "--output-dir", str(out)))
    assert result.exit_code == 0, result.output
    assert (out / f"{DOC_ID}.json").stat().st_mode & 0o777 == 0o640


def test_cli_chunk_refuses_a_partial_conversion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_pipeline(monkeypatch, _fake_client(status="partial_success"))
    out = tmp_path / "out"
    result = CliRunner().invoke(cli, _chunk_args(_source(tmp_path), "--output-dir", str(out)))
    assert result.exit_code == 1
    assert "partial_success" in result.output
    assert not out.exists()


def test_cli_chunk_reports_a_conversion_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_pipeline(monkeypatch, _fake_client(error=ConversionError("docling-serve returned HTTP 503 for sample.pdf")))
    out = tmp_path / "out"
    result = CliRunner().invoke(cli, _chunk_args(_source(tmp_path), "--output-dir", str(out)))
    assert result.exit_code == 1
    assert "Error:" in result.output
    assert "HTTP 503" in result.output
    assert not out.exists()


def test_cli_chunk_reports_an_unexpected_error_by_type_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_pipeline(monkeypatch, _fake_client(error=IndexError("ZEBRA-PRIVATE-SENTENCE")))
    out = tmp_path / "out"
    result = CliRunner().invoke(cli, _chunk_args(_source(tmp_path), "--output-dir", str(out)))
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert "unexpected IndexError" in result.output
    assert "ZEBRA" not in result.output
    assert not out.exists()


def test_cli_chunk_does_not_show_the_input_a_validation_error_quotes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # pydantic's error is a ValueError, and its text repeats the rejected value
    number = TypeAdapter(int)
    with pytest.raises(ValidationError) as raised:
        number.validate_python("see [1] ZEBRA-PRIVATE-SENTENCE")
    _patch_pipeline(monkeypatch, _fake_client(error=raised.value))
    out = tmp_path / "out"
    result = CliRunner().invoke(cli, _chunk_args(_source(tmp_path), "--output-dir", str(out)))
    assert result.exit_code == 1
    assert "unexpected ValidationError" in result.output
    assert "ZEBRA" not in result.output
    assert not out.exists()


def test_cli_chunk_reports_a_bad_service_url_without_a_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATA_INGESTOR_DOCLING_SERVE_URL", "ftp://not-http")
    out = tmp_path / "out"
    result = CliRunner().invoke(cli, _chunk_args(_source(tmp_path), "--output-dir", str(out)))
    assert result.exit_code == 1
    assert "Error:" in result.output
    assert "Traceback" not in result.output
    assert not out.exists()


def test_cli_chunk_requires_entity_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _fake_client()
    _patch_pipeline(monkeypatch, client)
    result = CliRunner().invoke(cli, _chunk_args(_source(tmp_path), entity_id=None))
    assert result.exit_code == 2
    assert "entity-id" in result.output
    assert client.created == 0


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--document-id", "doc-1"],
        ["--entity-id", "not-a-uuid"],
        ["--trace-id", "nope"],
        ["--document-date", "31/01/2024"],
        ["--document-date", "2024-1-5"],
        ["--document-date", "2024-02-30"],
        ["--document-date", "2024-W05-3"],
        ["--document-date", "20240131"],
    ],
)
def test_cli_chunk_rejects_bad_options_before_converting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_args: list[str],
) -> None:
    client = _fake_client()
    _patch_pipeline(monkeypatch, client)
    args = ["chunk", str(_source(tmp_path)), "--document-id", DOC_ID, "--entity-id", DOC_META["entity_id"]]
    # a later occurrence of an option overrides the earlier one
    result = CliRunner().invoke(cli, [*args, *bad_args, "--output-dir", str(tmp_path / "o")])
    assert result.exit_code == 2, result.output
    assert client.created == 0
    assert not (tmp_path / "o").exists()


# --- tax-return consent -------------------------------------------------------


def _write_consented_tax_return(output_dir: Path) -> Path:
    return write_chunk_set(build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=TAX_META), output_dir)


@pytest.mark.parametrize("consent", [True, False])
def test_consent_on_file_is_copied_into_every_chunk(consent: bool) -> None:
    chunk_set = build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields={**DOC_META, "consent_on_file": consent})
    assert chunk_set["chunks"]
    assert chunk_set["consent_on_file"] is consent
    assert all(entry["consent_on_file"] is consent for entry in chunk_set["chunks"])


def test_set_carries_document_fields() -> None:
    chunk_set = build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=TAX_META)
    for key, value in TAX_META.items():
        assert chunk_set[key] == value


def test_chunk_metadata_does_not_override_document_consent() -> None:
    chunks = [
        Chunk(content="page one", start_page=1, end_page=1, metadata={"consent_on_file": True}),
        Chunk(content="page two", start_page=2, end_page=2, metadata={"consent_on_file": False}),
    ]
    chunk_set = build_chunk_set(DOC_ID, chunks, "hybrid", document_fields=DOC_META)
    assert [entry["consent_on_file"] for entry in chunk_set["chunks"]] == [False, False]


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, False),
        ({"consent_on_file": None}, False),
        ({"consent_on_file": "true"}, False),
        ({"consent_on_file": 1}, False),
        ({"consent_on_file": False}, False),
        ({"consent_on_file": True}, True),
    ],
)
def test_consent_is_true_only_when_exactly_true(fields: dict[str, Any], expected: bool) -> None:
    meta = {key: value for key, value in DOC_META.items() if key != "consent_on_file"}
    chunk_set = build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields={**meta, **fields})
    assert chunk_set["consent_on_file"] is expected
    assert all(entry["consent_on_file"] is expected for entry in chunk_set["chunks"])


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"category": "Tax Returns"}, True),
        ({"category": " tax returns "}, True),
        ({"document_type": "tax_return"}, True),
        ({"document_type": "TAX_ELECTION"}, True),
        ({"category": "Tax Return"}, True),
        ({"category": "tax-returns"}, True),
        ({"category": "TAX_RETURNS"}, True),
        ({"document_type": "tax-return"}, True),
        ({"document_type": "Tax  Return"}, True),
        ({"document_type": "tax election"}, True),
        ({"category": 5, "document_type": ["tax_return"]}, False),
        ({"category": "Synthetic", "document_type": "report"}, False),
        ({"category": None, "document_type": None}, False),
        ({}, False),
    ],
)
def test_is_tax_return(fields: dict[str, Any], expected: bool) -> None:
    assert is_tax_return(fields) is expected


@pytest.mark.parametrize("consent", [False, None, "true"])
@pytest.mark.parametrize("marker", [{"category": "Tax Returns"}, {"document_type": "tax_return"}])
def test_tax_return_without_consent_is_refused(consent: object, marker: dict[str, str]) -> None:
    fields = {**DOC_META, **marker, "consent_on_file": consent}
    with pytest.raises(ChunkingError, match="consent"):
        build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=fields)


def test_tax_return_with_consent_is_chunked() -> None:
    chunk_set = build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=TAX_META)
    assert chunk_set["total_chunks"] > 0
    assert all(entry["consent_on_file"] is True for entry in chunk_set["chunks"])


def test_withdrawn_chunk_set_has_no_text_and_no_consent() -> None:
    withdrawn = build_withdrawn_chunk_set(DOC_ID, TAX_META)
    assert withdrawn["consent_on_file"] is False
    assert withdrawn["chunks"] == []
    assert withdrawn["total_chunks"] == 0
    assert withdrawn["schema_version"] == "1.1"
    assert withdrawn["source_track"] == "document"
    uuid.UUID(withdrawn["trace_id"])
    # the document stays recognisable as a tax return, with its hash, so a reader can act on it
    assert withdrawn["category"] == "Tax Returns"
    assert withdrawn["sha256"] == TAX_META["sha256"]
    assert '"text"' not in json.dumps(withdrawn)


def test_stored_consent_reads_the_existing_file(tmp_path: Path) -> None:
    assert stored_consent(tmp_path, DOC_ID) is None
    _write_consented_tax_return(tmp_path)
    assert stored_consent(tmp_path, DOC_ID) is True
    write_chunk_set(build_withdrawn_chunk_set(DOC_ID, TAX_META), tmp_path)
    assert stored_consent(tmp_path, DOC_ID) is False


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        json.dumps({"document_id": DOC_ID, "chunks": []}),
        json.dumps({"document_id": DOC_ID, "chunks": [{"text": "x"}]}),
        json.dumps({"document_id": DOC_ID, "consent_on_file": True, "chunks": [{"consent_on_file": "true"}]}),
        json.dumps({"document_id": DOC_ID, "consent_on_file": True}),
        json.dumps({"document_id": DOC_ID, "consent_on_file": True, "chunks": "none"}),
        json.dumps({"document_id": DOC_ID, "consent_on_file": True, "chunks": [{"consent_on_file": True}, "x"]}),
        json.dumps({"document_id": DOC_ID, "chunks": [{"consent_on_file": True}]}),
    ],
)
def test_stored_consent_fails_closed(tmp_path: Path, content: str) -> None:
    (tmp_path / f"{DOC_ID}.json").write_text(content, encoding="utf-8")
    assert stored_consent(tmp_path, DOC_ID) is False


def test_deeply_nested_stored_set_counts_as_not_consented(tmp_path: Path) -> None:
    (tmp_path / f"{DOC_ID}.json").write_text("[" * 100_000, encoding="utf-8")
    assert stored_consent(tmp_path, DOC_ID) is False


def test_reconcile_ignores_documents_that_are_not_tax_returns(tmp_path: Path) -> None:
    assert reconcile_consent(DOC_ID, DOC_META, tmp_path) is ConsentAction.NOT_REQUIRED
    assert list(tmp_path.iterdir()) == []


def test_reconcile_skips_unconsented_tax_return_with_no_chunk_set(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="data_ingestor.export.chunk_set")
    fields = {**TAX_META, "consent_on_file": False}
    assert reconcile_consent(DOC_ID, fields, tmp_path) is ConsentAction.SKIP
    assert list(tmp_path.iterdir()) == []
    assert DOC_ID in caplog.text
    # logged by document ID only
    assert TAX_META["title"] not in caplog.text
    assert TAX_META["sha256"] not in caplog.text


def test_reconcile_chunks_a_newly_consented_tax_return(tmp_path: Path) -> None:
    assert reconcile_consent(DOC_ID, TAX_META, tmp_path) is ConsentAction.CHUNK
    _write_consented_tax_return(tmp_path)
    assert reconcile_consent(DOC_ID, TAX_META, tmp_path) is ConsentAction.UNCHANGED


def test_withdrawn_consent_rewrites_the_chunk_set(tmp_path: Path) -> None:
    target = _write_consented_tax_return(tmp_path)
    before = target.read_text(encoding="utf-8")

    withdrawn_fields = {**TAX_META, "consent_on_file": False}
    assert reconcile_consent(DOC_ID, withdrawn_fields, tmp_path) is ConsentAction.WITHDRAWN

    after = target.read_text(encoding="utf-8")
    assert after != before
    data = json.loads(after)
    assert data["document_id"] == DOC_ID
    assert data["consent_on_file"] is False
    assert data["chunks"] == []
    assert data["total_chunks"] == 0
    # the hash is unchanged: only consent changed, and that alone rewrites the file
    assert data["sha256"] == TAX_META["sha256"]
    for chunk in json.loads(before)["chunks"]:
        assert chunk["text"] not in after
    assert [p.name for p in tmp_path.iterdir()] == [f"{DOC_ID}.json"]


def test_withdrawal_is_idempotent(tmp_path: Path) -> None:
    _write_consented_tax_return(tmp_path)
    withdrawn_fields = {**TAX_META, "consent_on_file": False}
    reconcile_consent(DOC_ID, withdrawn_fields, tmp_path)
    target = tmp_path / f"{DOC_ID}.json"
    first = target.read_text(encoding="utf-8")
    first_inode = target.stat().st_ino
    assert reconcile_consent(DOC_ID, withdrawn_fields, tmp_path) is ConsentAction.WITHDRAWN
    assert target.read_text(encoding="utf-8") == first
    assert target.stat().st_ino == first_inode  # not rewritten


def test_failed_withdrawal_write_raises_and_leaves_the_stored_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _write_consented_tax_return(tmp_path)
    before = target.read_text(encoding="utf-8")

    def failing_write(*_args: object, **_kwargs: object) -> Path:
        raise OSError("read-only file system")

    monkeypatch.setattr("data_ingestor.export.chunk_set.write_chunk_set", failing_write)
    with pytest.raises(OSError, match="read-only"):
        reconcile_consent(DOC_ID, {**TAX_META, "consent_on_file": False}, tmp_path)
    assert target.read_text(encoding="utf-8") == before


def test_withdrawal_is_written_even_when_the_record_is_incomplete(tmp_path: Path) -> None:
    _write_consented_tax_return(tmp_path)
    incomplete = {"category": "Tax Returns", "consent_on_file": None}
    assert reconcile_consent(DOC_ID, incomplete, tmp_path) is ConsentAction.WITHDRAWN
    data = json.loads((tmp_path / f"{DOC_ID}.json").read_text(encoding="utf-8"))
    assert data["chunks"] == []
    assert data["consent_on_file"] is False
    assert data["is_confidential"] is True  # unknown is treated as confidential
    assert data["sha256"] is None


def test_corrupt_chunk_set_of_unconsented_tax_return_is_replaced(tmp_path: Path) -> None:
    (tmp_path / f"{DOC_ID}.json").write_text("{broken", encoding="utf-8")
    withdrawn_fields = {**TAX_META, "consent_on_file": False}
    assert reconcile_consent(DOC_ID, withdrawn_fields, tmp_path) is ConsentAction.WITHDRAWN
    assert json.loads((tmp_path / f"{DOC_ID}.json").read_text(encoding="utf-8"))["consent_on_file"] is False


def test_regranted_consent_is_chunked_again(tmp_path: Path) -> None:
    write_chunk_set(build_withdrawn_chunk_set(DOC_ID, TAX_META), tmp_path)
    assert reconcile_consent(DOC_ID, TAX_META, tmp_path) is ConsentAction.CHUNK
    _write_consented_tax_return(tmp_path)
    data = json.loads((tmp_path / f"{DOC_ID}.json").read_text(encoding="utf-8"))
    assert data["consent_on_file"] is True
    assert data["total_chunks"] > 0


def test_reconcile_rejects_bad_document_id(tmp_path: Path) -> None:
    with pytest.raises(ChunkingError):
        reconcile_consent("doc-1", TAX_META, tmp_path)


@pytest.mark.parametrize(
    "flags",
    [
        ["--category", "Tax Returns"],
        ["--category", "tax-return"],
        ["--document-type", "tax_return"],
        ["--document-type", "Tax-Election"],
    ],
)
def test_cli_chunk_refuses_tax_return(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str]) -> None:
    client = _fake_client()
    _patch_pipeline(monkeypatch, client)
    out = tmp_path / "out"
    result = CliRunner().invoke(cli, _chunk_args(_source(tmp_path), "--output-dir", str(out), *flags))
    assert result.exit_code == 1
    assert "consent" in result.output
    assert client.created == 0
    assert not out.exists()


# --- stored tax returns and deleted documents ----------------------------------------------

OTHER_ID = "7d8e9f00-1a2b-4c3d-8e4f-5a6b7c8d9e0f"
THIRD_ID = "3b4c5d6e-7f80-4192-a3b4-c5d6e7f80912"


def _stored_set(output_dir: Path, document_id: str, **fields: object) -> None:
    """Write a chunk set by hand: ``fields`` override the carried document fields."""
    carried = {
        "entity_id": "11111111-1111-4111-8111-111111111111",
        "document_type": "tax_return",
        "category": "Tax Returns",
        "is_confidential": True,
        "consent_on_file": True,
        "title": "Synthetic Return",
        "document_date": "2025-01-31",
        "sha256": "a" * 64,
        **fields,
    }
    chunks = [{"text": "synthetic consented text", **carried, "chunk_id": "c1"}]
    write_chunk_set(
        {
            "document_id": document_id,
            "trace_id": "5f4e3d2c-1b0a-4f9e-8d7c-6b5a4f3e2d1c",
            "chunk_strategy": "hybrid",
            "total_chunks": 1,
            **carried,
            "chunks": chunks,
        },
        output_dir,
    )


def test_stored_tax_return_ids_lists_sets_whose_own_fields_say_tax_return(tmp_path: Path) -> None:
    _stored_set(tmp_path, DOC_ID)
    _stored_set(tmp_path, OTHER_ID, category="Other", document_type="tax-election")
    _stored_set(tmp_path, THIRD_ID, category="LLCs", document_type="operating_agreement")
    assert sorted(stored_tax_return_ids(tmp_path)) == sorted([DOC_ID, OTHER_ID])


def test_stored_tax_return_ids_ignores_files_that_are_not_chunk_sets(tmp_path: Path) -> None:
    (tmp_path / "notes.json").write_text("{}", encoding="utf-8")
    (tmp_path / f".{DOC_ID}.abc.tmp").write_text("{}", encoding="utf-8")
    (tmp_path / "readme.txt").write_text("x", encoding="utf-8")
    assert stored_tax_return_ids(tmp_path) == []


def test_stored_tax_return_ids_of_a_missing_directory_is_empty(tmp_path: Path) -> None:
    assert stored_tax_return_ids(tmp_path / "absent") == []


def test_stored_tax_return_ids_includes_a_set_it_cannot_read(tmp_path: Path) -> None:
    # fail closed: an unreadable set may still hold consented text, so it is not assumed harmless
    (tmp_path / f"{DOC_ID}.json").write_text("{not json", encoding="utf-8")
    assert stored_tax_return_ids(tmp_path) == [DOC_ID]


def test_withdraw_stored_chunk_set_removes_the_text_and_keeps_the_fields(tmp_path: Path) -> None:
    _stored_set(tmp_path, DOC_ID)
    assert withdraw_stored_chunk_set(DOC_ID, tmp_path) is ConsentAction.WITHDRAWN
    data = json.loads((tmp_path / f"{DOC_ID}.json").read_text(encoding="utf-8"))
    assert data["chunks"] == []
    assert data["total_chunks"] == 0
    assert data["consent_on_file"] is False
    assert data["category"] == "Tax Returns"
    assert data["entity_id"] == "11111111-1111-4111-8111-111111111111"
    assert data["trace_id"] == "5f4e3d2c-1b0a-4f9e-8d7c-6b5a4f3e2d1c"
    assert "synthetic consented text" not in (tmp_path / f"{DOC_ID}.json").read_text(encoding="utf-8")
    assert stored_consent(tmp_path, DOC_ID) is False


def test_withdraw_stored_chunk_set_is_idempotent(tmp_path: Path) -> None:
    _stored_set(tmp_path, DOC_ID)
    withdraw_stored_chunk_set(DOC_ID, tmp_path)
    before = (tmp_path / f"{DOC_ID}.json").read_bytes()
    assert withdraw_stored_chunk_set(DOC_ID, tmp_path) is ConsentAction.WITHDRAWN
    assert (tmp_path / f"{DOC_ID}.json").read_bytes() == before


def test_withdraw_stored_chunk_set_of_an_unreadable_set_still_removes_the_text(tmp_path: Path) -> None:
    (tmp_path / f"{DOC_ID}.json").write_text("{not json synthetic text", encoding="utf-8")
    assert withdraw_stored_chunk_set(DOC_ID, tmp_path) is ConsentAction.WITHDRAWN
    data = json.loads((tmp_path / f"{DOC_ID}.json").read_text(encoding="utf-8"))
    assert data["chunks"] == []
    assert data["consent_on_file"] is False


def _unreadable(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Make reading the file called ``name`` fail with an OSError, as a transient I/O fault would."""
    real_read_text = Path.read_text

    def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == name:
            msg = "input/output error"
            raise OSError(msg)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)


def test_withdraw_stored_chunk_set_that_cannot_be_read_raises_and_leaves_the_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a read fault says nothing about the content, so the set must not be blanked on a guess
    _stored_set(tmp_path, DOC_ID)
    before = (tmp_path / f"{DOC_ID}.json").read_bytes()
    _unreadable(monkeypatch, f"{DOC_ID}.json")
    with pytest.raises(OSError, match="input/output error"):
        withdraw_stored_chunk_set(DOC_ID, tmp_path)
    assert (tmp_path / f"{DOC_ID}.json").read_bytes() == before


def test_stored_tax_return_ids_includes_a_set_it_cannot_read_so_that_it_is_handled_on_its_own(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stored_set(tmp_path, DOC_ID)
    _stored_set(tmp_path, OTHER_ID)
    _unreadable(monkeypatch, f"{DOC_ID}.json")
    assert sorted(stored_tax_return_ids(tmp_path)) == sorted([DOC_ID, OTHER_ID])


def test_withdraw_stored_chunk_set_refuses_a_set_that_is_not_a_tax_return(tmp_path: Path) -> None:
    _stored_set(tmp_path, DOC_ID, category="LLCs", document_type="operating_agreement")
    before = (tmp_path / f"{DOC_ID}.json").read_bytes()
    with pytest.raises(ChunkingError, match="not a tax return"):
        withdraw_stored_chunk_set(DOC_ID, tmp_path)
    assert (tmp_path / f"{DOC_ID}.json").read_bytes() == before


def test_withdraw_stored_chunk_set_is_idempotent_on_a_set_blanked_from_an_unreadable_file(tmp_path: Path) -> None:
    # the first call leaves null category and document_type; the second must see an already
    # withdrawn set, not a document that is "not a tax return"
    (tmp_path / f"{DOC_ID}.json").write_text("{not json synthetic text", encoding="utf-8")
    assert withdraw_stored_chunk_set(DOC_ID, tmp_path) is ConsentAction.WITHDRAWN
    after_first = (tmp_path / f"{DOC_ID}.json").read_bytes()
    assert withdraw_stored_chunk_set(DOC_ID, tmp_path) is ConsentAction.WITHDRAWN
    assert (tmp_path / f"{DOC_ID}.json").read_bytes() == after_first


def test_withdraw_stored_chunk_set_does_not_write_when_the_set_is_already_withdrawn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / f"{DOC_ID}.json").write_text("{not json", encoding="utf-8")
    withdraw_stored_chunk_set(DOC_ID, tmp_path)

    def no_write(*_args: object, **_kwargs: object) -> Path:
        msg = "must not write"
        raise AssertionError(msg)

    monkeypatch.setattr("data_ingestor.export.chunk_set.write_chunk_set", no_write)
    assert withdraw_stored_chunk_set(DOC_ID, tmp_path) is ConsentAction.WITHDRAWN


def test_withdraw_stored_chunk_set_refuses_a_set_with_no_category_that_still_holds_text(tmp_path: Path) -> None:
    # not blanked and not a tax return: only an already-blanked set is accepted without a tax-return label
    _stored_set(tmp_path, DOC_ID, category=None, document_type=None)
    before = (tmp_path / f"{DOC_ID}.json").read_bytes()
    with pytest.raises(ChunkingError, match="not a tax return"):
        withdraw_stored_chunk_set(DOC_ID, tmp_path)
    assert (tmp_path / f"{DOC_ID}.json").read_bytes() == before


def test_withdraw_stored_chunk_set_without_a_set_does_nothing(tmp_path: Path) -> None:
    assert withdraw_stored_chunk_set(DOC_ID, tmp_path) is ConsentAction.SKIP
    assert list(tmp_path.iterdir()) == []


def test_withdraw_stored_chunk_set_rejects_a_bad_document_id(tmp_path: Path) -> None:
    with pytest.raises(ChunkingError):
        withdraw_stored_chunk_set("doc-1", tmp_path)


def test_a_failed_withdrawal_write_is_raised_and_leaves_the_stored_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stored_set(tmp_path, DOC_ID)
    before = (tmp_path / f"{DOC_ID}.json").read_bytes()

    def failing_write(*_args: object, **_kwargs: object) -> Path:
        msg = "disk full"
        raise OSError(msg)

    monkeypatch.setattr("data_ingestor.export.chunk_set.write_chunk_set", failing_write)
    with pytest.raises(OSError, match="disk full"):
        withdraw_stored_chunk_set(DOC_ID, tmp_path)
    assert (tmp_path / f"{DOC_ID}.json").read_bytes() == before


# --- out-of-date text of a document that can no longer be chunked ------------------------


def test_drop_stale_chunk_text_leaves_a_missing_or_text_free_set_alone(tmp_path: Path) -> None:
    assert drop_stale_chunk_text(DOC_ID, DOC_META, tmp_path) is False
    assert list(tmp_path.iterdir()) == []
    write_chunk_set(build_withdrawn_chunk_set(DOC_ID, DOC_META), tmp_path)
    before = (tmp_path / f"{DOC_ID}.json").read_bytes()

    assert drop_stale_chunk_text(DOC_ID, {**DOC_META, "sha256": "b" * 64}, tmp_path) is False

    assert (tmp_path / f"{DOC_ID}.json").read_bytes() == before


def test_drop_stale_chunk_text_replaces_a_set_that_is_not_json(tmp_path: Path) -> None:
    (tmp_path / f"{DOC_ID}.json").write_text('{"chunks": [{"text": "old', encoding="utf-8")

    assert drop_stale_chunk_text(DOC_ID, DOC_META, tmp_path) is True

    stored = json.loads((tmp_path / f"{DOC_ID}.json").read_text(encoding="utf-8"))
    assert stored["chunks"] == []
    assert stored["sha256"] == DOC_META["sha256"]


def test_drop_stale_chunk_text_keeps_no_text_of_a_tax_return_without_consent(tmp_path: Path) -> None:
    write_chunk_set(build_chunk_set(DOC_ID, _chunks(), "hybrid", document_fields=DOC_META), tmp_path)
    fields = {**DOC_META, "category": "Tax Returns", "consent_on_file": False}

    assert drop_stale_chunk_text(DOC_ID, fields, tmp_path) is True

    stored = json.loads((tmp_path / f"{DOC_ID}.json").read_text(encoding="utf-8"))
    assert stored["chunks"] == []
    assert stored["category"] == "Tax Returns"


# --- one run at a time per chunk directory --------------------------------------------


def test_a_second_lock_on_the_chunk_directory_is_refused_until_the_first_is_released(tmp_path: Path) -> None:
    out = tmp_path / "chunks"
    with chunk_directory_lock(out):
        with pytest.raises(ChunkDirectoryBusyError, match="another chunk run"), chunk_directory_lock(out):
            pass
        assert stored_tax_return_ids(out) == []
        assert list(out.glob("*.json")) == []
    with chunk_directory_lock(out):
        pass


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_other_users_cannot_open_the_lock_file(tmp_path: Path) -> None:
    # anyone who can open the file can take the lock and turn every run away
    previous = os.umask(0)
    try:
        with chunk_directory_lock(tmp_path):
            assert (tmp_path / LOCK_FILE_NAME).stat().st_mode & 0o007 == 0
    finally:
        os.umask(previous)


def test_a_killed_run_leaves_no_stale_lock(tmp_path: Path) -> None:
    code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from data_ingestor.export import chunk_directory_lock\n"
        "with chunk_directory_lock(Path(sys.argv[1])):\n"
        "    print('locked', flush=True)\n"
        "    time.sleep(120)\n"
    )
    command = [sys.executable, "-c", code, str(tmp_path)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as child:  # noqa: S603
        try:
            assert child.stdout is not None
            assert any(line.strip() == "locked" for line in child.stdout)  # imports may print first
            with pytest.raises(ChunkDirectoryBusyError), chunk_directory_lock(tmp_path):
                pass
        finally:
            child.kill()
    # On Windows a venv's python is a launcher: killing it ends the interpreter that holds the lock
    # a moment later, so the lock is not necessarily free the instant the kill returns.
    deadline = time.monotonic() + 10
    while True:
        try:
            with chunk_directory_lock(tmp_path):
                return
        except ChunkDirectoryBusyError:
            assert time.monotonic() < deadline, "the lock outlived its holder"
            time.sleep(0.05)


@pytest.mark.parametrize("held", [False, True])
def test_the_lock_needs_no_fcntl_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: bool) -> None:
    calls: list[int] = []

    def locking(_fd: int, mode: int, _size: int) -> None:
        calls.append(mode)
        if held:
            raise PermissionError(13, "Permission denied")

    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=locking))
    monkeypatch.setitem(sys.modules, "fcntl", None)  # importing it now fails, as it does on Windows
    monkeypatch.setattr(sys, "platform", "win32")

    if held:
        with pytest.raises(ChunkDirectoryBusyError), chunk_directory_lock(tmp_path):
            pass
        assert calls == [2]
    else:
        with chunk_directory_lock(tmp_path):
            assert calls == [2]
        assert calls == [2, 0]


def test_cli_chunk_refuses_a_directory_another_run_is_using(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_pipeline(monkeypatch)
    out = tmp_path / "out"
    with chunk_directory_lock(out):
        result = CliRunner().invoke(cli, _chunk_args(_source(tmp_path), "--output-dir", str(out)))
    assert result.exit_code == 1
    assert "another chunk run" in result.output
    assert list(out.glob("*.json")) == []


def test_cli_chunk_shows_a_directory_name_that_looks_like_markup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_pipeline(monkeypatch)
    out = tmp_path / "chunks[/x]"
    with chunk_directory_lock(out):
        result = CliRunner().invoke(cli, _chunk_args(_source(tmp_path), "--output-dir", str(out)))
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert "another chunk run" in result.output
    written = CliRunner().invoke(cli, _chunk_args(_source(tmp_path), "--output-dir", str(out)))
    assert written.exit_code == 0, repr(written.exception)
