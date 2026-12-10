"""Keep kit transport tests on IPv4 loopback only."""

from __future__ import annotations

import pytest
from pytest_socket import socket_allow_hosts


@pytest.fixture(autouse=True)
def loopback_only(socket_enabled: None) -> None:
    """Allow loopback HTTP/WebSocket fixtures only."""
    socket_allow_hosts(["127.0.0.1"], allow_unix_socket=True)
