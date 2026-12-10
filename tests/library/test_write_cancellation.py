"""Cancelling outstanding writes in the somnus_local client."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from aiohttp import ClientSession, TCPConnector
import pytest

from custom_components.somnus.somnus_local import Side, SomnusClient, SomnusWriteCancelledError
from somnus_fake.pytest_plugin import RunningFakePad

type _Gate = tuple[asyncio.Event, asyncio.Event]


@pytest.fixture
def connection_gate(monkeypatch: pytest.MonkeyPatch) -> _Gate:
    """Pause every new connection attempt before any socket is established."""
    connecting, release = asyncio.Event(), asyncio.Event()
    original: Callable[..., Awaitable[Any]] = TCPConnector._create_connection

    async def delayed(self: TCPConnector, req: Any, traces: Any, timeout: Any) -> Any:
        connecting.set()
        await release.wait()
        return await original(self, req, traces, timeout)

    monkeypatch.setattr(TCPConnector, "_create_connection", delayed)
    return connecting, release


@pytest.fixture
async def client(fake_pad: RunningFakePad) -> AsyncIterator[SomnusClient]:
    """A client with its own session, so each test starts without a pooled connection."""
    async with ClientSession() as session:
        yield SomnusClient(fake_pad.host, fake_pad.port, session=session)


def _posts(fake_pad: RunningFakePad) -> list[str]:
    return [r.path for r in fake_pad.pad.requests if r.method == "POST"]


async def test_cancelled_write_raises_and_never_reaches_the_pad(
    fake_pad: RunningFakePad, client: SomnusClient, connection_gate: _Gate
) -> None:
    """A write still waiting for its connection is cancelled and raises, sending nothing."""
    connecting, release = connection_gate
    write = asyncio.create_task(client.set_power({Side.ZONE_1: True}))
    await asyncio.wait_for(connecting.wait(), 3)
    client.cancel_pending_writes()
    with pytest.raises(SomnusWriteCancelledError):
        await write
    release.set()
    await asyncio.sleep(0)
    assert _posts(fake_pad) == []
    assert not client._write_tasks


async def test_cancelled_write_releases_the_client_lock(
    fake_pad: RunningFakePad, client: SomnusClient, connection_gate: _Gate
) -> None:
    """After a cancelled write the next request is served normally."""
    connecting, release = connection_gate
    write = asyncio.create_task(client.set_target_temperature({Side.ZONE_1: 20.0}))
    await asyncio.wait_for(connecting.wait(), 3)
    client.cancel_pending_writes()
    with pytest.raises(SomnusWriteCancelledError):
        await write
    release.set()
    state = await client.set_power({Side.ZONE_1: True})
    assert state.zone(Side.ZONE_1).is_on
    assert _posts(fake_pad) == ["/api/power"]


async def test_caller_cancellation_is_not_reported_as_a_cancelled_write(
    client: SomnusClient, connection_gate: _Gate
) -> None:
    """Cancelling the awaiting caller still raises CancelledError and clears the task set."""
    connecting, _release = connection_gate
    write = asyncio.create_task(client.set_power({Side.ZONE_1: True}))
    await asyncio.wait_for(connecting.wait(), 3)
    write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await write
    assert not client._write_tasks


async def test_cancel_pending_writes_leaves_reads_running(
    client: SomnusClient, connection_gate: _Gate
) -> None:
    """Only mutating requests are cancelled; a read in flight completes."""
    connecting, release = connection_gate
    read = asyncio.create_task(client.get_state())
    await asyncio.wait_for(connecting.wait(), 3)
    client.cancel_pending_writes()
    release.set()
    state = await read
    assert state.zone(Side.ZONE_1) is not None
