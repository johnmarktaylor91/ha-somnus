"""Discovery of pads that announce themselves under their Wi-Fi firmware's default name."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from unittest.mock import patch

from homeassistant.config_entries import SOURCE_DHCP, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.somnus import config_flow
from custom_components.somnus.const import (
    CONF_ADDRESS_SUSPENDED,
    CONF_ZONE_MODE,
    DEFAULT_NAME,
    DOMAIN,
)
from custom_components.somnus.somnus_local import ZoneMode
from somnus_fake.pytest_plugin import RunningFakePad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

MAC = "ccba97aabb84"
FORMATTED_MAC = "cc:ba:97:aa:bb:84"


@pytest.fixture(autouse=True)
def _fake_default_port(fake_pad: RunningFakePad) -> Iterator[None]:
    """Treat the fake pad's port as the default Local API port."""
    with patch.object(config_flow, "DEFAULT_PORT", fake_pad.port):
        yield


async def _announce(
    hass: HomeAssistant, host: str, hostname: str = "mpy-esp32s3"
) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_DHCP},
        data=DhcpServiceInfo(ip=host, hostname=hostname, macaddress=MAC),
    )


def _entry(hass: HomeAssistant, fake_pad: RunningFakePad, unique_id: str | None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
        unique_id=unique_id,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.parametrize("hostname", ["mpy-esp32s3", "MPY-ESP32S3"])
async def test_real_pad_is_offered(
    hass: HomeAssistant, fake_pad: RunningFakePad, hostname: str
) -> None:
    """A device with the default name that answers as a pad gets a discovery card."""
    result = await _announce(hass, fake_pad.host, hostname)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"


async def test_unrelated_device_is_ignored(hass: HomeAssistant, fake_pad: RunningFakePad) -> None:
    """A device with the default name that is not a pad gets no card and pauses nothing."""
    entry = _entry(hass, fake_pad, "cc:ba:97:00:00:01")
    await fake_pad.stop()
    result = await _announce(hass, fake_pad.host)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_somnus"
    assert CONF_ADDRESS_SUSPENDED not in entry.data
    assert hass.config_entries.flow.async_progress() == []


async def test_known_pad_needs_no_check(hass: HomeAssistant, fake_pad: RunningFakePad) -> None:
    """A configured pad is recognized by its MAC address even while its API is down."""
    _entry(hass, fake_pad, FORMATTED_MAC)
    await fake_pad.stop()
    result = await _announce(hass, fake_pad.host)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_manually_added_pad_gains_its_mac(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """A pad added by IP address is tied to its MAC, so later address changes are followed."""
    entry = _entry(hass, fake_pad, None)
    result = await _announce(hass, fake_pad.host)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.unique_id == FORMATTED_MAC


async def test_newer_announcement_wins_over_a_slow_check(
    hass: HomeAssistant, fake_pad: RunningFakePad, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older announcement whose check finishes last is dropped."""
    started, release = asyncio.Event(), asyncio.Event()
    real_validate = config_flow._async_validate_pad

    async def _slow_first(h: HomeAssistant, host: str, port: int) -> str | None:
        if not started.is_set():
            started.set()
            await asyncio.wait_for(release.wait(), 5)
        return await real_validate(h, host, port)

    monkeypatch.setattr(config_flow, "_async_validate_pad", _slow_first)
    older = asyncio.create_task(_announce(hass, fake_pad.host))
    await asyncio.wait_for(started.wait(), 5)
    newer = await _announce(hass, fake_pad.host, "somnuslabsleeppad")
    release.set()
    older_result = await older
    assert newer["type"] is FlowResultType.FORM
    assert older_result["type"] is FlowResultType.ABORT
    assert older_result["reason"] == "discovery_outdated"
