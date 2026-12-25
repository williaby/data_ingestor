"""Tests for the docling-serve client and the Docling JSON mapper."""

import gzip
import logging
import traceback
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from data_ingestor.conversion import DOCLING_JSON_KEY, DoclingServeClient, docling_client, docling_json_to_document
from data_ingestor.core.config import Settings
from data_ingestor.core.exceptions import ConversionError
from data_ingestor.core.models import DocumentFormat, ElementType, ProcessingStatus
from data_ingestor.export.exporter import DocumentExporter
from tests.docling_fixtures import (
    BROKEN_REFS,
    build_branch_docling_json,
    build_broken_ref_docling_json,
    build_sample_docling_json,
)

pytestmark = pytest.mark.unit

LEAK_MARKER = "SECRET-DOCUMENT-TEXT"


@pytest.fixture
def pdf_file(tmp_path: Path) -> Path:
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"%PDF-1.4 synthetic")
    return path


def _client(handler: httpx.MockTransport, api_key: str | None = None) -> DoclingServeClient:
    return DoclingServeClient(base_url="http://docling.test", api_key=api_key, transport=handler)


SUBMIT_PATH = "/v1/convert/file/async"
POLL_PATH = "/v1/status/poll/task-1"
RESULT_PATH = "/v1/result/task-1"


def _served(
    result: httpx.Response,
    polls: tuple[str | httpx.Response | Exception, ...] = ("success",),
    requests: list[httpx.Request] | None = None,
) -> httpx.MockTransport:
    """docling-serve's asynchronous API: take the upload, answer each poll in turn, then give the result."""
    answers = iter(polls)

    def handler(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        if request.url.path == SUBMIT_PATH:
            return httpx.Response(200, json={"task_id": "task-1", "task_status": "pending"})
        if request.url.path == RESULT_PATH:
            return result
        assert request.url.path == POLL_PATH
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, str):
            return httpx.Response(200, json={"task_id": "task-1", "task_status": answer})
        return answer

    return httpx.MockTransport(handler)


def _document_response(status: str = "success") -> httpx.Response:
    return httpx.Response(200, json={"status": status, "document": {"json_content": build_sample_docling_json()}})


def _ok_transport(status: str = "success") -> httpx.MockTransport:
    return _served(_document_response(status), polls=(status,) * 4)


