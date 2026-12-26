"""Marker LLM mode must not be able to send document text off the machine."""

import os
import sys
import threading
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import httpx
import pytest

from data_ingestor.core.exceptions import ConfigurationError
from data_ingestor.parsers.pdf_parser import MarkerParser
from data_ingestor.utils.llm_endpoint import is_loopback_url, require_local_llm_endpoint

LOCAL = "http://127.0.0.1:8081/v1"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    proxies = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
    for name in ("MARKER_USE_LLM", "MARKER_LLM_BASE_URL", "OPENROUTER_API_KEY", *proxies, *map(str.lower, proxies)):
        monkeypatch.setenv(name, "")  # so that what the code under test sets is undone afterwards
        monkeypatch.delenv(name)


@contextmanager
def _listener(seen: list[str]) -> Iterator[str]:
    """A loopback server that records the requests it gets; yields its base URL."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            seen.append(self.path)
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(200)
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


def test_bypassing_every_proxy_stays_that_way(monkeypatch: pytest.MonkeyPatch) -> None:
    """urllib reads "*" as every host only while it stands alone."""
    monkeypatch.setenv("NO_PROXY", "*")

    require_local_llm_endpoint(LOCAL)

    assert os.environ["NO_PROXY"] == os.environ["no_proxy"] == "*"
    assert urllib.request.proxy_bypass_environment("elsewhere.example.test")


@pytest.mark.parametrize(
    ("lowercase", "uppercase"),
    [("internal.example.test", "internal.example.test,::1/128"), ("", "[::1]")],
)
def test_each_exception_list_keeps_its_own_entries(
    lowercase: str,
    uppercase: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """httpx reads one of the two lists, and an entry it cannot parse breaks every client if copied into it."""
    monkeypatch.setenv("no_proxy", lowercase)
    monkeypatch.setenv("NO_PROXY", uppercase)

    require_local_llm_endpoint(LOCAL)

    with httpx.Client():
        pass
    assert os.environ["no_proxy"] == ",".join(filter(None, [lowercase, "127.0.0.1"]))
    assert os.environ["NO_PROXY"] == f"{uppercase},127.0.0.1"


def test_an_empty_list_takes_the_exceptions_of_the_other(monkeypatch: pytest.MonkeyPatch) -> None:
    """requests reads NO_PROXY while no_proxy is empty, so filling no_proxy must not drop them."""
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("NO_PROXY", "internal.example.test,::1/128")

    require_local_llm_endpoint(LOCAL)

    with httpx.Client():
        pass
    assert os.environ["no_proxy"] == "internal.example.test,127.0.0.1"


@pytest.mark.parametrize("name", ["NO_PROXY", "No_Proxy", "no_PROXY"])
def test_exceptions_held_under_one_name_still_apply(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A list written to no_proxy takes precedence, so it has to carry whatever was excluded before."""
    monkeypatch.setenv(name, "internal.example.test,http://other.example.test")

    require_local_llm_endpoint(LOCAL)

    with httpx.Client():
        pass
    expected = "internal.example.test,http://other.example.test,127.0.0.1"
    assert os.environ["no_proxy"] == os.environ["NO_PROXY"] == expected


def test_proxies_of_the_system_settings_stay_in_use(monkeypatch: pytest.MonkeyPatch) -> None:
    """macOS and Windows settings are ignored once any proxy variable, no_proxy included, is set."""
    system = {"http": "http://proxy.example.test:3128", "https": "http://proxy.example.test:3128"}
    monkeypatch.setattr(urllib.request, "getproxies", lambda: dict(system))
    for name in [name for name in os.environ if name.lower().endswith("_proxy")]:
        monkeypatch.delenv(name)

    require_local_llm_endpoint(LOCAL)

    environment = urllib.request.getproxies_environment()
    assert {scheme: environment[scheme] for scheme in system} == system
    assert urllib.request.proxy_bypass_environment("127.0.0.1")
    assert not urllib.request.proxy_bypass_environment("elsewhere.example.test")


@pytest.mark.parametrize("variable", ["HTTP_PROXY", "http_proxy", "ALL_PROXY"])
def test_a_proxy_in_the_environment_does_not_get_the_requests(monkeypatch: pytest.MonkeyPatch, variable: str) -> None:
    """HTTP clients send even loopback requests to a configured proxy, which may be another machine."""
    to_model: list[str] = []
    to_proxy: list[str] = []
    with _listener(to_model) as model, _listener(to_proxy) as proxy:
        monkeypatch.setenv(variable, proxy)
        monkeypatch.setenv("NO_PROXY", "internal.example.test")

        require_local_llm_endpoint(f"{model}/v1")
        with httpx.Client() as client:
            client.post(f"{model}/v1/chat/completions", content=b"made-up private text")

    assert (to_model, to_proxy) == (["/v1/chat/completions"], [])
    assert os.environ["NO_PROXY"] == os.environ["no_proxy"] == "internal.example.test,127.0.0.1"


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


def test_no_hosted_llm_url_is_hardcoded_in_the_parser_module() -> None:
    import inspect

    import data_ingestor.parsers.pdf_parser as module

    assert "openrouter.ai" not in inspect.getsource(module)
