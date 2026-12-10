"""Restart persistence of observed MACs and card cleanup.

Every discovery runs through Home Assistant's real DHCP watcher and loopback fake pads.
Cold-start tests serialize config entries through Home Assistant's storage backend and
reload them into a fresh HomeAssistant instance with empty in-memory state.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import deepcopy
from typing import Any

from aiohttp.test_utils import TestServer
from conftest import real_dhcp_watcher
from homeassistant import loader
from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
import pytest
from pytest_homeassistant_custom_component.common import async_test_home_assistant
from test_config_flow import _patch_loopback_host_map
from test_contested_address import (
    IP,
    MAC_A,
    MAC_B,
    MAC_C,
    PORT,
    Y,
    Z,
    _add_manual_pad,
    _announce,
    _cards,
    _confirm_card,
    _open_repair,
    _reconfigure,
)
from test_discovery_prefill_and_cards import _ignore_open_card
from test_stale_discovery import _created, _posts, _turn_on

from custom_components.somnus.const import CONF_ADDRESS_SUSPENDED, CONF_ZONE_MODE, DOMAIN
from custom_components.somnus.diagnostics import async_get_config_entry_diagnostics
from somnus_fake import FakeSomnusPad, build_app
from somnus_fake.pytest_plugin import RunningFakePad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

W = "192.0.2.84"
MAC_D = "cc:ba:97:00:00:0d"
MAC_E = "cc:ba:97:00:00:0e"


async def _snapshot_config_entries(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> dict[str, Any]:
    """Persist hass.config_entries through HA's storage serializer and return a deep copy."""
    manager = hass.config_entries
    await manager._store.async_save(manager._data_to_save())
    return deepcopy(hass_storage)


@asynccontextmanager
async def _fresh_ha_from_storage(
    hass_storage: dict[str, Any], saved: dict[str, Any]
) -> AsyncIterator[tuple[HomeAssistant, Any]]:
    """Start a fresh HomeAssistant instance from saved config-entry storage with a real watcher."""
    hass_storage.clear()
    hass_storage.update(deepcopy(saved))
    loop = asyncio.get_running_loop()
    async with async_test_home_assistant(loop, load_registries=True) as fresh:
        fresh.data.pop(loader.DATA_CUSTOM_COMPONENTS, None)
        await fresh.config_entries.async_initialize()
        with real_dhcp_watcher(fresh) as fresh_watcher:
            try:
                yield fresh, fresh_watcher
            finally:
                loaded = [
                    entry
                    for entry in fresh.config_entries.async_entries()
                    if entry.state is ConfigEntryState.LOADED
                ]
                for entry in loaded:
                    await fresh.config_entries.async_unload(entry.entry_id)
                await fresh.async_stop(force=True)


