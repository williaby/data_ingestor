"""Guard that keeps document text on the machine when an LLM endpoint is configured."""

import ipaddress
import urllib.request
from urllib.parse import urlparse

import httpx

from data_ingestor.core.exceptions import ConfigurationError


def is_loopback_host(host: str) -> bool:
    """True only for the name localhost or a loopback address. Names are never resolved."""
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    # An IPv4-mapped address is loopback to some Python releases only
    return address.is_loopback and getattr(address, "ipv4_mapped", None) is None


def is_loopback_url(url: str | None) -> bool:
    """True only for http(s) URLs whose host is literally localhost or a loopback address.

    Hostnames are never resolved: a name that merely points at a local address today could
    point elsewhere tomorrow. HTTP clients do not all split a URL as ``urlparse`` does (requests
    takes a backslash to end the host), so a URL with a backslash, whitespace, a control
    character, userinfo or a zone id is refused: none is needed for a local endpoint.
    """
    if not url or "\\" in url or any(char.isspace() or not char.isprintable() for char in url):
        return False
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not host or "@" in parsed.netloc or "%" in host:
        return False
    return is_loopback_host(host)


def local_http_client() -> httpx.Client:
    """A client for a server on this machine: it takes no proxy and follows no redirect.

    HTTP clients send even loopback requests to a proxy named in the environment or the system settings.

    # #CRITICAL: Privacy: requests to the model carry page text, page images and the API key
    # #VERIFY: tests/unit/test_marker_llm_guard.py::test_a_proxy_in_the_environment_does_not_get_the_requests
    """
    # With its own transport httpx mounts no proxy, and the transport still reads SSL_CERT_FILE
    return httpx.Client(transport=httpx.HTTPTransport(), follow_redirects=False)


def proxy_applies(scheme: str, host: str) -> bool:
    """True when a client that reads the proxy settings, as httpx and openai do, may proxy ``scheme://host``.

    Only an exact ``no_proxy`` entry for the host, or ``*``, counts as an exception. httpx reads other forms
    differently from the standard library (``.localhost`` does not exempt ``localhost``), and it ignores the
    exceptions of the macOS and Windows system settings.
    """
    proxies = urllib.request.getproxies()
    if not (proxies.get(scheme) or proxies.get("all")):
        return False
    exempt = {entry.strip().lower() for entry in proxies.get("no", "").split(",")}
    return not exempt & {"*", host.lower()}


def require_local_llm_endpoint(url: str | None) -> None:
    """Raise unless ``url`` is a loopback endpoint.

    # #CRITICAL: Privacy: Document text must never leave the machine through an LLM call
    # #VERIFY: Called at startup and again before each LLM converter is built

    Raises:
        ConfigurationError: If the endpoint is unset or not loopback
    """
    if not url or not is_loopback_url(url):
        msg = (
            "Marker LLM mode is enabled but MARKER_LLM_BASE_URL is unset or not a local endpoint. "
            "Document text must not leave this machine: point it at a loopback address "
            "(localhost, 127.0.0.0/8, ::1) or set MARKER_USE_LLM=false."
        )
        raise ConfigurationError(msg)
