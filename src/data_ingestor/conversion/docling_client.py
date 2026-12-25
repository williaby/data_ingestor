"""Client for the docling-serve conversion API.

The conversion call sits behind the ``DocumentConverter`` protocol so another
service can take it over later without touching callers.
"""

import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, BinaryIO, Protocol, Self, cast

import httpx

from data_ingestor.core.config import Settings
from data_ingestor.core.exceptions import ConversionError

logger = logging.getLogger(__name__)

SUBMIT_PATH = "/v1/convert/file/async"
POLL_PATH = "/v1/status/poll/{task_id}"
RESULT_PATH = "/v1/result/{task_id}"
DEFAULT_MAX_UPLOAD_BYTES = 100 * 1024 * 1024
_OK_STATUSES = frozenset({"success", "partial_success"})
_MAX_STATUS_CHARS = 32
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_CONNECT_RETRIES = 2  # connection-establishment retries only; the upload is never sent a second time
_PENDING_STATUSES = frozenset({"pending", "started"})
_TASK_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")  # the server's ID goes into a URL path
_LONG_POLL_SECONDS = 10.0  # how long the server is asked to hold a status request
_MIN_POLL_INTERVAL = 1.0  # docling-serve's local engine answers at once whatever "wait" says
_MAX_GET_ATTEMPTS = 3  # status and result reads are safe to repeat; the upload is not
_RETRYABLE_CODES = frozenset({502, 503, 504})
_FORM_FIELDS = {
    "to_formats": "json",
    "do_ocr": "true",
    "abort_on_error": "false",
    "image_export_mode": "placeholder",  # keep embedded page images out of the JSON tree
}


@dataclass(frozen=True)
class ConversionResult:
    """Structured output of a conversion: the Docling JSON tree plus service status."""

    docling_json: dict[str, Any]
    status: str
    filename: str


class DocumentConverter(Protocol):
    """Anything that can turn a file into a Docling JSON document."""

    def convert(self, path: Path) -> ConversionResult:
        """Convert the file at ``path``."""

    def close(self) -> None:
        """Release any resources held by the converter."""


def _safe_status(value: object) -> str:
    """Return a remote status value that is safe to echo in an error message."""
    if not isinstance(value, str) or not value:
        return "missing"
    return re.sub(r"[^A-Za-z0-9_]", "?", value)[:_MAX_STATUS_CHARS]


class _DeadlineReader:
    """The file being uploaded, which refuses to be read on once the deadline has passed.

    The write timeout restarts with every piece sent, so a server draining slowly could hold an upload open.
    """

    def __init__(self, handle: BinaryIO, deadline: float) -> None:
        self._handle = handle
        self._deadline = deadline

    def read(self, size: int = -1) -> bytes:
        if time.monotonic() > self._deadline:
            msg = "the upload was still being sent at the deadline"
            raise TimeoutError(msg)
        return self._handle.read(size)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._handle, name)  # httpx sizes and rewinds the file