@pytest.mark.parametrize("flow", ["manual", "reconfigure", "repairs"])
async def test_observed_mac_survives_restart_across_owner_flows(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
    flow: str,
) -> None:
    """Held-MAC evidence from manual add, Reconfigure, or Repairs survives HA restart."""
    routes: dict[str, int] = {IP: fake_pad.port, Y: fake_pad.port}
    _patch_loopback_host_map(monkeypatch, routes)

    if flow != "manual":
        entry = _created(dict(await _add_manual_pad(hass, IP)))
        assert entry.unique_id is None

    await _announce(hass, dhcp_watcher, Y, MAC_A)
    ignored = await _ignore_open_card(hass, "Earlier ignored pad")
    assert ignored.source == SOURCE_IGNORE
    assert ignored.unique_id == MAC_A

    if flow == "manual":
        entry = _created(dict(await _add_manual_pad(hass, Y)))
    elif flow == "reconfigure":
        del routes[IP]
        result = await _reconfigure(hass, entry, Y)
        assert (result["type"], result["reason"]) == (
            FlowResultType.ABORT,
            "reconfigure_successful",
        )
    else:
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        assert entry.state is ConfigEntryState.SETUP_RETRY
        await _announce(hass, dhcp_watcher, Y, MAC_A)
        manager, menu = await _open_repair(hass, entry.entry_id)
        form = await manager.async_configure(menu["flow_id"], {"next_step_id": "enter_address"})
        done = await manager.async_configure(form["flow_id"], {CONF_HOST: Y, CONF_PORT: PORT})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert done["type"] is FlowResultType.CREATE_ENTRY

    assert entry.unique_id is None
    assert entry.state is ConfigEntryState.LOADED

    # Diagnostics never leak the persisted observed MAC or IP.
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert MAC_A not in str(diag)
    assert Y not in str(diag)

    saved = await _snapshot_config_entries(hass, hass_storage)
    assert len(saved["core.config_entries"]["data"]["entries"]) == 2

    replacement = FakeSomnusPad()
    async with (
        TestServer(build_app(replacement), host=fake_pad.host) as server_b,
        _fresh_ha_from_storage(hass_storage, saved) as (fresh, fresh_watcher),
    ):
        fresh_routes = {Y: fake_pad.port, Z: fake_pad.port}
        _patch_loopback_host_map(monkeypatch, fresh_routes)

        (restored,) = fresh.config_entries.async_entries(DOMAIN, include_ignore=False)
        (restored_ignored,) = [
            e for e in fresh.config_entries.async_entries(DOMAIN) if e.source == SOURCE_IGNORE
        ]
        assert restored.unique_id is None
        assert restored.data[CONF_HOST] == Y
        assert restored_ignored.unique_id == MAC_A

        assert await fresh.config_entries.async_setup(restored.entry_id)
        await fresh.async_block_till_done(wait_background_tasks=True)
        assert restored.state is ConfigEntryState.LOADED

        fresh_routes[Y] = server_b.port
        replacement.requests.clear()
        await _announce(fresh, fresh_watcher, Y, MAC_B)

        assert restored.state is ConfigEntryState.SETUP_RETRY
        assert restored.data[CONF_ADDRESS_SUSPENDED] is True
        assert restored.unique_id is None
        assert restored_ignored.unique_id == MAC_A
        assert replacement.requests == []
        assert _posts(replacement) == []

        # Owner can recover pad A at Z after removing the old entry and ignored entry.
        await fresh.config_entries.async_remove(restored.entry_id)
        await fresh.config_entries.async_remove(restored_ignored.entry_id)
        await fresh.async_block_till_done(wait_background_tasks=True)
        await _announce(fresh, fresh_watcher, Z, MAC_A)
        recovered = _created(dict(await _add_manual_pad(fresh, Z)))
        assert recovered.unique_id == MAC_A
        assert recovered.state is ConfigEntryState.LOADED
        fake_pad.pad.requests.clear()
        await _turn_on(fresh, recovered)
        assert _posts(fake_pad.pad) == ["/api/power"]
        assert replacement.requests == []