class _Clock:
    """Stands in for the time module: sleeping moves the clock and returns at once."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(docling_client, "time", fake)
    return fake


def test_convert_posts_multipart_and_returns_json(pdf_file: Path) -> None:
    requests: list[httpx.Request] = []

    result = _client(_served(_document_response(), requests=requests), api_key="test-key").convert(pdf_file)

    assert [(r.method, r.url.path) for r in requests] == [
        ("POST", SUBMIT_PATH),
        ("GET", POLL_PATH),
        ("GET", RESULT_PATH),
    ]
    assert all(r.headers.get("x-api-key") == "test-key" for r in requests)
    assert requests[0].headers["content-type"].startswith("multipart/form-data")
    body = requests[0].content
    assert b'name="files"; filename="sample.pdf"' in body
    assert b"%PDF-1.4 synthetic" in body
    for field, value in (
        ("to_formats", "json"),
        ("do_ocr", "true"),
        ("abort_on_error", "false"),
        ("image_export_mode", "placeholder"),
    ):
        assert f'name="{field}"\r\n\r\n{value}\r\n'.encode() in body
    assert result.status == "success"
    assert result.filename == "sample.pdf"
    assert result.docling_json["name"] == "synthetic-sample"


def test_reply_that_trickles_past_the_deadline_is_given_up(pdf_file: Path, clock: _Clock) -> None:
    """A network timeout restarts with every piece that arrives, so it cannot bound the whole reply."""
    body = _document_response().content

    class Trickle(httpx.SyncByteStream):
        def __iter__(self):
            for start in range(0, len(body), len(body) // 5 + 1):
                clock.now += 100.0
                yield body[start : start + len(body) // 5 + 1]

    transport = _served(httpx.Response(200, stream=Trickle()))

    with pytest.raises(ConversionError, match="did not finish converting"):
        _client(transport).convert(pdf_file)


def test_upload_that_drains_past_the_deadline_is_given_up(pdf_file: Path, clock: _Clock) -> None:
    class SlowDrain(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            assert int(request.headers["content-length"]) > 0  # the file is still sized, not sent chunked
            for _ in request.stream:
                clock.now += 100.0
            return httpx.Response(200, json={"task_id": "task-1", "task_status": "pending"})

    client = DoclingServeClient(base_url="http://docling.test", transport=SlowDrain())

    with pytest.raises(ConversionError, match=r"request failed.*TimeoutError"):
        client.convert(pdf_file)


def test_upload_reply_that_trickles_past_the_deadline_is_given_up(pdf_file: Path, clock: _Clock) -> None:
    class Trickle(httpx.SyncByteStream):
        def __iter__(self):
            for piece in (b'{"task_id": "task-1",', b' "task_status": "pending"}'):
                clock.now += 1000.0
                yield piece

    transport = httpx.MockTransport(lambda _request: httpx.Response(200, stream=Trickle()))

    with pytest.raises(ConversionError, match=r"request failed.*ReadTimeout"):
        _client(transport).convert(pdf_file)


def test_compressed_result_is_read(pdf_file: Path) -> None:
    compressed = gzip.compress(_document_response().content)

    class Compressed(httpx.SyncByteStream):
        def __iter__(self):
            yield compressed

    result = httpx.Response(200, headers={"content-encoding": "gzip"}, stream=Compressed())

    assert _client(_served(result)).convert(pdf_file).status == "success"


def test_slow_conversion_is_polled_at_a_pace_and_uploaded_once(pdf_file: Path, clock: _Clock) -> None:
    requests: list[httpx.Request] = []
    transport = _served(_document_response(), polls=("pending", "started", "success"), requests=requests)

    assert _client(transport).convert(pdf_file).status == "success"

    assert [r.url.path for r in requests] == [SUBMIT_PATH, POLL_PATH, POLL_PATH, POLL_PATH, RESULT_PATH]
    assert float(requests[1].url.params["wait"]) > 0
    assert clock.slept == [1.0, 1.0]  # this server ignores "wait", so the client must not spin


@pytest.mark.parametrize("status", ["failure", "skipped", LEAK_MARKER, "x" * 500])
def test_task_that_does_not_succeed_is_an_error(pdf_file: Path, status: str) -> None:
    requests: list[httpx.Request] = []
    client = _client(_served(_document_response(), polls=(status,), requests=requests))

    with pytest.raises(ConversionError, match="did not produce a document") as excinfo:
        client.convert(pdf_file)

    assert LEAK_MARKER not in str(excinfo.value)
    assert len(str(excinfo.value)) < 200
    assert requests[-1].url.path == POLL_PATH  # no result is asked for


def test_task_the_server_no_longer_knows_is_an_error(pdf_file: Path) -> None:
    client = _client(_served(_document_response(), polls=(httpx.Response(404, json={"detail": LEAK_MARKER}),)))
    with pytest.raises(ConversionError, match="HTTP 404"):
        client.convert(pdf_file)


def test_conversion_that_outlasts_the_timeout_is_an_error(pdf_file: Path, clock: _Clock) -> None:
    requests: list[httpx.Request] = []
    client = DoclingServeClient(
        base_url="http://docling.test",
        timeout=5.0,
        transport=_served(_document_response(), polls=("started",) * 100, requests=requests),
    )

    with pytest.raises(ConversionError, match="did not finish converting sample.pdf within 5 seconds"):
        client.convert(pdf_file)

    assert clock.now == 5.0
    assert [r.method for r in requests].count("POST") == 1
    assert len(requests) == 6


@pytest.mark.parametrize(
    "failure",
    [httpx.ReadError("reset"), httpx.Response(502), httpx.Response(503), httpx.Response(504)],
    ids=["reset", "502", "503", "504"],
)
def test_transient_poll_failures_do_not_lose_the_conversion(
    pdf_file: Path,
    clock: _Clock,
    failure: httpx.Response | Exception,
) -> None:
    requests: list[httpx.Request] = []
    transport = _served(_document_response(), polls=(failure, failure, "success"), requests=requests)

    assert _client(transport).convert(pdf_file).status == "success"
    assert [r.method for r in requests].count("POST") == 1


@pytest.mark.parametrize(
    ("failure", "match"),
    [
        (httpx.ReadError("reset"), "request failed"),
        (httpx.DecodingError("bad gzip"), "request failed"),
        (httpx.TooManyRedirects("loop"), "request failed"),
        (httpx.Response(503), "HTTP 503"),
    ],
    ids=["reset", "undecodable", "redirects", "503"],
)
def test_persistent_poll_failures_are_an_error(
    pdf_file: Path,
    clock: _Clock,
    failure: httpx.Response | Exception,
    match: str,
) -> None:
    client = _client(_served(_document_response(), polls=(failure,) * 3))
    with pytest.raises(ConversionError, match=match):
        client.convert(pdf_file)


@pytest.mark.parametrize("task_id", [None, 7, "", "../../version", "a" * 200, "task 1"])
def test_unusable_task_id_is_an_error(pdf_file: Path, task_id: object) -> None:
    client = _client(httpx.MockTransport(lambda _r: httpx.Response(200, json={"task_id": task_id})))
    with pytest.raises(ConversionError, match="usable task ID"):
        client.convert(pdf_file)


@pytest.mark.parametrize(
    "response",
    [httpx.Response(500, text=LEAK_MARKER), httpx.Response(200, text=LEAK_MARKER), httpx.Response(200, json=[1])],
    ids=["http-error", "not-json", "not-an-object"],
)
def test_refused_upload_is_an_error_without_leaking_response(pdf_file: Path, response: httpx.Response) -> None:
    client = _client(httpx.MockTransport(lambda _r: response))
    with pytest.raises(ConversionError) as excinfo:
        client.convert(pdf_file)
    assert LEAK_MARKER not in str(excinfo.value)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text=LEAK_MARKER),
        httpx.Response(202, json={"status": "success", "note": LEAK_MARKER}),
        httpx.Response(200, text=LEAK_MARKER),
        httpx.Response(200, json=[LEAK_MARKER]),
        httpx.Response(200, json=LEAK_MARKER),
        httpx.Response(200, json={"status": "success", "document": LEAK_MARKER}),
        httpx.Response(200, json={"status": "success", "document": [LEAK_MARKER]}),
        httpx.Response(200, json={"status": LEAK_MARKER, "document": {}}),
        httpx.Response(200, json={"status": "failure", "document": {"json_content": LEAK_MARKER}}),
        httpx.Response(200, json={"status": "success", "document": {"json_content": {}}}),
        httpx.Response(200, json={"status": "success", "document": {"json_content": LEAK_MARKER}}),
    ],
)
def test_convert_raises_conversion_error_without_leaking_response(pdf_file: Path, response: httpx.Response) -> None:
    client = _client(_served(response))
    with pytest.raises(ConversionError) as excinfo:
        client.convert(pdf_file)
    assert LEAK_MARKER not in str(excinfo.value)
    assert LEAK_MARKER.lower() not in str(excinfo.value).lower()


def test_convert_bounds_the_echoed_service_status(pdf_file: Path) -> None:
    long_status = "x" * 500 + "\nINJECTED"
    client = _client(_served(httpx.Response(200, json={"status": long_status})))
    with pytest.raises(ConversionError) as excinfo:
        client.convert(pdf_file)
    assert "INJECTED" not in str(excinfo.value)
    assert len(str(excinfo.value)) < 200


def test_convert_wraps_transport_errors(pdf_file: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = _client(httpx.MockTransport(handler))
    with pytest.raises(ConversionError, match="request failed"):
        client.convert(pdf_file)


def test_convert_reports_unreadable_file_as_local_error(tmp_path: Path) -> None:
    client = _client(_ok_transport())
    with pytest.raises(ConversionError, match="cannot read"):
        client.convert(tmp_path / "missing.pdf")


def test_convert_rejects_oversized_upload(pdf_file: Path) -> None:
    client = DoclingServeClient(base_url="http://docling.test", transport=_ok_transport(), max_upload_bytes=4)
    with pytest.raises(ConversionError, match="upload limit"):
        client.convert(pdf_file)


def test_partial_success_is_returned_and_logged(pdf_file: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="data_ingestor.conversion.docling_client"):
        result = _client(_ok_transport("partial_success")).convert(pdf_file)
    assert result.status == "partial_success"
    assert "partial success" in caplog.text


def test_context_manager_closes_the_client(pdf_file: Path) -> None:
    with _client(_ok_transport()) as client:
        assert client.convert(pdf_file).status == "success"
    with pytest.raises(RuntimeError):
        client.convert(pdf_file)


@pytest.mark.parametrize("base_url", ["ftp://docling.test", "docling.test", "http://", ""])
def test_client_rejects_non_http_base_urls(base_url: str) -> None:
    with pytest.raises(ValueError, match="base URL"):
        DoclingServeClient(base_url=base_url)


def test_client_warns_when_api_key_travels_over_plain_http(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="data_ingestor.conversion.docling_client"):
        DoclingServeClient(base_url="http://docling.test", api_key="k").close()
        DoclingServeClient(base_url="http://localhost:5001", api_key="k").close()
        DoclingServeClient(base_url="https://docling.test", api_key="k").close()
    assert caplog.text.count("plain http") == 1


def test_from_settings_unwraps_the_secret_key(pdf_file: Path) -> None:
    requests: list[httpx.Request] = []
    settings = Settings(
        docling_serve_url="http://docling.test",
        docling_serve_api_key=SecretStr("from-settings"),
        docling_serve_timeout=12.5,
    )
    transport = _served(_document_response(), requests=requests)
    with DoclingServeClient.from_settings(settings, transport=transport) as client:
        client.convert(pdf_file)
    assert {(r.headers.get("x-api-key"), r.url.host) for r in requests} == {("from-settings", "docling.test")}


def test_mapper_keeps_pages_headings_and_tables() -> None:
    document = docling_json_to_document(build_sample_docling_json(), document_id="doc-1", filename="sample.pdf")

    assert document.document_id == "doc-1"
    assert DOCLING_JSON_KEY in document.metadata
    types = [element.element_type for element in document.elements]
    assert ElementType.TITLE in types
    assert ElementType.TABLE in types
    assert all(element.metadata.page_number in {1, 2, 3} for element in document.elements)

    table = next(e for e in document.elements if e.element_type == ElementType.TABLE)
    assert table.metadata.page_number == 2
    assert "Widgets" in table.content
    assert table.metadata.text_as_html is not None

    finding = next(e for e in document.elements if e.content.startswith("finding0"))
    assert finding.metadata.extra["section_title"] == "Findings"


def test_mapper_names_a_document_schema_newer_than_docling_core_reads() -> None:
    newer = {**build_sample_docling_json(), "version": "1.99.0"}
    with pytest.raises(ConversionError, match=r"schema 1\.99\.0, newer than the .* upgrade docling-core"):
        docling_json_to_document(newer, document_id="doc-1")


@pytest.mark.parametrize("version", ["2.0.0-" + LEAK_MARKER, LEAK_MARKER, 199, None])
def test_mapper_does_not_echo_a_version_that_is_not_a_version(version: object) -> None:
    tree = {**build_sample_docling_json(), "version": version}
    with pytest.raises(ConversionError, match="not a valid Docling document") as excinfo:
        docling_json_to_document(tree, document_id="doc-1")
    assert LEAK_MARKER not in "".join(traceback.format_exception(excinfo.value))


def test_mapper_rejects_invalid_json() -> None:
    with pytest.raises(ConversionError):
        docling_json_to_document({"not": "docling"}, document_id="doc-1")


@pytest.mark.parametrize("where", sorted(BROKEN_REFS))
def test_mapper_reports_a_malformed_tree_without_document_text(where: str) -> None:
    with pytest.raises(ConversionError, match="not a valid Docling document") as excinfo:
        docling_json_to_document(build_broken_ref_docling_json(where), document_id="doc-1")
    assert LEAK_MARKER not in "".join(traceback.format_exception(excinfo.value))


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("a.pdf", DocumentFormat.PDF),
        ("A.DOCX", DocumentFormat.DOCX),
        ("page.html", DocumentFormat.HTML),
        ("page.htm", DocumentFormat.HTML),
        ("notes.xyz", DocumentFormat.UNKNOWN),
        (None, DocumentFormat.UNKNOWN),
    ],
)
def test_mapper_derives_format_from_filename(filename: str | None, expected: DocumentFormat) -> None:
    document = docling_json_to_document(build_sample_docling_json(), document_id="d", filename=filename)
    assert document.format == expected


def test_mapper_explicit_format_wins() -> None:
    document = docling_json_to_document(
        build_sample_docling_json(),
        document_id="d",
        filename="a.pdf",
        document_format=DocumentFormat.DOCX,
    )
    assert document.format == DocumentFormat.DOCX


def test_mapper_marks_partial_conversion_for_review() -> None:
    complete = docling_json_to_document(build_sample_docling_json(), document_id="d")
    partial = docling_json_to_document(
        build_sample_docling_json(),
        document_id="d",
        conversion_status="partial_success",
    )
    assert complete.status == ProcessingStatus.COMPLETED
    assert complete.metadata["conversion_status"] == "success"
    assert partial.status == ProcessingStatus.REQUIRES_REVIEW
    assert partial.metadata["conversion_status"] == "partial_success"


def test_mapper_classifies_items_and_skips_pictures_and_blank_text() -> None:
    document = docling_json_to_document(build_branch_docling_json(), document_id="d", filename="b.pdf")
    by_type = {e.element_type: e for e in document.elements}

    assert by_type[ElementType.LIST_ITEM].content == "first bullet"
    assert by_type[ElementType.CODE_SNIPPET].content == "print('hi')"
    assert by_type[ElementType.FORMULA].content == "E = mc^2"
    contents = [e.content for e in document.elements]
    assert all(content.strip() for content in contents)
    assert len(document.elements) == 6  # title, header, list item, code, formula, paragraph


def test_mapper_category_depth_is_the_heading_level() -> None:
    document = docling_json_to_document(build_branch_docling_json(), document_id="d")
    depths = {e.content: e.metadata.category_depth for e in document.elements}
    assert depths["Branch Title"] == 0
    assert depths["Section"] == 3  # the header's own level, not its depth in the tree (1)
    assert depths["print('hi')"] == 2  # non-headings keep their depth in the tree


def test_mapper_normalizes_bottom_left_boxes_to_top_left() -> None:
    document = docling_json_to_document(build_branch_docling_json(), document_id="d")
    flipped = next(e for e in document.elements if e.content == "bottom left paragraph")
    plain = next(e for e in document.elements if e.content == "first bullet")
    # Bottom-left (t=700, b=680) on a 792pt page becomes top-left (t=92, b=112)
    assert flipped.metadata.coordinates == (10.0, 92.0, 200.0, 112.0)
    assert plain.metadata.coordinates == (10.0, 20.0, 200.0, 40.0)


def test_exporters_do_not_write_the_docling_tree() -> None:
    document = docling_json_to_document(
        build_sample_docling_json(),
        document_id="d",
        extra_metadata={"entity_id": "e1"},
    )
    exporter = DocumentExporter()

    as_json = exporter.to_json(document)
    markdown = exporter.to_markdown(document)

    assert DOCLING_JSON_KEY not in as_json["metadata"]
    assert as_json["metadata"]["entity_id"] == "e1"
    assert DOCLING_JSON_KEY not in markdown
    assert "synthetic-sample" not in markdown  # the tree's document name is not in the front matter
    assert DOCLING_JSON_KEY in document.metadata  # the carrier itself is untouched