class DoclingServeClient:
    """Converts a file with docling-serve's asynchronous API and returns the JSON document.

    The synchronous endpoint gives up after the server's own limit (120 s by default) while it keeps
    working on the file, so a long scan could never be converted through it.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        timeout: float = 300.0,
        transport: httpx.BaseTransport | None = None,
        max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
    ) -> None:
        """Initialize the client.

        Args:
            base_url: docling-serve base URL (http or https), taken from configuration
            api_key: Optional key sent as X-Api-Key when the service requires one
            timeout: Seconds one conversion may take, from upload to result
            transport: Optional transport override, used by tests
            max_upload_bytes: Largest file this client will upload

        Raises:
            ValueError: If ``base_url`` is not an http(s) URL with a host
        """
        try:
            url = httpx.URL(base_url)
        except httpx.InvalidURL as exc:
            msg = "docling-serve base URL is not a valid URL"
            raise ValueError(msg) from exc
        if url.scheme not in {"http", "https"} or not url.host:
            msg = "docling-serve base URL must be an http or https URL with a host"
            raise ValueError(msg)
        if api_key and url.scheme == "http" and url.host not in _LOOPBACK_HOSTS:
            logger.warning("docling-serve API key and documents are sent over plain http; use https")

        self._max_upload_bytes = max_upload_bytes
        self._timeout = timeout
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"X-Api-Key": api_key} if api_key else {},
            timeout=timeout,
            transport=transport or httpx.HTTPTransport(retries=_CONNECT_RETRIES),
        )

    @classmethod
    def from_settings(cls, settings: Settings, transport: httpx.BaseTransport | None = None) -> Self:
        """Build a client from application settings, unwrapping the secret API key."""
        key = settings.docling_serve_api_key
        return cls(
            base_url=settings.docling_serve_url,
            api_key=key.get_secret_value() if key else None,
            timeout=settings.docling_serve_timeout,
            transport=transport,
        )

    def __enter__(self) -> Self:
        """Enter the context manager."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the client on exit."""
        self.close()

    def close(self) -> None:
        """Release the underlying connection pool."""
        self._client.close()

    # #CRITICAL: External Resources: The service may be down or return partial output
    # #VERIFY: tests/unit/test_docling_conversion.py (error-path cases assert no response text
    # appears in the raised message; partial and non-JSON bodies are covered)
    def convert(self, path: Path) -> ConversionResult:
        """Convert a file to Docling JSON.

        The file is uploaded once, then the task is polled until it finishes or
        ``timeout`` runs out. Errors never include document text, only the file name,
        HTTP status or a short sanitised service status.

        Raises:
            ConversionError: If the file cannot be read or is over the upload limit, on
                transport failure, any HTTP status other than 200, a failed or overdue
                task, or a missing or malformed JSON body
        """
        deadline = time.monotonic() + self._timeout
        try:
            size = path.stat().st_size
            handle = path.open("rb")
        except OSError as exc:
            msg = f"cannot read {path.name} for conversion: {type(exc).__name__}"
            raise ConversionError(msg) from exc
        with handle:
            if size > self._max_upload_bytes:
                msg = f"{path.name} is larger than the {self._max_upload_bytes} byte upload limit"
                raise ConversionError(msg)
            task_id = self._submit(path.name, cast("BinaryIO", _DeadlineReader(handle, deadline)), deadline)
        self._wait(task_id, path.name, deadline)
        response = self._get(RESULT_PATH.format(task_id=task_id), path.name, deadline)
        return self._parse(response, path.name)

    def _request_within(self, method: str, url: str, deadline: float, **kwargs: Any) -> httpx.Response:
        """Send a request and read the whole reply, giving up at the deadline however slowly it arrives.

        A network timeout starts again with every piece received, so on its own it cannot bound a reply.
        A read already waiting is not interrupted: it ends by its own network timeout.

        # #CRITICAL: External Resources: one stalled document must not hold up a whole sync run
        # #VERIFY: tests/unit/test_docling_conversion.py::test_reply_that_trickles_past_the_deadline_is_given_up
        # and ::test_upload_reply_that_trickles_past_the_deadline_is_given_up
        """
        with self._client.stream(method, url, **kwargs) as reply:
            body = bytearray()
            for piece in reply.iter_bytes():
                if time.monotonic() > deadline:
                    msg = "the reply was still arriving at the deadline"
                    raise httpx.ReadTimeout(msg, request=reply.request)
                body += piece
        # Without the headers: the body is already decoded, and nothing else is read from them
        return httpx.Response(reply.status_code, content=bytes(body), request=reply.request)

    def _submit(self, filename: str, handle: BinaryIO, deadline: float) -> str:
        try:
            response = self._request_within(
                "POST",
                SUBMIT_PATH,
                deadline,
                files={"files": (filename, handle, "application/octet-stream")},
                data=_FORM_FIELDS,
            )
        except (httpx.HTTPError, OSError) as exc:
            msg = f"docling-serve request failed for {filename}: {type(exc).__name__}"
            raise ConversionError(msg) from exc
        task_id = self._json_object(response, filename).get("task_id")
        if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
            msg = f"docling-serve accepted {filename} without a usable task ID"
            raise ConversionError(msg)
        return task_id

    def _wait(self, task_id: str, filename: str, deadline: float) -> None:
        """Poll the task until it succeeds."""
        while True:
            asked = time.monotonic()
            response = self._get(
                POLL_PATH.format(task_id=task_id),
                filename,
                deadline,
                params={"wait": max(0.0, min(_LONG_POLL_SECONDS, deadline - asked))},
            )
            status = _safe_status(self._json_object(response, filename).get("task_status"))
            if status in _OK_STATUSES:
                return
            if status not in _PENDING_STATUSES:
                msg = f"docling-serve conversion of {filename} did not produce a document (status={status})"
                raise ConversionError(msg)
            pause = min(_MIN_POLL_INTERVAL - (time.monotonic() - asked), deadline - time.monotonic())
            if pause > 0:
                time.sleep(pause)

    def _get(
        self,
        url: str,
        filename: str,
        deadline: float,
        params: dict[str, float] | None = None,
    ) -> httpx.Response:
        """GET a status or result, riding out a few transient failures, never past the deadline."""
        attempt = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                msg = f"docling-serve did not finish converting {filename} within {self._timeout:g} seconds"
                raise ConversionError(msg)
            attempt += 1
            try:
                remaining = max(deadline - time.monotonic(), 0.001)  # a negative timeout is a ValueError
                response = self._request_within("GET", url, deadline, params=params, timeout=remaining)
            except httpx.HTTPError as exc:  # an undecodable or looping reply too, not only transport errors
                if attempt >= _MAX_GET_ATTEMPTS:
                    msg = f"docling-serve request failed for {filename}: {type(exc).__name__}"
                    raise ConversionError(msg) from exc
            else:
                if response.status_code not in _RETRYABLE_CODES or attempt >= _MAX_GET_ATTEMPTS:
                    return response
            time.sleep(max(0.0, min(_MIN_POLL_INTERVAL, deadline - time.monotonic())))

    @staticmethod
    def _json_object(response: httpx.Response, filename: str) -> dict[str, Any]:
        if response.status_code != httpx.codes.OK:
            msg = f"docling-serve returned HTTP {response.status_code} for {filename}"
            raise ConversionError(msg)

        try:
            body = response.json()
        except ValueError as exc:
            msg = f"docling-serve returned a non-JSON body for {filename}"
            raise ConversionError(msg) from exc
        if not isinstance(body, dict):
            msg = f"docling-serve returned an unexpected JSON shape for {filename}"
            raise ConversionError(msg)
        return body

    def _parse(self, response: httpx.Response, filename: str) -> ConversionResult:
        body = self._json_object(response, filename)
        status = _safe_status(body.get("status"))
        document = body.get("document")
        json_content = document.get("json_content") if isinstance(document, dict) else None
        if status not in _OK_STATUSES or not isinstance(json_content, dict) or not json_content:
            msg = f"docling-serve conversion of {filename} did not produce a document (status={status})"
            raise ConversionError(msg)

        if status == "partial_success":
            logger.warning("docling-serve reported partial success for %s", filename)
        return ConversionResult(docling_json=json_content, status=status, filename=filename)
