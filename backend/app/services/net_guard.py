"""Outbound-network policy for anything that fetches a user-supplied URL.

The crawler fetches whatever URL a curator declares as a reference site, and the
Cloudflare Access token endpoint is configured per site. Both are
server-side-request-forgery surfaces: a URL pointing at ``127.0.0.1``,
``169.254.169.254`` (cloud metadata) or an internal ``10.x`` service would make
the backend read something the curator cannot reach, and return it into the
registry.

Policy
------
* Every hop is checked, not just the first: redirects are followed by this
  module, so a public host that 302s to ``http://169.254.169.254/`` is refused at
  the second hop.
* Loopback, private, link-local, multicast, reserved and unspecified ranges are
  refused. Link-local can never be allowlisted, whatever the configuration says —
  it is where cloud metadata lives.
* ``OUTBOUND_ALLOWED_CIDRS`` lists destinations that are genuinely the operator's
  own (a self-hosted internal site). An entry that overlaps a never-allowed range
  is a configuration error, reported at startup rather than silently ignored.

Usage
-----
``with guarded_client(headers=...) as client: client.get(url)``. The returned
object exposes ``get``/``post`` with the subset of the httpx API the crawler
uses, so call sites change by one line.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
from typing import Dict, Iterable, List, Optional
from urllib.parse import urljoin, urlparse

import httpx

from app.core.config import settings

log = logging.getLogger(__name__)

# Ranges that can never be reached, even with an allowlist entry.
_NEVER_ALLOWED = [
    ipaddress.ip_network("169.254.0.0/16"),  # link-local / cloud metadata
    ipaddress.ip_network("fe80::/10"),       # IPv6 link-local
    ipaddress.ip_network("ff00::/8"),        # multicast
    ipaddress.ip_network("224.0.0.0/4"),     # multicast
    ipaddress.ip_network("0.0.0.0/8"),       # "this network"
]

# Ranges refused by default but allowlistable (an operator's own network).
_PRIVATE_DEFAULT_DENY = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),   # CGNAT
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),        # unique local
]

_BLOCKED_HOSTNAMES = {
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
    "kubernetes.default",
    "kubernetes.default.svc",
}

ALLOWED_SCHEMES = ("http", "https")


class BlockedDestination(Exception):
    """The URL resolves to a destination the outbound policy forbids."""


def _networks(values: Iterable[str]) -> List[ipaddress._BaseNetwork]:
    out = []
    for value in values or []:
        try:
            out.append(ipaddress.ip_network(value, strict=False))
        except ValueError:
            log.warning("ignoring invalid CIDR in OUTBOUND_ALLOWED_CIDRS: %r", value)
    return out


def _overlaps_never_allowed(network: ipaddress._BaseNetwork) -> bool:
    return any(network.overlaps(blocked) for blocked in _NEVER_ALLOWED)


def validate_configuration() -> None:
    """Fail fast when an allowlist entry could never be honoured."""
    for network in _networks(settings.outbound_allowed_cidrs):
        if _overlaps_never_allowed(network):
            raise ValueError(
                f"OUTBOUND_ALLOWED_CIDRS entry {network} overlaps a range that can "
                "never be allowlisted (link-local/cloud metadata, multicast)."
            )


def _resolve(host: str) -> List[ipaddress._BaseAddress]:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise BlockedDestination(f"cannot resolve {host!r}: {exc}") from exc
    addresses = []
    for info in infos:
        try:
            addresses.append(ipaddress.ip_address(info[4][0]))
        except ValueError:
            continue
    return addresses


def check_url(url: str, allowed_cidrs: Optional[Iterable[str]] = None) -> None:
    """Raise :class:`BlockedDestination` if ``url`` must not be fetched."""
    parsed = urlparse(url)
    if parsed.scheme not in ALLOWED_SCHEMES:
        raise BlockedDestination(f"scheme {parsed.scheme!r} is not allowed")
    host = parsed.hostname
    if not host:
        raise BlockedDestination("URL has no host")

    if host.lower() in _BLOCKED_HOSTNAMES:
        raise BlockedDestination(f"host {host!r} is a metadata/control endpoint")

    allowlist = _networks(allowed_cidrs if allowed_cidrs is not None else settings.outbound_allowed_cidrs)
    addresses = _resolve(host)
    if not addresses:
        raise BlockedDestination(f"{host!r} did not resolve to an address")

    for address in addresses:
        # Order matters: never-allowed is checked BEFORE the allowlist, so an
        # operator cannot punch a hole into link-local/metadata by adding a CIDR.
        if any(address in network for network in _NEVER_ALLOWED):
            raise BlockedDestination(f"{host} resolves to never-allowed address {address}")
        if any(address in network for network in allowlist):
            continue
        if any(address in network for network in _PRIVATE_DEFAULT_DENY):
            raise BlockedDestination(
                f"{host} resolves to private/loopback address {address}; "
                "add the network to OUTBOUND_ALLOWED_CIDRS if it is yours"
            )


class GuardedClient:
    """An httpx client that validates every hop, including redirects.

    Only the methods the crawler uses are exposed, each returning an
    ``httpx.Response`` as httpx would.
    """

    MAX_REDIRECTS = 5

    def __init__(
        self,
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 30.0,
        allowed_cidrs: Optional[Iterable[str]] = None,
        http2: bool = False,
    ):
        # ``http2`` is off by default so nothing changes for an existing caller.
        # A blocked site sometimes answers a 403 to HTTP/1.1 and 200 to HTTP/2
        # from the same address, so an aggressive crawl asks for it — but it
        # needs the ``h2`` package, and its absence must not fail a polite crawl.
        try:
            self._client = httpx.Client(
                headers=headers,
                timeout=timeout,
                follow_redirects=False,
                http2=bool(http2),
            )
        except ImportError:
            log.info("HTTP/2 requested but the h2 package is absent; using HTTP/1.1")
            self._client = httpx.Client(
                headers=headers, timeout=timeout, follow_redirects=False
            )
        self._allowed = allowed_cidrs

    def __enter__(self) -> "GuardedClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    @property
    def cookies(self):
        """The client's cookie jar.

        Exposed so a run can carry a session cookie forward — a site that sets
        one on the seed page expects it back on every later request, and a
        per-request client would drop it and re-earn the same block.
        """
        return self._client.cookies

    def _fetch(self, method: str, url: str, **kwargs) -> httpx.Response:
        current = url
        for _ in range(self.MAX_REDIRECTS + 1):
            check_url(current, self._allowed)
            response = self._client.request(method, current, **kwargs)
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    return response
                current = urljoin(current, location)
                if response.status_code == 303:
                    method = "GET"
                    kwargs.pop("content", None)
                    kwargs.pop("json", None)
                continue
            return response
        raise BlockedDestination(f"too many redirects fetching {url}")

    def get(self, url: str, **kwargs) -> httpx.Response:
        return self._fetch("GET", url, **kwargs)

    def post(self, url: str, **kwargs) -> httpx.Response:
        return self._fetch("POST", url, **kwargs)

    def head(self, url: str, **kwargs) -> httpx.Response:
        return self._fetch("HEAD", url, **kwargs)
