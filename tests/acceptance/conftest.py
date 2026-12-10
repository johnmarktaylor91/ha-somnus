"""Keep acceptance traffic on the fake pad's IPv4 loopback address."""

import pytest
from pytest_socket import socket_allow_hosts


@pytest.fixture(autouse=True)
def loopback_only(socket_enabled: None) -> None:
    socket_allow_hosts(["127.0.0.1"], allow_unix_socket=True)
