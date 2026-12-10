"""Replacement discovery cards, kept rediscovery keys and the fixed-address advice.

Every HTTP request reaches a loopback fake pad. Identity decisions are not mocked.
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import SOURCE_DHCP
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.discovery_flow import DiscoveryKey
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from test_config_flow import _patch_loopback_host_map

from custom_components.somnus import config_flow
from custom_components.somnus.const import (
    CONF_ZONE_MODE,
    DEFAULT_NAME,
    DOMAIN,
    ISSUE_MULTIPLE_PADS,
)
from somnus_fake.pytest_plugin import RunningFakePad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

MAC_A = "cc:ba:97:00:00:0a"
MAC_B = "cc:ba:97:00:00:0b"
X, Y = "192.0.2.80", "192.0.2.81"


async def _dhcp(hass: HomeAssistant, host: str, mac: str) -> dict[str, Any]:
    """Deliver a DHCP announcement the way Home Assistant's DHCP watcher does."""
    plain = mac.replace(":", "")
    return dict(
        await hass.config_entries.flow.async_init(
            DOMAIN,
            context={
                "source": SOURCE_DHCP,
                "discovery_key": DiscoveryKey(domain="dhcp", key=plain, version=1),
            },
            data=DhcpServiceInfo(ip=host, hostname="somnuslabsleeppad", macaddress=plain),
        )
    )


def _cards(hass: HomeAssistant) -> list[dict[str, Any]]:
    return [dict(card) for card in hass.config_entries.flow.async_progress_by_handler(DOMAIN)]


def _pad_entry(hass: HomeAssistant, host: str, port: int) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={CONF_HOST: host, CONF_PORT: port},
        options={CONF_ZONE_MODE: "single"},
    )
    entry.add_to_hass(hass)
    return entry


def _multiple_pads_issue(hass: HomeAssistant) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_MULTIPLE_PADS)


async def test_newer_observation_replaces_the_older_card(
    hass: HomeAssistant, fake_pad: RunningFakePad, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move of the same MAC leaves one card, for the new address, that can be confirmed."""
    _patch_loopback_host_map(monkeypatch, {X: fake_pad.port, Y: fake_pad.port})
    monkeypatch.setattr(config_flow, "DEFAULT_PORT", fake_pad.port)
    old = await _dhcp(hass, X, MAC_A)
    assert old["step_id"] == "discovery_confirm"

    new = await _dhcp(hass, Y, MAC_A)

    assert new["step_id"] == "discovery_confirm"
    assert new["flow_id"] != old["flow_id"]
    assert [card["flow_id"] for card in _cards(hass)] == [new["flow_id"]]
    with pytest.raises(UnknownFlow):
        await hass.config_entries.flow.async_configure(old["flow_id"], {"zone_mode": "single"})
    result = await hass.config_entries.flow.async_configure(
        new["flow_id"], {CONF_ZONE_MODE: "single"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].data[CONF_HOST] == Y
    assert result["result"].unique_id == MAC_A


async def test_identical_renewal_keeps_the_existing_card(
    hass: HomeAssistant, fake_pad: RunningFakePad, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same MAC at the same address starts no new card and keeps the open one."""
    _patch_loopback_host_map(monkeypatch, {X: fake_pad.port})
    monkeypatch.setattr(config_flow, "DEFAULT_PORT", fake_pad.port)
    card = await _dhcp(hass, X, MAC_A)

    renewal = await _dhcp(hass, X, MAC_A)

    assert renewal["type"] is FlowResultType.ABORT
    assert renewal["reason"] == "already_in_progress"
    assert [open_card["flow_id"] for open_card in _cards(hass)] == [card["flow_id"]]


async def test_other_pads_cards_are_left_alone(
    hass: HomeAssistant, fake_pad: RunningFakePad, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A newer observation of one MAC does not abort the card of a different MAC."""
    _patch_loopback_host_map(monkeypatch, {X: fake_pad.port, Y: fake_pad.port})
    monkeypatch.setattr(config_flow, "DEFAULT_PORT", fake_pad.port)
    card_b = await _dhcp(hass, X, MAC_B)

    card_a = await _dhcp(hass, Y, MAC_A)

    assert {card["flow_id"] for card in _cards(hass)} == {card_b["flow_id"], card_a["flow_id"]}


async def test_adopting_a_manual_entry_keeps_no_dhcp_discovery_key(
    hass: HomeAssistant, fake_pad: RunningFakePad, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DHCP assigning a MAC to a manual entry keeps no DHCP discovery key."""
    _patch_loopback_host_map(monkeypatch, {X: fake_pad.port})
    entry = _pad_entry(hass, X, fake_pad.port)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    monkeypatch.setattr(config_flow, "DEFAULT_PORT", fake_pad.port)

    result = await _dhcp(hass, X, MAC_A)
    await hass.async_block_till_done()

    assert result["reason"] == "already_configured"
    assert entry.unique_id == MAC_A
    assert "dhcp" not in entry.discovery_keys


async def test_moving_a_known_pad_keeps_no_dhcp_discovery_key(
    hass: HomeAssistant, fake_pad: RunningFakePad, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DHCP moving an unpaused pad keeps no DHCP discovery key."""
    _patch_loopback_host_map(monkeypatch, {X: fake_pad.port, Y: fake_pad.port})
    monkeypatch.setattr(config_flow, "DEFAULT_PORT", fake_pad.port)
    entry = _pad_entry(hass, X, fake_pad.port)
    hass.config_entries.async_update_entry(entry, unique_id=MAC_A)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert "dhcp" not in entry.discovery_keys

    moved = await _dhcp(hass, Y, MAC_A)
    await hass.async_block_till_done()

    assert moved["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == Y
    assert "dhcp" not in entry.discovery_keys


async def test_fixed_address_advice_follows_the_number_of_pads(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """The Repairs notice exists with two entries, not with one, and goes with the second."""
    first = _pad_entry(hass, fake_pad.host, fake_pad.port)
    assert await hass.config_entries.async_setup(first.entry_id)
    await hass.async_block_till_done()
    assert _multiple_pads_issue(hass) is None

    second = _pad_entry(hass, "127.0.0.1", 1)
    assert await hass.config_entries.async_setup(second.entry_id) is False
    await hass.async_block_till_done()
    issue = _multiple_pads_issue(hass)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.is_fixable is False
    assert issue.translation_key == ISSUE_MULTIPLE_PADS

    await hass.config_entries.async_remove(second.entry_id)
    await hass.async_block_till_done()
    assert _multiple_pads_issue(hass) is None
    assert first.entry_id in {entry.entry_id for entry in hass.config_entries.async_entries(DOMAIN)}


async def test_fixed_address_advice_appears_at_startup_for_stored_entries(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """Entries already stored when Home Assistant starts raise the notice at setup."""
    first = _pad_entry(hass, fake_pad.host, fake_pad.port)
    _pad_entry(hass, "127.0.0.1", 1)
    assert await hass.config_entries.async_setup(first.entry_id)
    await hass.async_block_till_done()
    assert _multiple_pads_issue(hass) is not None


async def test_ignored_entries_do_not_count_as_pads(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """An ignored discovery is not a pad, so it does not raise the notice."""
    first = _pad_entry(hass, fake_pad.host, fake_pad.port)
    MockConfigEntry(domain=DOMAIN, title="ignored", data={}, source="ignore").add_to_hass(hass)
    assert await hass.config_entries.async_setup(first.entry_id)
    await hass.async_block_till_done()
    assert _multiple_pads_issue(hass) is None
