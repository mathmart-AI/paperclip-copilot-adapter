"""Tests for ssrf_guard. Run with: pytest tests/test_ssrf_guard.py -v"""
from __future__ import annotations

import socket
from unittest import mock

import pytest

from copilot_adapter.ssrf_guard import (
    SSRFBlocked,
    _is_private_ip,
    validate_and_resolve_fetch_url,
)


class TestIsPrivateIP:
    # Rationale for each test: one per CVE class. A regression here is
    # a critical vulnerability, so we over-test.

    @pytest.mark.parametrize("ip", [
        "10.0.0.1", "10.255.255.255",
        "172.16.0.1", "172.31.255.255",
        "192.168.0.1", "192.168.1.100",
        "127.0.0.1", "127.255.255.255",
        "169.254.169.254",  # AWS/GCP metadata
        "169.254.170.2",    # AWS ECS task metadata
        "0.0.0.0",
    ])
    def test_ipv4_private_blocked(self, ip: str) -> None:
        assert _is_private_ip(ip) is True

    @pytest.mark.parametrize("ip", [
        "8.8.8.8", "1.1.1.1", "140.82.121.4",  # github.com
        "172.15.0.1",  # just outside 172.16-31
        "172.32.0.1",
        "11.0.0.1",
        "193.0.0.1",
    ])
    def test_ipv4_public_allowed(self, ip: str) -> None:
        assert _is_private_ip(ip) is False

    @pytest.mark.parametrize("ip", [
        "::1",
        "fc00::1", "fd12:3456:789a::1",  # ULA
        "fe80::1",                        # link-local
        "::",
    ])
    def test_ipv6_private_blocked(self, ip: str) -> None:
        assert _is_private_ip(ip) is True

    def test_ipv4_mapped_ipv6_unwrapped(self) -> None:
        # ::ffff:127.0.0.1 must be detected as loopback.
        # This is the specific CVE-class the TS reference worries about.
        assert _is_private_ip("::ffff:127.0.0.1") is True
        assert _is_private_ip("::ffff:169.254.169.254") is True

    def test_invalid_ip_denied_by_default(self) -> None:
        # Defense in depth: unparseable input must fail closed.
        assert _is_private_ip("not-an-ip") is True
        assert _is_private_ip("") is True


class TestValidateAndResolveFetchUrl:

    def test_rejects_non_http_protocols(self) -> None:
        for url in [
            "file:///etc/passwd",
            "gopher://evil.com/",
            "ftp://evil.com/",
            "data:text/plain,hi",
        ]:
            with pytest.raises(SSRFBlocked, match="protocol"):
                validate_and_resolve_fetch_url(url)

    def test_rejects_malformed_url(self) -> None:
        with pytest.raises(SSRFBlocked):
            validate_and_resolve_fetch_url("not a url")

    def test_blocks_private_ip_in_hostname_direct(self) -> None:
        # Attacker directly passes 10.x.x.x — getaddrinfo returns the
        # literal back and we must block it.
        with pytest.raises(SSRFBlocked, match="private|reserved"):
            validate_and_resolve_fetch_url("http://10.0.0.1/admin")

    def test_blocks_aws_metadata(self) -> None:
        with pytest.raises(SSRFBlocked, match="private|reserved"):
            validate_and_resolve_fetch_url(
                "http://169.254.169.254/latest/meta-data/"
            )

    def test_blocks_when_dns_resolves_to_private(self) -> None:
        # Simulate an attacker-controlled DNS name pointing at a private
        # IP. This is the single most important test in the file.
        with mock.patch(
            "copilot_adapter.ssrf_guard._resolve_with_timeout",
            return_value=["10.0.0.5"],
        ):
            with pytest.raises(SSRFBlocked, match="private|reserved"):
                validate_and_resolve_fetch_url("http://attacker.example/")

    def test_pins_first_safe_ip_mixed_results(self) -> None:
        # Multi-homed target: some IPs private, some public.
        # Rationale: TS reference filters rather than rejects — match it.
        with mock.patch(
            "copilot_adapter.ssrf_guard._resolve_with_timeout",
            return_value=["10.0.0.5", "140.82.121.4"],
        ):
            target = validate_and_resolve_fetch_url("http://mixed.example/")
            assert target.resolved_address == "140.82.121.4"

    def test_allow_list_rejects_unlisted_host(self) -> None:
        # Adapter allow-list enforcement: even a perfectly public
        # hostname must be rejected if not in the list.
        with pytest.raises(SSRFBlocked, match="allow-list"):
            validate_and_resolve_fetch_url(
                "https://evil.example/", allowed_hostnames=["github.com"]
            )

    def test_allow_list_accepts_localhost(self) -> None:
        # Loopback carve-out only triggers when the hostname is in the
        # allow-list — otherwise localhost is blocked like any other
        # private IP.
        target = validate_and_resolve_fetch_url(
            "http://localhost:3100/api/heartbeat",
            allowed_hostnames=["localhost"],
        )
        assert target.resolved_address in ("127.0.0.1", "::1")

    def test_localhost_blocked_without_allow_list(self) -> None:
        # Without an explicit allow-list saying "localhost is OK", it
        # must be blocked (it's a private address).
        with pytest.raises(SSRFBlocked):
            validate_and_resolve_fetch_url("http://localhost:3100/")

    def test_dns_timeout_raises(self) -> None:
        with mock.patch(
            "copilot_adapter.ssrf_guard._resolve_with_timeout",
            side_effect=socket.timeout("timeout"),
        ):
            with pytest.raises(SSRFBlocked, match="timed out"):
                validate_and_resolve_fetch_url("https://slow.example/")
