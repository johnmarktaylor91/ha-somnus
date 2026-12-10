"""Prove the opt-in hooks used by the acceptance tests."""

import asyncio

from aiohttp import ClientSession

from somnus_fake.pytest_plugin import RunningFakePad


async def test_state_body_override_and_reset(fake_pad: RunningFakePad) -> None:
    async with ClientSession(fake_pad.base_url) as client:
        fake_pad.pad.state_body = b"bad JSON"
        async with client.get("/api/state") as response:
            assert await response.read() == b"bad JSON"
        fake_pad.pad.state_body = None
        async with client.get("/api/state") as response:
            assert await response.json() == fake_pad.pad.state_json()


async def test_counter_detects_concurrent_reads(fake_pad: RunningFakePad) -> None:
    fake_pad.pad.latency_s = 0.05
    async with ClientSession(fake_pad.base_url) as client:
        responses = await asyncio.gather(client.get("/api/state"), client.get("/api/state"))
        for response in responses:
            response.release()
        assert fake_pad.pad.max_in_flight == 2
        async with client.get("/api/state") as response:
            assert response.status == 200
        assert fake_pad.pad.max_in_flight == 2
