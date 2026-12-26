"""Marker LLM mode must not be able to send document text off the machine."""

import importlib
import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest

from data_ingestor.core.exceptions import ConfigurationError
from data_ingestor.parsers.pdf_parser import MarkerParser
from data_ingestor.utils.llm_endpoint import is_loopback_url, local_http_client, require_local_llm_endpoint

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


def test_no_hosted_llm_url_is_hardcoded_in_the_parser_module() -> None:
    import inspect

    import data_ingestor.parsers.pdf_parser as module

    assert "openrouter.ai" not in inspect.getsource(module)
