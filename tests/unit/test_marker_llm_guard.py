"""Marker LLM mode must not be able to send document text off the machine."""

import contextlib
import importlib
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

import fitz  # type: ignore[import-untyped]
import pytest

from data_ingestor.core.exceptions import ConfigurationError
from data_ingestor.core.models import Document, DocumentFormat, ParserResult
from data_ingestor.parsers.pdf_parser import MarkerParser
from data_ingestor.utils.llm_endpoint import (
    is_loopback_url,
    local_http_client,
    proxy_applies,
    require_local_llm_endpoint,
)

LOCAL = "http://127.0.0.1:8081/v1"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    proxies = [name for name in os.environ if name.lower().endswith("_proxy")]
    for name in ("MARKER_USE_LLM", "MARKER_LLM_BASE_URL", "OPENROUTER_API_KEY", *proxies):
        monkeypatch.delenv(name, raising=False)


@contextmanager
def _listener(seen: list[str], redirect_to: str = "") -> Iterator[str]:
    """A loopback server that records the requests it gets; yields its base URL."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            seen.append(self.path)
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(307 if redirect_to else 200)
            if redirect_to:
                self.send_header("Location", f"{redirect_to}{self.path}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("variable", ["HTTP_PROXY", "http_proxy", "ALL_PROXY"])
def test_a_proxy_in_the_environment_does_not_get_the_requests(monkeypatch: pytest.MonkeyPatch, variable: str) -> None:
    """HTTP clients send even loopback requests to a configured proxy, which may be another machine."""
    to_model: list[str] = []
    to_proxy: list[str] = []
    with _listener(to_model) as model, _listener(to_proxy) as proxy:
        monkeypatch.setenv(variable, proxy)

        require_local_llm_endpoint(f"{model}/v1")
        with local_http_client() as client:
            client.post(f"{model}/v1/chat/completions", content=b"made-up private text")

    assert (to_model, to_proxy) == (["/v1/chat/completions"], [])
    # The rest of the process keeps the proxy settings it had
    assert "no_proxy" not in os.environ
    assert "NO_PROXY" not in os.environ


def test_a_redirect_from_the_local_server_is_not_followed() -> None:
    """A redirect would send the request body wherever the server points."""
    to_other: list[str] = []
    with _listener(to_other) as other, _listener([], redirect_to=other) as model, local_http_client() as client:
        response = client.post(f"{model}/v1/chat/completions", content=b"made-up private text")

    assert response.status_code == 307
    assert to_other == []


@pytest.fixture
def local_service(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The service module, on stand-ins for Marker and openai, which are optional installs."""

    class OpenAIService:
        openai_api_key = "made-up-key"
        openai_base_url: str | None = None

    services = ModuleType("marker.services.openai")
    services.OpenAIService = OpenAIService  # type: ignore[attr-defined]
    openai = ModuleType("openai")
    openai.OpenAI = lambda **kwargs: kwargs  # type: ignore[attr-defined]
    for name, module in (("marker", MagicMock()), ("marker.services", MagicMock()), ("openai", openai)):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setitem(sys.modules, "marker.services.openai", services)
    name = "data_ingestor.parsers.local_llm_service"
    monkeypatch.setitem(sys.modules, name, ModuleType(name))  # so that the import below is undone afterwards
    monkeypatch.delitem(sys.modules, name)
    return importlib.import_module(name)


def test_marker_sends_its_requests_on_the_local_connection(
    local_service: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[object] = []
    monkeypatch.setattr(local_service, "local_http_client", lambda: made.append(object()) or made[-1])
    service = local_service.LocalOpenAIService()
    service.openai_base_url = LOCAL

    first, second = service.get_client(), service.get_client()

    assert first["base_url"] == LOCAL
    assert made == [first["http_client"]] == [second["http_client"]]


@pytest.mark.parametrize("url", [None, "https://llm.example.test/v1"])
def test_the_service_refuses_an_endpoint_off_this_machine(local_service: ModuleType, url: str | None) -> None:
    service = local_service.LocalOpenAIService()
    service.openai_base_url = url

    with pytest.raises(ConfigurationError):
        service.get_client()


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8081/v1",
        "http://127.0.0.1:8081/v1",
        "http://127.3.4.5/v1",
        "http://[::1]:8081/v1",
        "https://localhost/v1",
    ],
)
def test_loopback_urls_are_accepted(url: str) -> None:
    assert is_loopback_url(url)
    require_local_llm_endpoint(url)


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "https://openrouter.ai/api/v1",
        "https://api.example.com/v1",
        "http://203.0.113.5:8080",
        "http://198.51.100.20:8080",
        "http://0.0.0.0:8080",
        "http://127.0.0.1@evil.example/v1",  # real host is evil.example
        "http://localhost.evil.example/v1",
        "http://127.0.0.1.evil.example/v1",
        "ftp://localhost/v1",
        "localhost:8081",
        "not a url",
        "http://192.0.2.2\\@127.0.0.1:8081/v1",  # requests reads the host as 192.0.2.2
        "http://model.invalid\\@127.0.0.1/v1",
        "http://user@127.0.0.1:8081/v1",
        "http://[::1%lo]:8081/v1",
        " http://127.0.0.1:8081/v1",
        "http://[::FFFF:127.0.0.1]:8081/v1",  # the proxy exception can miss it
        "http://[::ffff:7f00:1]:8081/v1",
        "http://127.0.0.1:8081/v1\n",
    ],
)
def test_non_loopback_urls_are_refused(url: str | None) -> None:
    assert not is_loopback_url(url)
    with pytest.raises(ConfigurationError):
        require_local_llm_endpoint(url)


