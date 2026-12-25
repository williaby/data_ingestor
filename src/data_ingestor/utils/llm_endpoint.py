"""Guard that keeps document text on the machine when an LLM endpoint is configured."""

import ipaddress
import os
from urllib.parse import urlparse

from data_ingestor.core.exceptions import ConfigurationError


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
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _reach_directly(host: str) -> None:
    """Add ``host`` to this process's proxy exceptions.

    # #CRITICAL: Privacy: HTTP clients send even loopback requests to a proxy named in the environment
    # #VERIFY: tests/unit/test_marker_llm_guard.py::test_a_proxy_in_the_environment_does_not_get_the_requests
    """
    # Each list keeps its own entries, because an entry httpx cannot parse, such as an IPv6 range, breaks
    # every client once it is in the list httpx reads. A list that is not set starts from the other one, since
    # clients read that one then.
    held = {name: os.environ.get(name) for name in ("no_proxy", "NO_PROXY")}
    for name, other in (("no_proxy", "NO_PROXY"), ("NO_PROXY", "no_proxy")):
        value = held[name] if held[name] is not None else held[other]
        entries = dict.fromkeys(filter(None, (entry.strip() for entry in (value or "").split(","))))
        # "*" already covers every host, and urllib reads it that way only while it stands alone
        os.environ[name] = "*" if "*" in entries else ",".join({**entries, host: None})


def require_local_llm_endpoint(url: str | None) -> None:
    """Raise unless ``url`` is a loopback endpoint, and keep requests to it off any proxy.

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
    _reach_directly(str(urlparse(url).hostname))
