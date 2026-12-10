"""Pytest fixtures that run the fake pad on 127.0.0.1 for library and integration tests.

Use with ``pytest_plugins = ["somnus_fake.pytest_plugin"]``. Inside Home Assistant's test
harness, sockets are blocked by default: tests that use ``fake_pad`` also request
``socket_enabled`` (the fixture does this itself).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
from aiohttp.test_utils import TestServer

from .server import FakeSomnusPad, build_app


@dataclass
class RunningFakePad:
    pad: FakeSomnusPad
    server: TestServer
    host: str
    port: int

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    async def stop(self) -> None:
        """Take the pad off the network (the client then sees connection errors)."""
        await self.server.close()

    async def restart(self) -> None:
        """Bring the pad back on the same port with its state intact."""
        self.server = TestServer(build_app(self.pad), host=self.host, port=self.port)
        await self.server.start_server()


@pytest.fixture
async def fake_pad(socket_enabled: None) -> AsyncIterator[RunningFakePad]:
    """A dual-zone fake pad. Set ``fake_pad.pad.single_zone = True`` for single-zone tests."""
    pad = FakeSomnusPad()
    server = TestServer(build_app(pad), host="127.0.0.1")
    await server.start_server()
    running = RunningFakePad(pad=pad, server=server, host="127.0.0.1", port=server.port)
    try:
        yield running
    finally:
        await running.server.close()
