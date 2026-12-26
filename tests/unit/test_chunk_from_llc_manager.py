"""Tests for ``chunk --from-llc-manager``: chunk documents listed by the document store API.

The document store is an in-process fake (see tests/documents_api_fake.py) and docling-serve and
the tokenizer are faked as in test_chunk_set.py. All documents and IDs are synthetic.
"""

import hashlib
import json
import signal
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import tiktoken
from click.testing import CliRunner, Result

from data_ingestor.cli.main import cli
from data_ingestor.conversion import ConversionResult
from data_ingestor.core.exceptions import ConversionError, UnsupportedDocumentError
from data_ingestor.export import ChunkDirectoryBusyError, chunk_directory_lock, stored_consent
from data_ingestor.export import chunk_set as chunk_set_module
from data_ingestor.pipeline.documents_sync import SyncReport
from tests.docling_fixtures import WordTokenizer, build_sample_docling_json
from tests.documents_api_fake import (
    API_KEY,
    BASE_URL,
    FakeDocumentsApi,
    make_document,
    make_tax_return,
)

pytestmark = pytest.mark.unit

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
SINCE = (T0 - timedelta(days=1)).isoformat()


# --- harness -------------------------------------------------------------------------


class Pipeline:
    """The faked conversion and tokenizer, recording what was converted."""

    def __init__(self) -> None:
        self.converted: list[str] = []
        self.status = "success"
        self.errors: dict[str, Exception] = {}
        self.pageless: set[str] = set()  # converted without page numbers, as a text file is
        self.tokenizer_loads = 0
        self.on_convert: Callable[[Path], None] | None = None