def test_llm_mode_with_remote_endpoint_refuses_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MARKER_USE_LLM", "true")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("MARKER_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    with pytest.raises(ConfigurationError):
        MarkerParser()


def test_llm_mode_without_an_endpoint_refuses_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset used to mean the hosted default; now it means refuse."""
    monkeypatch.setenv("MARKER_USE_LLM", "true")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    with pytest.raises(ConfigurationError):
        MarkerParser()


def test_llm_mode_with_local_endpoint_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MARKER_USE_LLM", "true")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("MARKER_LLM_BASE_URL", LOCAL)
    parser = MarkerParser()
    assert parser.use_llm is True
    assert parser.llm_base_url == LOCAL


def test_llm_off_starts_even_if_a_remote_endpoint_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MARKER_LLM_BASE_URL", "https://openrouter.ai/api/v1")
    parser = MarkerParser()
    assert parser.use_llm is False


def test_send_time_check_blocks_a_remote_endpoint_set_after_startup(tmp_path: pytest.TempPathFactory) -> None:
    """use_llm can be flipped after construction; the converter must still never be built."""
    parser = MarkerParser()
    parser.use_llm = True
    parser.llm_base_url = "https://openrouter.ai/api/v1"
    marker_modules = {
        "marker": MagicMock(),
        "marker.config": MagicMock(),
        "marker.config.parser": MagicMock(),
        "marker.converters": MagicMock(),
        "marker.converters.pdf": MagicMock(),
    }
    with patch.dict(sys.modules, marker_modules):
        with pytest.raises(ConfigurationError):
            parser._process_with_llm("doc.pdf", {}, {}, "some/model")
        marker_modules["marker.converters.pdf"].PdfConverter.assert_not_called()
        marker_modules["marker.config.parser"].ConfigParser.assert_not_called()


def test_local_endpoint_is_passed_to_marker_and_no_hosted_url_remains() -> None:
    parser = MarkerParser()
    parser.llm_base_url = LOCAL
    parser.openrouter_api_key = "test-key"
    config_parser_module = MagicMock()
    marker_modules = {
        "marker": MagicMock(),
        "marker.config": MagicMock(),
        "marker.config.parser": config_parser_module,
        "marker.converters": MagicMock(),
        "marker.converters.pdf": MagicMock(),
    }
    with patch.dict(sys.modules, marker_modules):
        parser._process_with_llm("doc.pdf", {}, {}, "some/model")
    (passed_config,) = config_parser_module.ConfigParser.call_args.args
    assert passed_config["openai_base_url"] == LOCAL
    assert passed_config["llm_service"] == "data_ingestor.parsers.local_llm_service.LocalOpenAIService"
    assert passed_config["max_concurrency"] == 1


def test_no_hosted_llm_url_is_hardcoded_in_the_parser_module() -> None:
    import inspect

    import data_ingestor.parsers.pdf_parser as module

    assert "openrouter.ai" not in inspect.getsource(module)


PROXY = "http://192.0.2.9:3128"


@pytest.mark.parametrize(
    ("variables", "url", "applies"),
    [
        ({}, LOCAL, False),
        ({"HTTP_PROXY": PROXY}, LOCAL, True),
        ({"http_proxy": PROXY}, LOCAL, True),
        ({"ALL_PROXY": PROXY}, LOCAL, True),
        ({"HTTPS_PROXY": PROXY}, LOCAL, False),
        ({"HTTP_PROXY": PROXY, "NO_PROXY": "localhost, 127.0.0.1"}, LOCAL, False),
        ({"HTTP_PROXY": PROXY, "no_proxy": "*"}, LOCAL, False),
        ({"HTTP_PROXY": PROXY, "NO_PROXY": "localhost"}, LOCAL, True),
        ({"HTTP_PROXY": PROXY, "NO_PROXY": "127.0.0.0/8"}, LOCAL, True),
        # The standard library calls this an exception; httpx does not
        ({"HTTP_PROXY": PROXY, "NO_PROXY": ".localhost"}, "http://localhost:8081", True),
    ],
)
def test_whether_a_proxy_applies(
    monkeypatch: pytest.MonkeyPatch,
    variables: dict[str, str],
    url: str,
    applies: bool,
) -> None:
    for name, value in variables.items():
        monkeypatch.setenv(name, value)

    parts = urlparse(url)

    assert proxy_applies(parts.scheme, str(parts.hostname)) is applies


class _SpawnError(RuntimeError):
    """Stands in for Surya's SpawnError."""


