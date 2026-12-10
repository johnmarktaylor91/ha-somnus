"""Stale discovery cards, DHCP ordering and writes still connecting.

Every HTTP request reaches a loopback fake pad. Identity decisions are not mocked.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from typing import Any

from aiohttp import TCPConnector
from aiohttp.test_utils import TestServer
from homeassistant.config_entries import SOURCE_DHCP, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
import pytest
from test_config_flow import _patch_loopback_host_map

from custom_components.somnus import config_flow
from custom_components.somnus.const import CONF_ADDRESS_SUSPENDED, DOMAIN
from custom_components.somnus.observations import (
    current_dhcp_mac,
    current_dhcp_sequence,
    is_current_dhcp_observation,
    record_dhcp_observation,
)
from somnus_fake import FakeSomnusPad, build_app
from somnus_fake.pytest_plugin import RunningFakePad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

MAC_A = "cc:ba:97:00:00:0a"
MAC_B = "cc:ba:97:00:00:0b"


async def _dhcp(hass: HomeAssistant, host: str, mac: str) -> dict[str, Any]:
    return dict(
        await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_DHCP},
            data=DhcpServiceInfo(
                ip=host, hostname="somnuslabsleeppad", macaddress=mac.replace(":", "")
            ),
        )
    )


async def _confirm(hass: HomeAssistant, card: dict[str, Any]) -> dict[str, Any]:
    result = dict(
        await hass.config_entries.flow.async_configure(card["flow_id"], {"zone_mode": "single"})
    )
    await hass.async_block_till_done()
    return result


async def _turn_on(hass: HomeAssistant, entry: ConfigEntry) -> None:
    entity = next(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.domain == "climate"
    )
    await hass.services.async_call("climate", "turn_on", {"entity_id": entity}, blocking=True)


def _posts(pad: FakeSomnusPad) -> list[str]:
    return [r.path for r in pad.requests if r.method == "POST"]


def _created(result: dict[str, Any]) -> ConfigEntry:
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry: ConfigEntry = result["result"]
    return entry


async def test_old_discovery_card_cannot_reclaim_lease(
    hass: HomeAssistant, fake_pad: RunningFakePad, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B taking A's address dismisses A's old card; B alone gets commands."""
    monkeypatch.setattr(config_flow, "DEFAULT_PORT", fake_pad.port)
    old_card = await _dhcp(hass, fake_pad.host, MAC_A)
    assert old_card["step_id"] == "discovery_confirm"
    await fake_pad.stop()
    pad_b = FakeSomnusPad()
    async with TestServer(build_app(pad_b), host=fake_pad.host, port=fake_pad.port):
        current = _created(await _confirm(hass, await _dhcp(hass, fake_pad.host, MAC_B)))
        assert current.unique_id == MAC_B
        assert current.state.value == "loaded"

        with pytest.raises(UnknownFlow):
            await _confirm(hass, old_card)

        assert current.state.value == "loaded"
        assert not current.data.get(CONF_ADDRESS_SUSPENDED)
        assert hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, MAC_A) is None
        await _turn_on(hass, current)
        assert _posts(pad_b) == ["/api/power"]
        assert _posts(fake_pad.pad) == []


async def test_confirmation_checks_currency_before_probing_a_custom_port(
    hass: HomeAssistant, fake_pad: RunningFakePad, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A card that needs a port is also checked for currency before its probe."""
    monkeypatch.setattr(config_flow, "DEFAULT_PORT", fake_pad.port + 1)
    old_card = await _dhcp(hass, fake_pad.host, MAC_A)
    assert old_card["data_schema"] is not None
    assert "port" in old_card["data_schema"].schema
    record_dhcp_observation(hass, MAC_B, (fake_pad.host, config_flow.DEFAULT_PORT))

    late = await hass.config_entries.flow.async_configure(
        old_card["flow_id"], {"port": fake_pad.port, "zone_mode": "single"}
    )

    assert late["type"] is FlowResultType.ABORT
    assert late["reason"] == "discovery_outdated"
    assert _posts(fake_pad.pad) == []


async def test_pending_card_does_not_hide_a_lease_move(
    hass: HomeAssistant, fake_pad: RunningFakePad, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A's open card at X does not stop A's move onto B's address from pausing B."""
    x, y = "192.0.2.10", "192.0.2.11"
    pad_a = FakeSomnusPad()
    async with TestServer(build_app(pad_a), host=fake_pad.host) as original_a:
        _patch_loopback_host_map(monkeypatch, {x: original_a.port, y: fake_pad.port})
        current_b = _created(await _confirm(hass, await _dhcp(hass, y, MAC_B)))
        card_a = await _dhcp(hass, x, MAC_A)
        assert card_a["step_id"] == "discovery_confirm"
        await original_a.close()
        await fake_pad.stop()
        async with TestServer(build_app(pad_a), host=fake_pad.host, port=fake_pad.port):
            update = await _dhcp(hass, y, MAC_A)
            await hass.async_block_till_done()

            assert (update["type"], update["reason"]) == (
                FlowResultType.ABORT,
                "already_configured",
            )
            assert current_b.data[CONF_ADDRESS_SUSPENDED]
            with contextlib.suppress(HomeAssistantError):
                await _turn_on(hass, current_b)
            assert _posts(pad_a) == []

            with pytest.raises(UnknownFlow):
                await _confirm(hass, card_a)
            assert hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, MAC_A) is None