@pytest.fixture
def pipeline(monkeypatch: pytest.MonkeyPatch) -> Pipeline:
    state = Pipeline()

    class FakeDoclingClient:
        @classmethod
        def from_settings(cls, _settings: object) -> "FakeDoclingClient":
            return cls()

        def __enter__(self) -> "FakeDoclingClient":
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def convert(self, path: Path) -> ConversionResult:
            state.converted.append(path.stem)
            if state.on_convert is not None:
                state.on_convert(path)
            if path.stem in state.errors:
                raise state.errors[path.stem]
            tree = build_sample_docling_json(with_pages=path.stem not in state.pageless)
            return ConversionResult(tree, state.status, path.name)

    def fake_load_tokenizer(_name: str, _max_tokens: int, revision: str | None = None) -> WordTokenizer:
        state.tokenizer_loads += 1
        return WordTokenizer(max_tokens=64)

    monkeypatch.setattr("data_ingestor.conversion.DoclingServeClient", FakeDoclingClient)
    monkeypatch.setattr("data_ingestor.chunking.hybrid_chunker.load_tokenizer", fake_load_tokenizer)
    return state


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A private temp directory, so a test can check nothing is left behind."""
    # tiktoken downloads its vocabulary into the temp directory on first use; load it before the
    # redirect, or a test that happens to run first in its process finds the download left behind
    tiktoken.get_encoding("cl100k_base")
    directory = tmp_path / "scratch"
    directory.mkdir()
    monkeypatch.setenv("TMPDIR", str(directory))
    monkeypatch.setattr("tempfile.tempdir", None)
    return directory


def use_api(monkeypatch: pytest.MonkeyPatch, api: FakeDocumentsApi) -> None:
    """Route the real client, built from the real settings, to the fake service."""
    monkeypatch.setattr(httpx, "HTTPTransport", lambda **_kwargs: api.transport)
    monkeypatch.setenv("DATA_INGESTOR_LLC_MANAGER_URL", BASE_URL)
    monkeypatch.setenv("DATA_INGESTOR_LLC_MANAGER_API_KEY", API_KEY)


def run(out: Path, *args: str) -> Result:
    return CliRunner().invoke(cli, ["chunk", "--from-llc-manager", "--output-dir", str(out), *args])


def load(out: Path, document_id: str) -> dict[str, Any]:
    return json.loads((out / f"{document_id}.json").read_text(encoding="utf-8"))


def written(out: Path) -> set[str]:
    return {p.stem for p in out.glob("*.json")} if out.exists() else set()


def write_consented_set(out: Path, document: dict[str, Any]) -> None:
    """Chunk a consented tax return once, so a stored chunk set exists."""
    result = run(out)
    assert result.exit_code == 0, result.output
    assert stored_consent(out, document["id"]) is True


# --- listing and chunking --------------------------------------------------------------


def test_the_tokenizer_is_loaded_once_for_a_whole_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    documents = [make_document(updated_at=T0), make_document(updated_at=T0)]
    use_api(monkeypatch, FakeDocumentsApi(documents))

    result = run(tmp_path / "out")

    assert result.exit_code == 0, result.output
    assert len(pipeline.converted) == 2
    assert pipeline.tokenizer_loads == 1


def test_every_listed_document_is_downloaded_chunked_and_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    first = make_document(title="First Synthetic Agreement", updated_at=T0)
    second = make_document(title="Second Synthetic Agreement", is_confidential=False, updated_at=T0)
    api = FakeDocumentsApi([first, second])
    use_api(monkeypatch, api)
    out = tmp_path / "out"

    result = run(out)

    assert result.exit_code == 0, result.output
    assert written(out) == {first["id"], second["id"]}
    data = load(out, first["id"])
    assert data["document_id"] == first["id"]
    assert data["entity_id"] == first["entity_id"]
    assert data["category"] == "LLCs"
    assert data["document_type"] == "operating_agreement"
    assert data["title"] == "First Synthetic Agreement"
    assert data["document_date"] == "2025-06-30"
    assert data["sha256"] == first["sha256"]
    assert data["is_confidential"] is True
    assert data["consent_on_file"] is False
    assert data["total_chunks"] > 0
    assert load(out, second["id"])["is_confidential"] is False
    assert all(entry["entity_id"] == first["entity_id"] for entry in data["chunks"])
    # titles can be personal; the console shows IDs and counts only
    assert "Synthetic Agreement" not in result.output
    assert "Chunked 2" in result.output


@pytest.fixture
def stop_signals() -> Iterator[None]:
    """Give the stop signals their default action, which is what a run started from a shell has."""
    before = {number: signal.signal(number, signal.SIG_DFL) for number in (signal.SIGTERM, signal.SIGHUP)}
    yield
    for number, handler in before.items():
        signal.signal(number, handler)


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP], ids=["sigterm", "sighup"])
def test_a_stopped_run_leaves_no_downloaded_file(
    number: signal.Signals,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
    stop_signals: None,
) -> None:
    held: list[Path] = []
    left_at_the_end: list[list[Path]] = []

    def stop(path: Path) -> None:
        held.append(path)
        assert path.is_file()
        assert scratch in path.parents
        assert signal.getsignal(number) != signal.SIG_DFL  # sending it would end the test process
        signal.raise_signal(number)

    def leave(code: int) -> None:
        left_at_the_end.append(list(scratch.iterdir()))  # the real exit runs no clean-up after this
        raise SystemExit(code)

    pipeline.on_convert = stop
    monkeypatch.setattr("data_ingestor.utils.stop_signals._leave", leave)
    use_api(monkeypatch, FakeDocumentsApi([make_document(updated_at=T0), make_document(updated_at=T0)]))

    result = run(tmp_path / "out")

    assert result.exit_code == 128 + number, result.output
    assert len(held) == 1  # the run stopped rather than going on to the next document
    assert left_at_the_end == [[]]
    assert written(tmp_path / "out") == set()
    assert signal.getsignal(number) == signal.SIG_DFL


@pytest.mark.parametrize("from_store", [True, False], ids=["document-store", "one-file"])
def test_a_run_stopped_while_writing_leaves_no_part_of_a_chunk_set(
    from_store: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
    stop_signals: None,
) -> None:
    out = tmp_path / "out"
    part_written: list[list[Path]] = []
    left_at_the_end: list[list[Path]] = []

    def stop(_descriptor: int) -> None:
        part_written.append(list(out.glob(".*.tmp")))
        assert signal.getsignal(signal.SIGTERM) != signal.SIG_DFL  # sending it would end the test process
        signal.raise_signal(signal.SIGTERM)

    def leave(code: int) -> None:
        left_at_the_end.append(list(out.glob(".*.tmp")))
        raise SystemExit(code)

    monkeypatch.setattr("data_ingestor.export.chunk_set.os.fsync", stop)
    monkeypatch.setattr("data_ingestor.utils.stop_signals._leave", leave)
    if from_store:
        use_api(monkeypatch, FakeDocumentsApi([make_document(updated_at=T0)]))
        result = run(out)
    else:
        source = tmp_path / "sample.pdf"
        source.write_bytes(b"%PDF-1.4 synthetic")
        ids = ["--document-id", str(uuid.uuid4()), "--entity-id", str(uuid.uuid4())]
        result = CliRunner().invoke(cli, ["chunk", str(source), *ids, "--output-dir", str(out)])

    assert result.exit_code == 128 + signal.SIGTERM, result.output
    assert [len(files) for files in part_written] == [1]  # the signal arrived with a set half written
    assert left_at_the_end == [[]]
    assert written(out) == set()


def test_an_ignored_hangup_stays_ignored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
    stop_signals: None,
) -> None:
    signal.signal(signal.SIGHUP, signal.SIG_IGN)  # as nohup does
    seen: list[object] = []
    pipeline.on_convert = lambda _path: seen.append(signal.getsignal(signal.SIGHUP))
    use_api(monkeypatch, FakeDocumentsApi([make_document(updated_at=T0)]))

    result = run(tmp_path / "out")

    assert result.exit_code == 0, result.output
    assert seen == [signal.SIG_IGN]


def test_downloaded_files_are_removed_after_each_document(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    api = FakeDocumentsApi([make_document(updated_at=T0), make_document(updated_at=T0)])
    use_api(monkeypatch, api)
    assert run(tmp_path / "out").exit_code == 0
    assert list(scratch.iterdir()) == []


def test_the_file_is_converted_under_its_document_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_document(updated_at=T0, title="Name That Must Not Reach The Converter")
    use_api(monkeypatch, FakeDocumentsApi([doc]))
    assert run(tmp_path / "out").exit_code == 0
    assert pipeline.converted == [doc["id"]]


def test_updated_since_limits_which_documents_are_chunked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    old = make_document(updated_at=T0 - timedelta(days=5))
    new = make_document(updated_at=T0)
    api = FakeDocumentsApi([old, new])
    use_api(monkeypatch, api)
    out = tmp_path / "out"

    result = run(out, "--updated-since", SINCE)

    assert result.exit_code == 0, result.output
    assert written(out) == {new["id"]}
    assert api.file_requests() == [f"/api/v1/documents/{new['id']}/file"]
    sent = {q["updated_since"] for path, q in api.requests if "updated_since" in q}
    assert sent == {"2026-02-28T12:00:00+00:00"}


def test_updated_since_accepts_a_plain_date(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    api = FakeDocumentsApi([make_document(updated_at=T0)])
    use_api(monkeypatch, api)
    assert run(tmp_path / "out", "--updated-since", "2026-03-01").exit_code == 0
    assert {q["updated_since"] for _p, q in api.requests if "updated_since" in q} == {"2026-03-01T00:00:00+00:00"}


def test_the_run_reports_the_newest_updated_at_it_saw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    api = FakeDocumentsApi([make_document(updated_at=T0), make_document(updated_at=T0 + timedelta(hours=1))])
    use_api(monkeypatch, api)
    result = run(tmp_path / "out")
    assert "2026-03-01T13:00:00+00:00" in result.output


def next_mark(result: Result) -> str:
    """The one value the run says to pass as --updated-since next time."""
    values = [
        line.split(": ", 1)[1] for line in result.output.splitlines() if line.startswith("Next --updated-since: ")
    ]
    assert len(values) == 1, result.output
    return values[0]


def test_the_next_updated_since_overlaps_the_newest_updated_at_by_five_minutes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    # updated_at is the time the service's transaction started, so a row can commit after a later
    # one was listed: a caller that polls with the newest value as it stands would miss it
    use_api(monkeypatch, FakeDocumentsApi([make_document(updated_at=T0)]))
    result = run(tmp_path / "out")
    assert next_mark(result) == "2026-03-01T11:55:00+00:00"


def test_the_next_updated_since_never_passes_a_failed_document(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    bad = make_document(updated_at=T0)
    good = make_document(updated_at=T0 + timedelta(hours=3))
    use_api(monkeypatch, FakeDocumentsApi([bad, good]))
    pipeline.errors[bad["id"]] = ConversionError("docling-serve returned HTTP 504")
    out = tmp_path / "out"

    failed = run(out)

    assert failed.exit_code == 1
    assert next_mark(failed) == "2026-03-01T11:55:00+00:00"
    # following that advice retries the document that failed
    pipeline.errors.clear()
    retried = run(out, "--updated-since", next_mark(failed))
    assert retried.exit_code == 0, retried.output
    assert written(out) == {bad["id"], good["id"]}
    assert next_mark(retried) == "2026-03-01T14:55:00+00:00"


def test_a_failure_of_unknown_age_keeps_the_callers_updated_since(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    # a stored set the listings do not reach, and the API cannot say when its document changed
    stored = make_document(category="Other", document_type="tax_return", consent_on_file=True, updated_at=T0)
    api = FakeDocumentsApi([stored])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, stored)
    api.add(make_document(updated_at=T0 + timedelta(days=2)))
    api.detail_status[stored["id"]] = 500
    since = "2026-03-02T00:00:00+00:00"

    with_mark = run(out, "--updated-since", since)

    assert with_mark.exit_code == 1
    assert next_mark(with_mark) == since


def test_a_run_that_lists_nothing_keeps_the_callers_updated_since(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    use_api(monkeypatch, FakeDocumentsApi([make_document(updated_at=T0)]))
    result = run(tmp_path / "out", "--updated-since", "2026-04-01T00:00:00+00:00")
    assert result.exit_code == 0, result.output
    assert next_mark(result) == "2026-04-01T00:00:00+00:00"


@pytest.mark.parametrize(
    ("updated_since", "newest", "failed", "expected"),
    [
        (None, None, [], None),
        (None, T0, [None], None),
        (T0, T0 + timedelta(days=1), [None, T0 - timedelta(days=1)], T0 - timedelta(days=1, minutes=5)),
        (T0, None, [T0 - timedelta(days=9)], T0 - timedelta(days=9, minutes=5)),
        # the documents API may send a time without a zone, which is read as UTC
        (T0, T0.replace(tzinfo=None) + timedelta(days=1), [None], T0),
    ],
)
def test_the_next_updated_since_is_the_earliest_safe_time(
    updated_since: datetime | None,
    newest: datetime | None,
    failed: list[datetime | None],
    expected: datetime | None,
) -> None:
    report = SyncReport(updated_since=updated_since, newest_updated_at=newest, failed_updated_at=failed)
    assert report.next_updated_since == expected


def test_a_run_with_nothing_to_do_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    use_api(monkeypatch, FakeDocumentsApi())
    result = run(tmp_path / "out")
    assert result.exit_code == 0, result.output
    assert written(tmp_path / "out") == set()
    assert "Newest updated_at listed: none" in result.output
    assert next_mark(result) == "none (run without --updated-since)"


def test_a_partial_conversion_is_not_written_and_fails_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_document(updated_at=T0)
    use_api(monkeypatch, FakeDocumentsApi([doc]))
    pipeline.status = "partial_success"
    result = run(tmp_path / "out")
    assert result.exit_code == 1
    assert doc["id"] in result.output
    assert written(tmp_path / "out") == set()


def test_one_failing_document_does_not_stop_the_others(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    bad = make_document(updated_at=T0)
    good = make_document(updated_at=T0 + timedelta(minutes=1))
    use_api(monkeypatch, FakeDocumentsApi([bad, good]))
    pipeline.errors[bad["id"]] = ConversionError("docling-serve returned HTTP 503")
    out = tmp_path / "out"

    result = run(out)

    assert result.exit_code == 1
    assert written(out) == {good["id"]}
    assert bad["id"] in result.output
    assert "HTTP 503" in result.output
    assert list(scratch.iterdir()) == []


def test_a_file_that_changed_since_its_metadata_was_listed_is_not_chunked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_document(updated_at=T0, sha256="0" * 64)  # the listed hash is not the file's hash
    use_api(monkeypatch, FakeDocumentsApi([doc]))
    result = run(tmp_path / "out")
    assert result.exit_code == 1
    assert "changed" in result.output
    assert written(tmp_path / "out") == set()
    assert pipeline.converted == []


def test_a_document_without_a_listed_hash_gets_the_hash_of_the_downloaded_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_document(updated_at=T0, sha256=None)
    use_api(monkeypatch, FakeDocumentsApi([doc]))
    out = tmp_path / "out"
    assert run(out).exit_code == 0
    assert load(out, doc["id"])["sha256"] == make_document()["sha256"]


def test_a_document_deleted_after_it_was_listed_is_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    gone = make_document(updated_at=T0)
    kept = make_document(updated_at=T0 + timedelta(minutes=1))
    api = FakeDocumentsApi([gone, kept])

    def delete_gone(document_id: str) -> None:
        if document_id == gone["id"]:
            del api.documents[document_id]

    api.before_detail = delete_gone
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    result = run(out)
    assert result.exit_code == 0, result.output
    assert written(out) == {kept["id"]}


def test_a_document_with_a_missing_file_fails_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_document(updated_at=T0)
    api = FakeDocumentsApi([doc])
    api.file_status[doc["id"]] = 404
    use_api(monkeypatch, api)
    result = run(tmp_path / "out")
    assert result.exit_code == 1
    assert doc["id"] in result.output
    assert written(tmp_path / "out") == set()


# --- one bad document never stops the run ----------------------------------------------

PRIVATE_TEXT = "ZEBRA-PRIVATE-SENTENCE"


@pytest.mark.parametrize(
    "error",
    [
        IndexError(PRIVATE_TEXT),
        AttributeError(PRIVATE_TEXT),
        KeyError(PRIVATE_TEXT),
        RuntimeError(PRIVATE_TEXT),
        ValueError(PRIVATE_TEXT),
    ],
    ids=lambda error: type(error).__name__,
)
def test_an_unexpected_error_in_one_document_does_not_stop_later_withdrawals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    # a malformed tree raises errors of this kind from inside the converter's libraries, and their
    # messages can quote the document
    taxed = make_tax_return(consent_on_file=True, updated_at=T0 + timedelta(hours=1))
    api = FakeDocumentsApi([taxed])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, taxed)
    bad = api.add(make_document(updated_at=T0))
    api.set_consent(taxed["id"], False)
    pipeline.errors[bad["id"]] = error

    result = run(out)

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), repr(result.exception)  # reported, not a crash
    assert load(out, taxed["id"])["chunks"] == []
    assert f"{bad['id']}: unexpected {type(error).__name__}" in result.output
    assert "withdrawn 1" in result.output
    assert PRIVATE_TEXT not in result.output
    assert PRIVATE_TEXT not in caplog.text


def test_a_file_error_is_reported_without_the_file_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    doc = make_document(updated_at=T0)
    use_api(monkeypatch, FakeDocumentsApi([doc]))
    pipeline.errors[doc["id"]] = FileNotFoundError(2, "No such file or directory", f"/srv/{PRIVATE_TEXT}.pdf")

    result = run(tmp_path / "out")

    assert result.exit_code == 1
    assert f"{doc['id']}: file operation failed (FileNotFoundError: No such file or directory)" in result.output
    assert PRIVATE_TEXT not in result.output
    assert PRIVATE_TEXT not in caplog.text


def test_a_file_error_with_no_error_number_does_not_stop_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    # OSError takes whatever it is given: with two strings, its errno is a string
    bad = make_document(updated_at=T0)
    good = make_document(updated_at=T0 + timedelta(hours=1))
    use_api(monkeypatch, FakeDocumentsApi([bad, good]))
    pipeline.errors[bad["id"]] = OSError(PRIVATE_TEXT, PRIVATE_TEXT)
    out = tmp_path / "out"

    result = run(out)

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert f"{bad['id']}: file operation failed (OSError)" in result.output
    assert written(out) == {good["id"]}
    assert PRIVATE_TEXT not in result.output


def test_a_time_without_a_zone_among_zoned_ones_does_not_stop_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    taxed = make_tax_return(consent_on_file=True, updated_at=T0)
    api = FakeDocumentsApi([taxed])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, taxed)
    api.set_consent(taxed["id"], False)
    odd = api.add(make_document(updated_at=T0))
    odd["updated_at"] = "2026-03-01T13:00:00"  # read as UTC

    result = run(out)

    assert result.exit_code == 0, f"{result.output}{result.exception!r}"
    assert load(out, taxed["id"])["chunks"] == []
    assert odd["id"] in written(out)
    assert next_mark(result) == "2026-03-01T12:55:00+00:00"


# --- stored text of a document that could not be converted this time --------------------

ANOTHER_ENTITY = "22222222-2222-4222-8222-222222222222"


def chunked_then_failing(
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    out: Path,
    changes: dict[str, Any],
    **first: Any,
) -> tuple[FakeDocumentsApi, dict[str, Any], Result]:
    """Chunk a document, change its record, and run again with the conversion failing."""
    doc = make_document(updated_at=T0, is_confidential=False, **first)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    assert run(out).exit_code == 0
    assert load(out, doc["id"])["chunks"]
    doc.update(changes)
    pipeline.errors[doc["id"]] = ConversionError("synthetic conversion failure")
    return api, doc, run(out)


@pytest.mark.parametrize(
    "changes",
    [
        {"_content": b"a new upload", "sha256": hashlib.sha256(b"a new upload").hexdigest()},
        {"is_confidential": True},
        {"entity_id": ANOTHER_ENTITY},
    ],
    ids=["new-file", "now-confidential", "moved-entity"],
)
def test_a_failed_conversion_does_not_leave_text_under_labels_the_document_no_longer_has(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
    changes: dict[str, Any],
) -> None:
    out = tmp_path / "out"

    _api, doc, result = chunked_then_failing(monkeypatch, pipeline, out, changes)

    assert result.exit_code == 1
    assert "synthetic conversion failure; its stored text was out of date and was removed" in result.output
    data = load(out, doc["id"])
    assert data["chunks"] == []
    assert data["total_chunks"] == 0
    assert data["entity_id"] == doc["entity_id"]
    assert data["is_confidential"] is doc["is_confidential"]


@pytest.mark.parametrize("sha256_listed", [True, False], ids=["hash-listed", "no-hash-listed"])
def test_a_failed_conversion_keeps_the_text_of_the_same_file_and_applies_the_current_labels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
    sha256_listed: bool,
) -> None:
    out = tmp_path / "out"
    labels = {"category": "Tax Returns", "document_type": "tax_return", "consent_on_file": True}
    first = {} if sha256_listed else {"sha256": None}

    api, doc, result = chunked_then_failing(monkeypatch, pipeline, out, labels, **first)

    assert result.exit_code == 1
    assert "was removed" not in result.output
    data = load(out, doc["id"])
    assert data["chunks"]
    assert data["sha256"] == hashlib.sha256(doc["_content"]).hexdigest()
    for entry in (data, *data["chunks"]):
        assert {key: entry[key] for key in labels} == labels
    api.delete(doc["id"])
    run(out)
    assert load(out, doc["id"])["chunks"] == []  # deleting it now removes the text, as for any tax return


def test_a_replaced_file_with_no_listed_hash_does_not_keep_the_old_text_when_conversion_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    # only the download says the file is different
    out = tmp_path / "out"

    _api, doc, result = chunked_then_failing(
        monkeypatch,
        pipeline,
        out,
        {"_content": b"a new upload", "title": "New file title"},
        sha256=None,
    )

    assert result.exit_code == 1
    assert "its stored text was out of date and was removed" in result.output
    assert load(out, doc["id"])["chunks"] == []


def test_an_emptied_unsupported_document_with_no_listed_hash_still_states_its_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_document(updated_at=T0, is_confidential=False, sha256=None)
    use_api(monkeypatch, FakeDocumentsApi([doc]))
    out = tmp_path / "out"
    assert run(out).exit_code == 0
    doc["entity_id"] = ANOTHER_ENTITY
    pipeline.errors[doc["id"]] = UnsupportedDocumentError(NO_PAGES)

    assert run(out).exit_code == 0

    data = load(out, doc["id"])
    assert data["chunks"] == []
    assert data["sha256"] == hashlib.sha256(doc["_content"]).hexdigest()


def test_an_emptied_set_keeps_following_the_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    # the labels on a set with no text still say which entity may see that the document exists
    out = tmp_path / "out"
    _api, doc, _result = chunked_then_failing(monkeypatch, pipeline, out, {"entity_id": ANOTHER_ENTITY})
    third = "33333333-3333-4333-8333-333333333333"
    doc.update({"entity_id": third, "is_confidential": True, "title": "Renamed again"})

    result = run(out)

    assert result.exit_code == 1
    assert "was removed" not in result.output  # there was no text left to remove
    data = load(out, doc["id"])
    assert (data["entity_id"], data["is_confidential"], data["title"]) == (third, True, "Renamed again")
    assert data["chunks"] == []


def test_following_the_record_never_turns_a_withdrawn_set_into_a_consented_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    # a text-free set that said "consented" would be taken as up to date and never chunked again
    doc = make_tax_return(consent_on_file=True, updated_at=T0)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    api.set_consent(doc["id"], False)
    assert run(out).exit_code == 0
    api.set_consent(doc["id"], True)
    pipeline.errors[doc["id"]] = ConversionError("synthetic conversion failure")
    assert run(out).exit_code == 1
    assert stored_consent(out, doc["id"]) is False
    del pipeline.errors[doc["id"]]

    assert run(out, "--updated-since", "2026-04-01").exit_code == 0

    assert load(out, doc["id"])["chunks"]


@pytest.mark.parametrize("converts", [True, False], ids=["converts", "fails"])
def test_a_stored_set_that_cannot_be_read_does_not_stop_the_document_being_chunked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
    converts: bool,
) -> None:
    out = tmp_path / "out"
    doc = make_document(updated_at=T0, is_confidential=False)
    use_api(monkeypatch, FakeDocumentsApi([doc]))
    assert run(out).exit_code == 0
    read = chunk_set_module._read_json

    def unreadable(path: Path) -> object:
        if path.stem == doc["id"]:
            raise PermissionError(13, "synthetic")
        return read(path)

    monkeypatch.setattr(chunk_set_module, "_read_json", unreadable)
    doc["title"] = "Renamed"
    if not converts:
        pipeline.errors[doc["id"]] = ConversionError("synthetic conversion failure")

    result = run(out)

    monkeypatch.setattr(chunk_set_module, "_read_json", read)
    assert result.exit_code == (0 if converts else 1), result.output
    assert ("its stored chunk set could not be brought up to date" in result.output) is not converts
    assert load(out, doc["id"])["title"] == ("Renamed" if converts else "Synthetic Operating Agreement")


def test_a_stored_set_that_is_read_on_a_second_try_is_reported_by_what_was_done(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    out = tmp_path / "out"
    doc = make_document(updated_at=T0, is_confidential=False)
    use_api(monkeypatch, FakeDocumentsApi([doc]))
    assert run(out).exit_code == 0
    read = chunk_set_module._read_json
    faults = [PermissionError(13, "synthetic")]

    def unreadable_once(path: Path) -> object:
        if faults:
            raise faults.pop()
        return read(path)

    monkeypatch.setattr(chunk_set_module, "_read_json", unreadable_once)
    doc["is_confidential"] = True
    pipeline.errors[doc["id"]] = ConversionError("synthetic conversion failure")

    result = run(out)

    assert "its stored text was out of date and was removed" in result.output
    assert "could not be brought up to date" not in result.output


# --- documents that can never be chunked -----------------------------------------------

NO_PAGES = "the document has no pages"


def test_an_unsupported_document_is_listed_apart_and_does_not_fail_the_run_or_hold_the_mark(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    pageless = make_document(updated_at=T0, mime_type="text/plain")
    good = make_document(updated_at=T0 + timedelta(hours=3))
    use_api(monkeypatch, FakeDocumentsApi([pageless, good]))
    pipeline.errors[pageless["id"]] = UnsupportedDocumentError(NO_PAGES)
    out = tmp_path / "out"

    result = run(out)

    assert result.exit_code == 0, result.output
    assert written(out) == {good["id"]}
    assert f"Unsupported {pageless['id']}: {NO_PAGES}" in result.output
    assert "unsupported 1, failed 0" in result.output
    assert next_mark(result) == "2026-03-01T14:55:00+00:00"


def test_a_document_without_page_numbers_is_reported_unsupported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    pageless = make_document(updated_at=T0, mime_type="text/plain")
    use_api(monkeypatch, FakeDocumentsApi([pageless]))
    pipeline.pageless.add(pageless["id"])
    out = tmp_path / "out"

    result = run(out)

    assert result.exit_code == 0, result.output
    assert written(out) == set()
    assert f"Unsupported {pageless['id']}: " in result.output
    assert "has no page numbers" in result.output
    assert "unsupported 1, failed 0" in result.output


def chunked_then_unsupported(
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    out: Path,
    **changes: Any,
) -> tuple[FakeDocumentsApi, dict[str, Any], Result]:
    """Chunk a document, change it, and run again with the converter finding no pages."""
    doc = make_document(updated_at=T0, is_confidential=False)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    assert run(out).exit_code == 0
    assert load(out, doc["id"])["chunks"]
    doc.update(changes)
    pipeline.errors[doc["id"]] = UnsupportedDocumentError(NO_PAGES)
    return api, doc, run(out)


@pytest.mark.parametrize(
    "changes",
    [
        {"_content": b"a new upload", "sha256": hashlib.sha256(b"a new upload").hexdigest()},
        {"is_confidential": True},
        {"entity_id": "22222222-2222-4222-8222-222222222222"},
    ],
    ids=["new-file", "now-confidential", "moved-entity"],
)
def test_an_unsupported_document_does_not_keep_out_of_date_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
    changes: dict[str, Any],
) -> None:
    out = tmp_path / "out"

    _api, doc, result = chunked_then_unsupported(monkeypatch, pipeline, out, **changes)

    assert result.exit_code == 0, result.output
    data = load(out, doc["id"])
    assert data["chunks"] == []
    assert data["total_chunks"] == 0
    assert data["sha256"] == doc["sha256"]
    assert data["entity_id"] == doc["entity_id"]
    assert data["is_confidential"] is doc["is_confidential"]
    assert "stored text was out of date and was removed" in result.output


def test_an_unsupported_document_keeps_the_text_made_from_the_same_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    # a converter change or fault that loses page numbers must not erase text that is still right
    out = tmp_path / "out"

    _api, doc, result = chunked_then_unsupported(monkeypatch, pipeline, out, title="Renamed Synthetic Agreement")

    assert result.exit_code == 0, result.output
    assert load(out, doc["id"])["chunks"]
    assert "was removed" not in result.output


def test_text_kept_for_an_unsupported_document_takes_the_current_labels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    # the stored labels decide whether deleting the document later removes its text
    out = tmp_path / "out"
    labels = {"category": "Tax Returns", "document_type": "tax_return", "consent_on_file": True, "title": "Renamed"}

    api, doc, result = chunked_then_unsupported(monkeypatch, pipeline, out, **labels)

    assert result.exit_code == 0, result.output
    data = load(out, doc["id"])
    assert data["chunks"]  # the same file, so the text still describes it
    for entry in (data, *data["chunks"]):
        assert {key: entry[key] for key in labels} == labels
    pipeline.converted.clear()
    assert run(out, "--updated-since", "2026-04-01").exit_code == 0
    assert pipeline.converted == []  # consented and unchanged, so not converted on every run
    api.delete(doc["id"])
    assert run(out).exit_code == 0
    assert load(out, doc["id"])["chunks"] == []


def test_an_unsupported_tax_return_keeps_its_consent_and_is_not_converted_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    doc.update(_content=b"a new upload", sha256=hashlib.sha256(b"a new upload").hexdigest())
    pipeline.errors[doc["id"]] = UnsupportedDocumentError(NO_PAGES)

    assert run(out).exit_code == 0
    assert load(out, doc["id"])["chunks"] == []
    assert stored_consent(out, doc["id"]) is True
    pipeline.converted.clear()
    assert run(out, "--updated-since", "2026-04-01").exit_code == 0

    assert pipeline.converted == []


def test_consent_withdrawn_while_an_unsupported_tax_return_converts_is_applied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    pipeline.on_convert = lambda _path: api.set_consent(doc["id"], False)
    pipeline.errors[doc["id"]] = UnsupportedDocumentError(NO_PAGES)

    result = run(out)

    assert result.exit_code == 0, result.output
    assert "withdrawn 1" in result.output
    assert load(out, doc["id"])["chunks"] == []
    assert load(out, doc["id"])["consent_on_file"] is False


# --- consent: every Tax Returns document, every run --------------------------------------


def test_a_tax_return_with_consent_is_chunked_with_consent_on_every_chunk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0)
    use_api(monkeypatch, FakeDocumentsApi([doc]))
    out = tmp_path / "out"
    assert run(out).exit_code == 0
    data = load(out, doc["id"])
    assert data["consent_on_file"] is True
    assert data["total_chunks"] > 0
    assert all(entry["consent_on_file"] is True for entry in data["chunks"])


def test_a_tax_return_without_consent_is_never_downloaded_or_converted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=False, updated_at=T0)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    result = run(out)
    assert result.exit_code == 0, result.output
    assert api.file_requests() == []
    assert pipeline.converted == []
    assert written(out) == set()


@pytest.mark.parametrize(
    ("category", "document_type"),
    [("Other", "tax_return"), ("Tax Returns", "other"), ("Other", "tax_election")],
)
def test_a_document_labelled_as_a_tax_return_by_type_or_category_needs_consent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
    category: str,
    document_type: str,
) -> None:
    doc = make_document(category=category, document_type=document_type, consent_on_file=False, updated_at=T0)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    assert run(tmp_path / "out").exit_code == 0
    assert api.file_requests() == []
    assert written(tmp_path / "out") == set()


def test_consent_withdrawn_rewrites_the_chunk_set_without_text_even_when_not_updated_since(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0 - timedelta(days=30))
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    assert load(out, doc["id"])["total_chunks"] > 0

    # consent is withdrawn without the document counting as updated since the watermark
    api.set_consent(doc["id"], False)
    api.requests.clear()
    result = run(out, "--updated-since", SINCE)

    assert result.exit_code == 0, result.output
    data = load(out, doc["id"])
    assert data["consent_on_file"] is False
    assert data["chunks"] == []
    assert data["total_chunks"] == 0
    assert stored_consent(out, doc["id"]) is False
    assert api.file_requests() == []
    # the run asked for the Tax Returns category without the watermark
    sweep = [q for path, q in api.requests if path == "/api/v1/documents" and q.get("category") == "Tax Returns"]
    assert sweep
    assert all("updated_since" not in q for q in sweep)


def test_consent_withdrawn_for_a_document_that_is_in_the_updated_listing_too(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    api.set_consent(doc["id"], False)
    pipeline.converted.clear()

    assert run(out).exit_code == 0
    assert load(out, doc["id"])["chunks"] == []
    assert pipeline.converted == []


def test_a_consented_tax_return_that_is_unchanged_and_not_updated_is_left_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0 - timedelta(days=30))
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    before = (out / f"{doc['id']}.json").read_bytes()
    pipeline.converted.clear()
    api.requests.clear()

    assert run(out, "--updated-since", SINCE).exit_code == 0

    assert pipeline.converted == []
    assert api.file_requests() == []
    assert (out / f"{doc['id']}.json").read_bytes() == before


def test_a_consented_tax_return_in_the_updated_listing_is_chunked_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0)
    use_api(monkeypatch, FakeDocumentsApi([doc]))
    out = tmp_path / "out"
    write_consented_set(out, doc)
    pipeline.converted.clear()
    assert run(out, "--updated-since", SINCE).exit_code == 0
    assert pipeline.converted == [doc["id"]]


def test_newly_given_consent_is_chunked_even_when_not_updated_since(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0 - timedelta(days=30))
    use_api(monkeypatch, FakeDocumentsApi([doc]))
    out = tmp_path / "out"
    assert run(out, "--updated-since", SINCE).exit_code == 0
    assert stored_consent(out, doc["id"]) is True


def test_consent_withdrawn_between_the_listing_and_the_detail_check_stops_the_chunking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    pipeline.converted.clear()
    api.before_detail = lambda document_id: api.set_consent(document_id, False)

    assert run(out).exit_code == 0

    assert pipeline.converted == []
    assert load(out, doc["id"])["chunks"] == []


def test_consent_withdrawn_while_the_document_is_converting_is_not_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    # the next run converts it again, and consent is withdrawn during the conversion
    pipeline.on_convert = lambda _path: api.set_consent(doc["id"], False)

    result = run(out)

    assert result.exit_code == 0, result.output
    data = load(out, doc["id"])
    assert data["consent_on_file"] is False
    assert data["chunks"] == []


def test_consent_withdrawn_while_converting_a_first_chunk_set_leaves_no_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    pipeline.on_convert = lambda _path: api.set_consent(doc["id"], False)
    out = tmp_path / "out"
    assert run(out).exit_code == 0
    assert written(out) == set()


@pytest.mark.parametrize(
    "changes",
    [
        # a new upload under the same labels: only the time says so
        {"updated_at": (T0 + timedelta(hours=1)).isoformat()},
        # a label changed without the time moving
        {"is_confidential": True},
        {"entity_id": "22222222-2222-4222-8222-222222222222", "updated_at": (T0 + timedelta(hours=1)).isoformat()},
    ],
    ids=["updated_at", "label", "both"],
)
def test_a_record_that_changed_during_conversion_is_not_written_and_is_retried(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
    changes: dict[str, Any],
) -> None:
    doc = make_document(updated_at=T0, is_confidential=False)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    assert run(out).exit_code == 0
    before = (out / f"{doc['id']}.json").read_bytes()
    pipeline.on_convert = lambda _path: doc.update(changes)

    result = run(out)

    assert result.exit_code == 1
    assert f"{doc['id']}: the record changed while the file was converted" in result.output
    if {"is_confidential", "entity_id"} & changes.keys():
        data = load(out, doc["id"])  # the old text must not wait for the next run to leave the old labels
        assert data["chunks"] == []
        assert data["is_confidential"] is doc["is_confidential"]
        assert data["entity_id"] == doc["entity_id"]
    else:
        assert (out / f"{doc['id']}.json").read_bytes() == before  # nothing built from the old record
    pipeline.on_convert = None
    retried = run(out)
    assert retried.exit_code == 0, retried.output
    assert load(out, doc["id"])["is_confidential"] is doc["is_confidential"]
    assert load(out, doc["id"])["entity_id"] == doc["entity_id"]


def test_a_failed_withdrawal_write_fails_the_run_and_the_others_still_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    taxed = make_tax_return(consent_on_file=True, updated_at=T0 - timedelta(days=30))
    other = make_document(updated_at=T0)
    api = FakeDocumentsApi([taxed, other])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, taxed)
    api.set_consent(taxed["id"], False)

    def failing_write(*_args: object, **_kwargs: object) -> Path:
        msg = "disk full"
        raise OSError(msg)

    monkeypatch.setattr(chunk_set_module, "write_chunk_set", failing_write)
    result = run(out, "--updated-since", SINCE)

    assert result.exit_code == 1
    assert taxed["id"] in result.output
    assert "withdrawal" in result.output
    # the stored set still holds text, so the failure must be loud
    assert stored_consent(out, taxed["id"]) is True
    assert other["id"] in written(out)


def test_every_consent_withdrawal_is_on_disk_before_the_first_conversion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    # a conversion can take minutes, fail, or be where the job is killed
    withdrawn = make_tax_return(consent_on_file=True, updated_at=T0 + timedelta(hours=2))
    deleted = make_tax_return(consent_on_file=True, updated_at=T0 + timedelta(hours=3))
    api = FakeDocumentsApi([withdrawn, deleted])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, withdrawn)
    slow = api.add(make_document(updated_at=T0))  # earlier than both, so it comes first in order
    api.set_consent(withdrawn["id"], False)
    api.delete(deleted["id"])
    text_at_first_conversion: list[int] = []
    pipeline.on_convert = lambda _path: text_at_first_conversion.extend(
        len(load(out, doc["id"])["chunks"]) for doc in (withdrawn, deleted)
    )
    pipeline.errors[slow["id"]] = ConversionError("docling-serve returned HTTP 504")

    result = run(out)

    assert text_at_first_conversion == [0, 0], result.output
    # each document is reported once
    assert "Chunked 0, withdrawn 2, skipped 0, unchanged 0" in result.output
    assert "failed 1" in result.output


def test_consent_withdrawn_between_the_two_listings_is_applied_before_any_conversion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    taxed = make_tax_return(consent_on_file=True, updated_at=T0 + timedelta(hours=1))
    api = FakeDocumentsApi([taxed])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, taxed)
    api.add(make_document(updated_at=T0))
    real_list = api._list

    def withdraw_after_the_first_listing(query: dict[str, str]) -> httpx.Response:
        response = real_list(query)
        if "category" not in query:
            api.set_consent(taxed["id"], False)
        return response

    monkeypatch.setattr(api, "_list", withdraw_after_the_first_listing)
    text_at_first_conversion: list[int] = []
    pipeline.on_convert = lambda _path: text_at_first_conversion.append(len(load(out, taxed["id"])["chunks"]))

    result = run(out)

    assert result.exit_code == 0, result.output
    assert text_at_first_conversion == [0]


# --- deleted tax returns ------------------------------------------------------------------


def secret_text_gone(out: Path, document_id: str) -> None:
    data = load(out, document_id)
    assert data["chunks"] == []
    assert data["total_chunks"] == 0
    assert data["consent_on_file"] is False
    assert stored_consent(out, document_id) is False


def test_a_deleted_tax_return_loses_its_stored_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0 - timedelta(days=30))
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    assert load(out, doc["id"])["total_chunks"] > 0

    api.delete(doc["id"])
    api.requests.clear()
    pipeline.converted.clear()
    result = run(out, "--updated-since", SINCE)

    assert result.exit_code == 0, result.output
    secret_text_gone(out, doc["id"])
    assert load(out, doc["id"])["category"] == "Tax Returns"
    assert api.file_requests() == []
    assert pipeline.converted == []
    assert "withdrawn 1" in result.output


def test_a_deleted_tax_return_filed_under_another_category_loses_its_stored_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_document(category="Other", document_type="tax_return", consent_on_file=True, updated_at=T0)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    api.delete(doc["id"])

    assert run(out, "--updated-since", SINCE).exit_code == 0
    secret_text_gone(out, doc["id"])


def test_a_stored_tax_return_missing_from_the_category_listing_is_still_reconciled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_document(
        category="Other",
        document_type="tax_return",
        consent_on_file=True,
        updated_at=T0 - timedelta(days=30),
    )
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    api.set_consent(doc["id"], False)
    api.requests.clear()

    assert run(out, "--updated-since", SINCE).exit_code == 0

    secret_text_gone(out, doc["id"])
    assert f"/api/v1/documents/{doc['id']}" in api.paths()
    assert api.file_requests() == []


def test_a_stored_tax_return_that_still_exists_and_has_consent_is_left_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_document(
        category="Other",
        document_type="tax_return",
        consent_on_file=True,
        updated_at=T0 - timedelta(days=30),
    )
    use_api(monkeypatch, FakeDocumentsApi([doc]))
    out = tmp_path / "out"
    write_consented_set(out, doc)
    before = (out / f"{doc['id']}.json").read_bytes()
    pipeline.converted.clear()

    assert run(out, "--updated-since", SINCE).exit_code == 0

    assert (out / f"{doc['id']}.json").read_bytes() == before
    assert pipeline.converted == []


def test_the_stored_set_of_a_deleted_document_that_is_not_a_tax_return_is_left_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_document(updated_at=T0)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    assert run(out).exit_code == 0
    before = (out / f"{doc['id']}.json").read_bytes()
    api.delete(doc["id"])
    api.requests.clear()

    assert run(out, "--updated-since", SINCE).exit_code == 0

    assert (out / f"{doc['id']}.json").read_bytes() == before
    assert f"/api/v1/documents/{doc['id']}" not in api.paths()


def test_a_tax_return_deleted_after_it_was_listed_loses_its_stored_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    pipeline.converted.clear()
    api.before_detail = api.delete

    result = run(out)

    assert result.exit_code == 0, result.output
    secret_text_gone(out, doc["id"])
    assert pipeline.converted == []


def test_a_tax_return_deleted_while_it_converts_is_not_rewritten_with_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    pipeline.on_convert = lambda _path: api.delete(doc["id"])

    assert run(out).exit_code == 0

    secret_text_gone(out, doc["id"])


def test_a_tax_return_deleted_before_its_first_chunking_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0)
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    api.before_detail = api.delete
    out = tmp_path / "out"
    assert run(out).exit_code == 0
    assert written(out) == set()


def test_a_failed_write_for_a_deleted_tax_return_fails_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0 - timedelta(days=30))
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    api.delete(doc["id"])

    def failing_write(*_args: object, **_kwargs: object) -> Path:
        msg = "disk full"
        raise OSError(msg)

    monkeypatch.setattr(chunk_set_module, "write_chunk_set", failing_write)
    result = run(out, "--updated-since", SINCE)

    assert result.exit_code == 1
    assert doc["id"] in result.output
    assert stored_consent(out, doc["id"]) is True


def test_a_stored_set_that_cannot_be_read_fails_the_run_and_is_retried_not_blanked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_tax_return(consent_on_file=True, updated_at=T0 - timedelta(days=30))
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    api.delete(doc["id"])
    before = (out / f"{doc['id']}.json").read_bytes()

    real_read_text = Path.read_text

    def flaky_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == f"{doc['id']}.json":
            msg = "input/output error"
            raise OSError(msg)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    failed = run(out, "--updated-since", SINCE)

    assert failed.exit_code == 1
    assert doc["id"] in failed.output
    assert (out / f"{doc['id']}.json").read_bytes() == before

    monkeypatch.setattr(Path, "read_text", real_read_text)
    retried = run(out, "--updated-since", SINCE)

    assert retried.exit_code == 0, retried.output
    secret_text_gone(out, doc["id"])


def test_a_stored_tax_return_the_api_cannot_check_fails_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    doc = make_document(
        category="Other",
        document_type="tax_return",
        consent_on_file=True,
        updated_at=T0 - timedelta(days=30),
    )
    api = FakeDocumentsApi([doc])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, doc)
    api.detail_status[doc["id"]] = 500

    result = run(out, "--updated-since", SINCE)

    assert result.exit_code == 1
    assert doc["id"] in result.output
    assert "HTTP 500" in result.output
    assert stored_consent(out, doc["id"]) is True


# --- one bad record in a listing ------------------------------------------------------------


def test_one_invalid_record_in_a_listing_does_not_keep_withdrawn_or_deleted_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    withdrawn = make_tax_return(consent_on_file=True, updated_at=T0)
    deleted = make_tax_return(consent_on_file=True, updated_at=T0)
    garbled = make_tax_return(consent_on_file=True, updated_at=T0)
    api = FakeDocumentsApi([withdrawn, deleted, garbled])
    use_api(monkeypatch, api)
    out = tmp_path / "out"
    write_consented_set(out, withdrawn)
    api.set_consent(withdrawn["id"], False)
    api.delete(deleted["id"])
    garbled["consent_on_file"] = "false"  # not a boolean, so the client rejects the record
    api.add(make_document(updated_at=T0))
    pipeline.converted.clear()

    result = run(out)

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert "failed validation" in result.output
    assert "withdrawn 2, failed 1" in result.output.replace("\n", " ")
    assert load(out, withdrawn["id"])["chunks"] == []
    assert load(out, deleted["id"])["chunks"] == []
    assert load(out, garbled["id"])["chunks"]  # its own record cannot be read, so it is only reported
    assert pipeline.converted == []


# --- one run at a time ----------------------------------------------------------------------


def test_a_run_is_refused_while_another_is_using_the_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    api = FakeDocumentsApi([make_document(updated_at=T0)])
    use_api(monkeypatch, api)
    out = tmp_path / "out"

    with chunk_directory_lock(out):
        result = run(out)

    assert result.exit_code == 1
    assert "another chunk run is using" in result.output
    assert "Traceback" not in result.output
    assert api.requests == []
    assert written(out) == set()


def test_the_directory_stays_locked_for_the_whole_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    use_api(monkeypatch, FakeDocumentsApi([make_document(updated_at=T0), make_document(updated_at=T0)]))
    out = tmp_path / "out"
    refused: list[bool] = []

    def second_run(_path: Path) -> None:
        try:
            with chunk_directory_lock(out):
                refused.append(False)
        except ChunkDirectoryBusyError:
            refused.append(True)

    pipeline.on_convert = second_run

    assert run(out).exit_code == 0

    assert refused == [True, True]
    with chunk_directory_lock(out):  # released when the run ended
        pass


def test_an_unusable_chunk_directory_fails_the_run_without_a_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    use_api(monkeypatch, FakeDocumentsApi([make_document(updated_at=T0)]))
    (tmp_path / "file").write_text("not a directory", encoding="utf-8")

    result = run(tmp_path / "file" / "out")

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert "cannot use the chunk directory" in result.output
    assert pipeline.converted == []


def test_a_client_that_cannot_be_set_up_is_not_blamed_on_the_chunk_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    use_api(monkeypatch, FakeDocumentsApi([make_document(updated_at=T0)]))

    def missing_trust_store(**_kwargs: object) -> httpx.BaseTransport:
        # what a wrong SSL_CERT_FILE does while the client is being built
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(httpx, "HTTPTransport", missing_trust_store)

    result = run(tmp_path / "out")

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert "cannot set up the documents API client" in result.output
    assert "chunk directory" not in result.output


# --- configuration, options and API errors ---------------------------------------------


def test_missing_settings_fail_without_a_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
) -> None:
    monkeypatch.delenv("DATA_INGESTOR_LLC_MANAGER_URL", raising=False)
    monkeypatch.delenv("DATA_INGESTOR_LLC_MANAGER_API_KEY", raising=False)
    result = run(tmp_path / "out")
    assert result.exit_code == 1
    assert "LLC_MANAGER_URL" in result.output
    assert "Traceback" not in result.output
    assert not (tmp_path / "out").exists()


def test_a_rejected_key_fails_the_run_before_anything_is_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    api = FakeDocumentsApi([make_document(updated_at=T0)], api_key="a-different-key")
    use_api(monkeypatch, api)
    result = run(tmp_path / "out")
    assert result.exit_code == 1
    assert "API key" in result.output
    assert API_KEY not in result.output
    assert "secret-detail" not in result.output
    assert not (tmp_path / "out").exists()


def test_the_key_file_setting_is_used(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    scratch: Path,
) -> None:
    key_file = tmp_path / "key"
    key_file.write_text(API_KEY + "\n", encoding="utf-8")
    doc = make_document(updated_at=T0)
    use_api(monkeypatch, FakeDocumentsApi([doc]))
    monkeypatch.delenv("DATA_INGESTOR_LLC_MANAGER_API_KEY")
    monkeypatch.setenv("DATA_INGESTOR_LLC_MANAGER_API_KEY_FILE", str(key_file))
    out = tmp_path / "out"
    assert run(out).exit_code == 0
    assert written(out) == {doc["id"]}


@pytest.mark.parametrize(
    "extra",
    [
        ["SAMPLE_FILE"],
        ["--document-id", "0b1c2d3e-4f50-4a61-8b72-93a4b5c6d7e8"],
        ["--entity-id", "11111111-1111-4111-8111-111111111111"],
        ["--category", "Synthetic"],
        ["--document-type", "will"],
        ["--title", "Made Up"],
        ["--document-date", "2024-01-31"],
        ["--trace-id", "0b1c2d3e-4f50-4a61-8b72-93a4b5c6d7e8"],
        ["--not-confidential"],
        ["--confidential"],
    ],
)
def test_single_file_options_are_refused_with_from_llc_manager(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    extra: list[str],
) -> None:
    sample = tmp_path / "sample.pdf"
    sample.write_bytes(b"%PDF-1.4 synthetic")
    api = FakeDocumentsApi([make_document(updated_at=T0)])
    use_api(monkeypatch, api)
    result = run(tmp_path / "out", *[str(sample) if arg == "SAMPLE_FILE" else arg for arg in extra])
    assert result.exit_code == 2
    assert "--from-llc-manager" in result.output
    assert api.requests == []


@pytest.mark.parametrize("value", ["yesterday", "2026-13-01", "2026-03-01T25:00:00", ""])
def test_a_bad_updated_since_is_a_usage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pipeline: Pipeline,
    value: str,
) -> None:
    api = FakeDocumentsApi()
    use_api(monkeypatch, api)
    result = run(tmp_path / "out", "--updated-since", value)
    assert result.exit_code == 2
    assert "updated-since" in result.output
    assert api.requests == []


def test_updated_since_needs_from_llc_manager(tmp_path: Path, pipeline: Pipeline) -> None:
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-1.4 synthetic")
    result = CliRunner().invoke(
        cli,
        [
            "chunk",
            str(source),
            "--document-id",
            "0b1c2d3e-4f50-4a61-8b72-93a4b5c6d7e8",
            "--entity-id",
            "11111111-1111-4111-8111-111111111111",
            "--updated-since",
            SINCE,
        ],
    )
    assert result.exit_code == 2
    assert "--from-llc-manager" in result.output


def test_without_the_flag_a_file_is_still_required(pipeline: Pipeline) -> None:
    result = CliRunner().invoke(cli, ["chunk"])
    assert result.exit_code == 2
    assert "FILE_PATH" in result.output


def test_without_the_flag_the_document_id_is_still_required(tmp_path: Path, pipeline: Pipeline) -> None:
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-1.4 synthetic")
    result = CliRunner().invoke(
        cli,
        ["chunk", str(source), "--entity-id", "11111111-1111-4111-8111-111111111111"],
    )
    assert result.exit_code == 2
    assert "document-id" in result.output