_SpawnError.__name__ = "SpawnError"
_SERVER_MODEL = object()


def _marker_parse(
    monkeypatch: pytest.MonkeyPatch,
    folder: Path,
    server_url: str | None,
    server_host: str,
    *,
    device: str = "cuda",
    llm: str = "off",
    on_convert: Callable[[dict], None] | None = None,
) -> tuple[list[object], ParserResult]:
    """Parse a made-up PDF on stand-ins for Marker and Surya.

    Returns the OCR model each converter was given, and the result. ``llm`` is "off", "on" or "failing".
    ``on_convert`` is given the config Marker was built from, in place of the conversion.
    """
    names = ("marker", "marker.config", "marker.config.parser", "marker.converters", "marker.converters.pdf")
    surya = ("surya", "surya.settings", "surya.inference", "surya.inference.backends", "surya.inference.backends.spawn")
    modules = {name: MagicMock() for name in (*names, "marker.models", "marker.settings", *surya)}
    modules["marker.settings"].settings.TORCH_DEVICE_MODEL = device
    modules["marker.models"].create_model_dict.return_value = {"recognition_model": _SERVER_MODEL}
    modules["surya.inference.backends.spawn"].SpawnError = _SpawnError
    modules["surya.settings"].settings = SimpleNamespace(
        SURYA_INFERENCE_URL=server_url,
        SURYA_INFERENCE_HOST=server_host,
    )
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    output = SimpleNamespace(markdown="Made-up statement", images={}, metadata={})
    converter = modules["marker.converters.pdf"].PdfConverter
    converter.return_value.return_value = output
    if llm == "failing":
        converter.return_value.side_effect = [ConnectionError("connection refused")] * 2 + [output]
    if on_convert:
        config_parser = modules["marker.config.parser"].ConfigParser
        converter.return_value.side_effect = lambda _path: on_convert(config_parser.call_args.args[0]) or output
    if llm != "off":
        monkeypatch.setenv("MARKER_USE_LLM", "true")
        monkeypatch.setenv("MARKER_LLM_BASE_URL", LOCAL)
        monkeypatch.setenv("OPENROUTER_API_KEY", "made-up-key")
    with fitz.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Made-up statement")
        pdf.save(folder / "made-up.pdf")
    parser = MarkerParser()
    parser._marker_available = True
    parser.enable_rate_limiting = False

    result = parser.parse(Document(source_path=str(folder / "made-up.pdf"), format=DocumentFormat.PDF))

    assert result.success, result.error_message
    return [call.kwargs["artifact_dict"]["recognition_model"] for call in converter.call_args_list], result