async def test_write_connecting_at_displacement_never_reaches_replacement(
    hass: HomeAssistant, fake_pad: RunningFakePad, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write still opening its connection is cancelled when DHCP suspends its entry."""
    monkeypatch.setattr(config_flow, "DEFAULT_PORT", fake_pad.port)
    controller = _created(await _confirm(hass, await _dhcp(hass, fake_pad.host, MAC_A)))
    assert controller.state.value == "loaded"
    await fake_pad.stop()
    connecting, release = asyncio.Event(), asyncio.Event()
    original: Callable[..., Awaitable[Any]] = TCPConnector._create_connection

    async def delayed(self: TCPConnector, req: Any, traces: Any, timeout: Any) -> Any:
        if req.method == "POST":
            connecting.set()
            await release.wait()
        return await original(self, req, traces, timeout)

    monkeypatch.setattr(TCPConnector, "_create_connection", delayed)
    service = asyncio.create_task(_turn_on(hass, controller))
    try:
        await asyncio.wait_for(connecting.wait(), 3)
        pad_b = FakeSomnusPad()
        async with TestServer(build_app(pad_b), host=fake_pad.host, port=fake_pad.port):
            form = await _dhcp(hass, fake_pad.host, MAC_B)
            assert (form["type"], form["reason"]) == (FlowResultType.ABORT, "already_configured")
            assert controller.data[CONF_ADDRESS_SUSPENDED]
            release.set()
            with pytest.raises(HomeAssistantError) as raised:
                await service
            await hass.async_block_till_done()
            assert raised.value.translation_key == "endpoint_changed"
            assert _posts(pad_b) == []
    finally:
        release.set()
        await asyncio.gather(service, return_exceptions=True)


async def test_repeated_announcement_keeps_a_pending_card_valid(
    hass: HomeAssistant, fake_pad: RunningFakePad, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Renewing the same MAC at the same address does not outdate its card."""
    monkeypatch.setattr(config_flow, "DEFAULT_PORT", fake_pad.port)
    card = await _dhcp(hass, fake_pad.host, MAC_A)
    repeat = await _dhcp(hass, fake_pad.host, MAC_A)
    assert repeat["reason"] == "already_in_progress"

    created = _created(await _confirm(hass, card))

    assert created.unique_id == MAC_A


def test_observation_sequence_rules(hass: HomeAssistant) -> None:
    """The latest observation per MAC and endpoint wins; an identical repeat keeps its number."""
    x, y = ("192.0.2.10", 8080), ("192.0.2.11", 8080)
    assert current_dhcp_sequence(hass, MAC_A, x) is None
    assert current_dhcp_mac(hass, x) is None
    first = record_dhcp_observation(hass, MAC_A, x)
    assert record_dhcp_observation(hass, MAC_A, x) == first
    assert current_dhcp_sequence(hass, MAC_A, x) == first
    assert current_dhcp_mac(hass, x) == MAC_A
    assert is_current_dhcp_observation(hass, MAC_A, x, first)
    other_mac = record_dhcp_observation(hass, MAC_B, x)
    assert other_mac > first
    assert current_dhcp_sequence(hass, MAC_A, x) is None
    assert current_dhcp_mac(hass, x) == MAC_B
    assert not is_current_dhcp_observation(hass, MAC_A, x, first)
    moved = record_dhcp_observation(hass, MAC_B, y)
    assert moved > other_mac
    assert current_dhcp_sequence(hass, MAC_B, x) is None
    assert current_dhcp_mac(hass, x) is None
    assert current_dhcp_sequence(hass, MAC_B, y) == moved
    assert current_dhcp_mac(hass, y) == MAC_B
    assert not is_current_dhcp_observation(hass, MAC_B, x, other_mac)
    assert record_dhcp_observation(hass, MAC_A, x) > moved
