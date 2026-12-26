"""Guard that keeps document text on the machine when an LLM endpoint is configured."""

import ipaddress
import os
import urllib.request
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
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    # An IPv4-mapped address is loopback to some Python releases only, and httpx compares it as written,
    # so the proxy exception for it can miss
    return address.is_loopback and getattr(address, "ipv4_mapped", None) is None


def _keep_system_proxies() -> None:
    """Copy the proxies of the system settings (macOS, Windows) into the environment.

    Those settings are read only while the environment has no proxy variable at all, so adding
    ``no_proxy`` alone would switch them off for every client in the process. The system's list of
    exceptions is not copied, so urllib and requests stop applying it; to keep it, set the proxies and
    ``NO_PROXY`` in the environment.
    """
    if not urllib.request.getproxies_environment():
        for scheme, url in urllib.request.getproxies().items():
            if scheme in ("http", "https"):
                os.environ[f"{scheme}_proxy"] = url


def _reach_directly(host: str) -> None:
    """Add ``host`` to this process's proxy exceptions.

    # #CRITICAL: Privacy: HTTP clients send even loopback requests to a proxy named in the environment
    # #VERIFY: tests/unit/test_marker_llm_guard.py::test_a_proxy_in_the_environment_does_not_get_the_requests
    """
    _keep_system_proxies()
    # Each list keeps its own entries. An empty or unset one starts from the other, since requests reads that
    # one then, or from what urllib and httpx read under another spelling of the name. It leaves out the IPv6
    # ranges and bracketed addresses that break every httpx client, but keeps "scheme://host" entries.
    spelled_otherwise = urllib.request.getproxies_environment().get("no", "")
    held = {name: os.environ.get(name) for name in ("no_proxy", "NO_PROXY")}
    for name, other in (("no_proxy", "NO_PROXY"), ("NO_PROXY", "no_proxy")):
        value = held[name] or held[other] or spelled_otherwise
        entries = dict.fromkeys(filter(None, (entry.strip() for entry in value.split(","))))
        if not held[name]:
            entries = {
                entry: None
                for entry in entries
                if "://" in entry or ("[" not in entry and not (":" in entry and "/" in entry))
            }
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
