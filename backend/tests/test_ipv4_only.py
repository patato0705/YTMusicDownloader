"""
Without an IPv6 route (Docker's default bridge network), downloads use IPv4
only, so a timeout shows as one instead of yt-dlp's last error, "Network
is unreachable" from the IPv6 attempt. With a route, nothing changes.

Both switches are checked: yt-dlp's source_address, and urllib3 resolving
IPv4 only, which a urllib3 update renaming HAS_IPV6 would silently undo.
"""
from __future__ import annotations

import errno
import socket
from pathlib import Path

import pytest
import urllib3.util.connection

from backend.downloader import core


class _Probe:
    """An IPv6 UDP socket whose connect() finds a route or not."""

    def __init__(self, route: bool):
        self.route = route

    def __call__(self, family, kind):
        assert family == socket.AF_INET6
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def connect(self, address):
        if not self.route:
            raise OSError(errno.ENETUNREACH, "Network is unreachable")


@pytest.fixture
def ipv6(monkeypatch):
    """ipv6(route) -> the yt-dlp options, as a download worker would build them."""
    monkeypatch.setattr(urllib3.util.connection, "HAS_IPV6", True)

    def options(route: bool) -> dict:
        core._ipv4_only.cache_clear()
        monkeypatch.setattr(core.socket, "socket", _Probe(route))
        return core._ydl_options(Path("/tmp/job"), "/tmp/cookies.txt")

    yield options
    core._ipv4_only.cache_clear()


def test_no_ipv6_route_means_ipv4_only(ipv6):
    assert ipv6(route=False)["source_address"] == "0.0.0.0"
    assert urllib3.util.connection.allowed_gai_family() == socket.AF_INET


def test_ipv6_route_changes_nothing(ipv6):
    assert "source_address" not in ipv6(route=True)
    assert urllib3.util.connection.allowed_gai_family() == socket.AF_UNSPEC
