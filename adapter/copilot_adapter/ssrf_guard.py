"""
SSRF guard — Python port of ``validateAndResolveFetchUrl`` from
``server/src/services/plugin-host-services.ts``.

Rationale: even though this CLI wrapper has a very small blast radius
(it only contacts a Copilot CLI subprocess over localhost), any HTTP
call originating from the adapter — current or future (MCP server
registration, tool handlers reaching out to internal services, etc.) —
must go through this guard. Keeping the logic byte-for-byte equivalent
to the TS reference eliminates divergence risk between the two
implementations. C4 from the April 2026 audit is addressed here.
"""
from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from typing import Iterable
from urllib.parse import urlparse, urlunparse

# Only these protocols are allowed. Rationale: file://, gopher://, ftp://
# and data:// are classic SSRF exfiltration vectors.
ALLOWED_PROTOCOLS = frozenset({"http", "https"})

# Rationale: match the TS constant so timeouts behave identically.
DNS_LOOKUP_TIMEOUT_SEC = 5.0


class SSRFBlocked(ValueError):
    """Raised when a URL fails SSRF validation. Subclass of ValueError so
    callers can handle both bad-input and SSRF with a single except clause
    if they want, but can also distinguish by type."""


@dataclass(frozen=True)
class ValidatedFetchTarget:
    """Carries the pinned IP alongside the original hostname so the caller
    can connect directly to the IP while preserving Host/SNI — exactly
    like the TS reference does."""
    parsed_url: tuple  # urlparse result
    resolved_address: str
    host_header: str
    tls_servername: str | None
    use_tls: bool

    @property
    def pinned_url(self) -> str:
        """Return a URL with the hostname replaced by the pinned IP.
        Rationale: lets callers pass this URL to ``requests`` with a
        ``Host`` header override and get the same DNS-rebinding protection
        the TS reference provides, without having to drop down to raw
        sockets."""
        scheme, _netloc, path, params, query, fragment = self.parsed_url
        port = urlparse(urlunparse(self.parsed_url)).port
        if ":" in self.resolved_address and not self.resolved_address.startswith("["):
            # IPv6 literal in URL must be bracketed.
            host = f"[{self.resolved_address}]"
        else:
            host = self.resolved_address
        netloc = f"{host}:{port}" if port else host
        return urlunparse((scheme, netloc, path, params, query, fragment))


def _is_private_ip(ip: str) -> bool:
    """Mirror of TS ``isPrivateIP``. We deliberately reimplement the
    string prefix checks AND cross-check with ``ipaddress`` — belt and
    braces, because a single mistake here is a critical vuln.

    Rationale for every branch: each is either RFC 1918, loopback,
    link-local, ULA, cloud metadata, or the unspecified address."""
    lower = ip.lower()

    # Unwrap IPv4-mapped IPv6 (::ffff:x.x.x.x). Node's dns.lookup sometimes
    # returns these depending on libc/nsswitch config — same on glibc Linux.
    if lower.startswith("::ffff:"):
        mapped = lower[len("::ffff:"):]
        if mapped.count(".") == 3:
            return _is_private_ip(mapped)

    # IPv4 explicit prefixes — matches TS reference 1:1.
    if ip.startswith("10."):
        return True
    if ip.startswith("172."):
        try:
            second = int(ip.split(".")[1])
            if 16 <= second <= 31:
                return True
        except (IndexError, ValueError):
            pass
    if ip.startswith("192.168."):
        return True
    if ip.startswith("127."):
        return True
    if ip.startswith("169.254."):  # AWS/GCP/Azure metadata + link-local
        return True
    if ip == "0.0.0.0":
        return True

    # IPv6
    if lower == "::1":
        return True
    if lower.startswith("fc") or lower.startswith("fd"):  # ULA fc00::/7
        return True
    if lower.startswith("fe80"):  # link-local fe80::/10
        return True
    if lower == "::":
        return True

    # Belt-and-braces: ipaddress-based check catches anything the string
    # prefixes missed (e.g. 100.64.0.0/10 CGNAT, which the TS version
    # also does not block — we match that behaviour to stay strictly
    # equivalent, but this hook is where you'd add extra ranges).
    try:
        parsed = ipaddress.ip_address(ip)
        if parsed.is_loopback or parsed.is_private or parsed.is_link_local:
            return True
        if parsed.is_unspecified or parsed.is_reserved or parsed.is_multicast:
            return True
    except ValueError:
        # Not a valid IP — caller shouldn't have passed us this, but
        # returning True (deny) is the safe default.
        return True

    return False