@pytest.mark.parametrize(
    ("replies", "enhanced", "unanswered"),
    [
        ([{}, {}], False, "2 of 2"),  # the server is down, or rejects every request
        ([{"made": "up"}, {}], True, "1 of 2"),
        ([{"made": "up"}], True, None),
        ([], True, None),  # a document with nothing to ask about
        ([OSError("made-up: no client"), {}], False, "2 of 2"),  # raised before the request was sent
    ],
)
def test_requests_that_got_no_answer_are_reported(
    local_service: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    replies: list[dict[str, str] | OSError],
    enhanced: bool,
    unanswered: str | None,
) -> None:
    """Marker's service answers {} for a failed request and the conversion goes on."""
    remaining = list(replies)

    # What Marker's own service does: it returns the reply, or {} after logging the error
    def answer(_self: object) -> dict[str, str]:
        reply = remaining.pop(0)
        if isinstance(reply, OSError):
            raise reply
        return reply

    monkeypatch.setattr(local_service.OpenAIService, "__call__", answer, raising=False)

    def convert(config: dict) -> None:
        service = local_service.LocalOpenAIService()
        for name, value in config.items():  # as Marker configures its service
            if hasattr(service, name):
                setattr(service, name, value)
        for _reply in replies:
            with contextlib.suppress(OSError):  # as Marker's processors do
                service()

    _models, result = _marker_parse(monkeypatch, tmp_path, None, "127.0.0.1", llm="on", on_convert=convert)

    assert remaining == []
    assert result.metadata["llm_enhanced"] is enhanced
    assert (result.metadata["llm_model"] is not None) is enhanced
    reported = [w for w in result.warnings if "local LLM server" in w]
    assert [w.split(" requests ")[0] for w in reported] == ([unanswered] if unanswered else [])


@pytest.mark.parametrize(("llm", "conversions"), [("off", 1), ("on", 1), ("failing", 3)])
@pytest.mark.parametrize(
    ("variables", "server_url", "server_host"),
    [
        ({"HTTP_PROXY": PROXY}, None, "127.0.0.1"),
        ({}, "http://gpu-box.example.test:8000/v1", "127.0.0.1"),
        ({}, None, "gpu-box.example.test"),
        ({"HTTP_PROXY": PROXY}, "http://127.0.0.1:8000/v1", "127.0.0.1"),
        ({"HTTPS_PROXY": PROXY}, "https://127.0.0.1:8000/v1", "127.0.0.1"),
        # The address in the URL counts, not the host setting
        ({"HTTP_PROXY": PROXY, "NO_PROXY": "127.0.0.1"}, "http://localhost:8000/v1", "127.0.0.1"),
    ],
)
def test_an_exposed_ocr_server_is_not_used(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    variables: dict[str, str],
    server_url: str | None,
    server_host: str,
    llm: str,
    conversions: int,
) -> None:
    """In "balanced" mode Marker posts page images to Surya's server through its OCR model."""
    for name, value in variables.items():
        monkeypatch.setenv(name, value)

    models, result = _marker_parse(monkeypatch, tmp_path, server_url, server_host, llm=llm)

    # With the LLM failing: both models, then the run without it
    assert len(models) == conversions
    for model in models:
        assert model is not _SERVER_MODEL
        # Marker reads in-process when a call raises this
        with pytest.raises(_SpawnError, match="SURYA_INFERENCE|proxy"):
            model(images=[], full_page=True)  # type: ignore[operator]
    assert [w for w in result.warnings if w.startswith("Marker's OCR server was not used")]


def test_without_a_cuda_gpu_there_is_nothing_to_report(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Marker would not have used the server, so a proxy setting changes nothing there."""
    monkeypatch.setenv("HTTP_PROXY", PROXY)

    models, result = _marker_parse(monkeypatch, tmp_path, None, "127.0.0.1", device="cpu")

    assert models[0] is not _SERVER_MODEL
    assert not [w for w in result.warnings if "OCR server" in w]


@pytest.mark.parametrize(
    ("variables", "server_url"),
    [
        ({}, None),
        ({}, LOCAL),
        ({"HTTP_PROXY": PROXY, "NO_PROXY": "127.0.0.1"}, None),
    ],
)
def test_a_private_ocr_server_stays_in_use(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    variables: dict[str, str],
    server_url: str | None,
) -> None:
    for name, value in variables.items():
        monkeypatch.setenv(name, value)

    models, result = _marker_parse(monkeypatch, tmp_path, server_url, "127.0.0.1")

    assert models == [_SERVER_MODEL]
    assert not [w for w in result.warnings if "OCR server" in w]


@pytest.mark.parametrize(("chosen", "expected"), [(None, "1"), ("0", "0")])
def test_onnx_runtime_telemetry_is_off(chosen: str | None, expected: str) -> None:
    """Set in a fresh process, as it must be there before ONNX Runtime is first imported."""
    environment = {name: value for name, value in os.environ.items() if name != "ORT_DISABLE_TELEMETRY"}
    if chosen is not None:
        environment["ORT_DISABLE_TELEMETRY"] = chosen
    code = "import os, data_ingestor.parsers.pdf_parser; print(os.environ['ORT_DISABLE_TELEMETRY'])"

    command = [sys.executable, "-c", code]
    done = subprocess.run(command, env=environment, capture_output=True, text=True, check=True)  # noqa: S603

    assert done.stdout.split()[-1] == expected