async def test_evidence_replaced_on_rebind_and_cleared_on_mac_claim(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rebind replaces persisted evidence atomically; gaining a MAC clears it."""
    pad_b, pad_c = FakeSomnusPad(), FakeSomnusPad()
    async with (
        TestServer(build_app(pad_b), host=fake_pad.host) as server_b,
        TestServer(build_app(pad_c), host=fake_pad.host) as server_c,
    ):
        routes = {IP: fake_pad.port, Y: server_b.port, Z: fake_pad.port}
        _patch_loopback_host_map(monkeypatch, routes)

        # Ignore MAC_A at IP and MAC_B at Y.
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        ignored_a = await _ignore_open_card(hass, "Ignored A")
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        await _ignore_open_card(hass, "Ignored B")

        # Bind manual entry at IP (retains MAC_A), then reconfigure to Y (replaces with MAC_B).
        entry = _created(dict(await _add_manual_pad(hass, IP)))
        assert entry.unique_id is None
        res = await _reconfigure(hass, entry, Y)
        assert res["reason"] == "reconfigure_successful"
        assert entry.unique_id is None

        saved = await _snapshot_config_entries(hass, hass_storage)
        async with _fresh_ha_from_storage(hass_storage, saved) as (fresh, fresh_watcher):
            fresh_routes = {Y: server_b.port, Z: fake_pad.port}
            _patch_loopback_host_map(monkeypatch, fresh_routes)
            (restored,) = fresh.config_entries.async_entries(DOMAIN, include_ignore=False)
            assert await fresh.config_entries.async_setup(restored.entry_id)
            await fresh.async_block_till_done(wait_background_tasks=True)

            # A different pad C at Y pauses restored (proving MAC_B replaced MAC_A).
            fresh_routes[Y] = server_c.port
            pad_c.requests.clear()
            await _announce(fresh, fresh_watcher, Y, MAC_C)
            assert restored.state is ConfigEntryState.SETUP_RETRY
            assert pad_c.requests == []

            # Rebind restored to Z where unheld MAC_D is observed: entry gains MAC_D and clears
            # persisted observed_macs.
            await _announce(fresh, fresh_watcher, Z, MAC_D)
            rebound = await _reconfigure(fresh, restored, Z)
            assert rebound["reason"] == "reconfigure_successful"
            assert restored.unique_id == MAC_D
            assert set(restored.data) == {CONF_HOST, CONF_PORT}

        # Also check DHCP adoption clears persisted observed_macs when the ignored entry is
        # removed and the same observed MAC re-announces on a fresh restart.
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_adopt = _created(dict(await _add_manual_pad(hass, IP)))
        assert entry_adopt.unique_id is None
        assert entry_adopt.data[CONF_HOST] == IP
        await hass.config_entries.async_remove(ignored_a.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        saved_adopt = await _snapshot_config_entries(hass, hass_storage)
        async with _fresh_ha_from_storage(hass_storage, saved_adopt) as (fresh2, fresh_watcher2):
            _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port, Y: server_b.port})
            restored_adopt = next(
                e
                for e in fresh2.config_entries.async_entries(DOMAIN, include_ignore=False)
                if e.data[CONF_HOST] == IP
            )
            assert await fresh2.config_entries.async_setup(restored_adopt.entry_id)
            await fresh2.async_block_till_done(wait_background_tasks=True)
            await _announce(fresh2, fresh_watcher2, IP, MAC_A)
            assert restored_adopt.unique_id == MAC_A
            assert set(restored_adopt.data) == {CONF_HOST, CONF_PORT}


async def test_owner_commit_dismisses_occupied_address_cards_and_keeps_others(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Committing an entry to an address dismisses cards there and preserves other cards."""
    _patch_loopback_host_map(
        monkeypatch, {IP: fake_pad.port, Y: fake_pad.port, Z: fake_pad.port, W: fake_pad.port}
    )

    # Confirm A at IP, then open cards for B at Y and C at Z.
    await _announce(hass, dhcp_watcher, IP, MAC_A)
    entry_a = await _confirm_card(hass)
    await _announce(hass, dhcp_watcher, Y, MAC_B)
    await _announce(hass, dhcp_watcher, Z, MAC_C)
    cards_before = {card["context"]["unique_id"]: card for card in _cards(hass)}
    assert set(cards_before) == {MAC_B, MAC_C}

    # Reconfiguring identified entry A to Y keeps A's MAC, dismisses B's card at Y, keeps C at Z.
    result = await _reconfigure(hass, entry_a, Y)
    assert (result["type"], result["reason"]) == (
        FlowResultType.ABORT,
        "reconfigure_successful",
    )
    assert entry_a.unique_id == MAC_A
    remaining = _cards(hass)
    assert [card["context"]["unique_id"] for card in remaining] == [MAC_C]
    with pytest.raises(UnknownFlow):
        await hass.config_entries.flow.async_configure(
            cards_before[MAC_B]["flow_id"], {CONF_ZONE_MODE: "single"}
        )

    # Confirming C's card at Z does not self-abort and leaves a card for D at W untouched.
    await _announce(hass, dhcp_watcher, W, MAC_D)
    cards_two = {card["context"]["unique_id"]: card for card in _cards(hass)}
    assert set(cards_two) == {MAC_C, MAC_D}
    confirm_c = await hass.config_entries.flow.async_configure(
        cards_two[MAC_C]["flow_id"], {CONF_ZONE_MODE: "single"}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert confirm_c["type"] is FlowResultType.CREATE_ENTRY
    assert [card["context"]["unique_id"] for card in _cards(hass)] == [MAC_D]

    # Moving a paused entry via Repairs enter_address to W dismisses D's card at W.
    await _announce(hass, dhcp_watcher, Y, MAC_E)
    assert entry_a.state is ConfigEntryState.SETUP_RETRY
    manager, menu = await _open_repair(hass, entry_a.entry_id)
    form = await manager.async_configure(menu["flow_id"], {"next_step_id": "enter_address"})
    done = await manager.async_configure(form["flow_id"], {CONF_HOST: W, CONF_PORT: PORT})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert entry_a.unique_id == MAC_A
    assert entry_a.data[CONF_HOST] == W
    assert _cards(hass) == []