def _resolve_with_timeout(hostname: str, timeout_sec: float) -> list[str]:
    """Resolve hostname to a list of IPs with a timeout.

    Rationale: ``socket.getaddrinfo`` does not honour a timeout argument
    across all platforms; we work around it with a dedicated thread is
    overkill for our needs. The Copilot adapter is not latency-critical;
    a blocking lookup with the global default timeout is acceptable and
    simpler. We cap it with ``socket.setdefaulttimeout`` in a context
    block."""
    old_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(timeout_sec)
    try:
        infos = socket.getaddrinfo(hostname, None)
    finally:
        socket.setdefaulttimeout(old_timeout)
    # De-dupe while preserving order — some OSes return the same IP
    # multiple times (once per socktype).
    seen: set[str] = set()
    addresses: list[str] = []
    for info in infos:
        addr = info[4][0]
        if addr not in seen:
            seen.add(addr)
            addresses.append(addr)
    return addresses


def validate_and_resolve_fetch_url(
    url_string: str,
    *,
    allowed_hostnames: Iterable[str] | None = None,
) -> ValidatedFetchTarget:
    """Validate a URL and return a pinned target.

    Steps (identical to TS reference):
    1. Parse URL; reject on syntax error.
    2. Enforce protocol allow-list (http/https only).
    3. Resolve hostname ONCE to IPs.
    4. Filter out private IPs; reject if none remain.
    5. Pin the first safe IP. Caller must connect to that IP with the
       original Host header to defeat DNS rebinding.

    ``allowed_hostnames`` is an optional extra layer: when set, only the
    listed hostnames will be accepted even if they resolve to public IPs.
    Used in this adapter to pin the allow-list to
    ``{localhost, github.com}``.
    """
    try:
        parsed = urlparse(url_string)
    except Exception as exc:
        raise SSRFBlocked(f"Invalid URL: {url_string}") from exc

    # Protocol check FIRST — rationale: file:// and data:// don't have a
    # hostname, and we want them rejected with the clearer "disallowed
    # protocol" error rather than a generic "invalid URL".
    if parsed.scheme and parsed.scheme not in ALLOWED_PROTOCOLS:
        raise SSRFBlocked(
            f'Disallowed protocol "{parsed.scheme}" '
            "— only http and https are permitted"
        )

    if not parsed.scheme or not parsed.hostname:
        raise SSRFBlocked(f"Invalid URL: {url_string}")

    hostname = parsed.hostname

    if allowed_hostnames is not None:
        allowed_set = {h.lower() for h in allowed_hostnames}
        if hostname.lower() not in allowed_set:
            raise SSRFBlocked(
                f"Hostname {hostname!r} is not in the adapter allow-list"
            )

    # DNS resolution. Rationale for one-shot resolution: prevents DNS
    # rebinding. We pin the first safe IP and return it; the caller is
    # responsible for using the pinned IP rather than the hostname when
    # opening the actual connection.
    try:
        resolved = _resolve_with_timeout(hostname, DNS_LOOKUP_TIMEOUT_SEC)
    except socket.timeout as exc:
        raise SSRFBlocked(
            f"DNS lookup timed out after {DNS_LOOKUP_TIMEOUT_SEC}s "
            f"for {hostname}"
        ) from exc
    except socket.gaierror as exc:
        raise SSRFBlocked(
            f"DNS resolution failed for {hostname}: {exc}"
        ) from exc

    if not resolved:
        raise SSRFBlocked(
            f"DNS resolution returned no results for {hostname}"
        )

    safe = [ip for ip in resolved if not _is_private_ip(ip)]

    # Exception for the adapter's own local targets: Paperclip is loopback
    # by design. We allow localhost/127.0.0.1 ONLY when the caller explicitly
    # opted in via allowed_hostnames. Rationale: without this carve-out we
    # could not talk to the local Copilot CLI server or the loopback
    # Paperclip instance. With it, the allow-list becomes the single
    # authority on what "local" means.
    if not safe and allowed_hostnames is not None and hostname.lower() in {
        "localhost", "127.0.0.1", "::1"
    }:
        safe = resolved

    if not safe:
        raise SSRFBlocked(
            f"All resolved IPs for {hostname} are in private/reserved ranges"
        )

    use_tls = parsed.scheme == "https"
    # SNI only for hostnames, not for IP literals. Rationale: matches TS.
    try:
        ipaddress.ip_address(hostname)
        tls_servername = None
    except ValueError:
        tls_servername = hostname if use_tls else None

    return ValidatedFetchTarget(
        parsed_url=tuple(parsed),
        resolved_address=safe[0],
        host_header=parsed.netloc,
        tls_servername=tls_servername,
        use_tls=use_tls,
    )
