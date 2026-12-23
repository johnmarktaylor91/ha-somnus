"""Repairs notice for a pad that has been out of contact for an hour."""

from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.somnus.availability import async_note_failed_poll, unreachable_issue_id
from custom_components.somnus.const import CONF_ZONE_MODE, DEFAULT_NAME, DOMAIN
from custom_components.somnus.somnus_local import Side, ZoneMode
from somnus_fake.pytest_plugin import RunningFakePad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


def _entry(hass: HomeAssistant, fake_pad: RunningFakePad) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    entry.add_to_hass(hass)
    return entry


def _notice(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, unreachable_issue_id(entry.entry_id))


async def _poll_at(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, entry: MockConfigEntry, minutes: float
) -> None:
    """Move the clock on and poll once."""
    freezer.tick(timedelta(minutes=minutes))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def test_notice_after_an_hour_and_cleared_on_recovery(
    hass: HomeAssistant, fake_pad: RunningFakePad, freezer: FrozenDateTimeFactory
) -> None:
    """No notice before 60 minutes, a notice from then on, none once the pad answers."""
    entry = _entry(hass, fake_pad)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await fake_pad.stop()
    await _poll_at(hass, freezer, entry, 1)
    await _poll_at(hass, freezer, entry, 59)
    assert _notice(hass, entry) is None
    await _poll_at(hass, freezer, entry, 1)
    notice = _notice(hass, entry)
    assert notice is not None
    assert notice.translation_placeholders == {"entry": DEFAULT_NAME}
    assert notice.is_fixable is False

    await fake_pad.restart()
    await _poll_at(hass, freezer, entry, 1)
    assert _notice(hass, entry) is None


async def test_contact_restarts_the_hour(
    hass: HomeAssistant, fake_pad: RunningFakePad, freezer: FrozenDateTimeFactory
) -> None:
    """Two outages of 40 minutes do not add up to a notice."""
    entry = _entry(hass, fake_pad)
    assert await hass.config_entries.async_setup(entry.entry_id)
    for _ in range(2):
        await fake_pad.stop()
        await _poll_at(hass, freezer, entry, 1)
        await _poll_at(hass, freezer, entry, 40)
        assert _notice(hass, entry) is None
        await fake_pad.restart()
        await _poll_at(hass, freezer, entry, 1)


async def test_answered_command_clears_the_notice(
    hass: HomeAssistant, fake_pad: RunningFakePad, freezer: FrozenDateTimeFactory
) -> None:
    """A command that the pad answers counts as contact."""
    entry = _entry(hass, fake_pad)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await fake_pad.stop()
    await _poll_at(hass, freezer, entry, 1)
    await _poll_at(hass, freezer, entry, 61)
    assert _notice(hass, entry) is not None
    await fake_pad.restart()
    await entry.runtime_data.async_set_power(Side.ZONE_1, True)
    assert _notice(hass, entry) is None


async def test_notice_for_a_pad_offline_since_startup_clears_on_unload(
    hass: HomeAssistant, fake_pad: RunningFakePad, freezer: FrozenDateTimeFactory
) -> None:
    """Setup retries keep one clock although each retry builds a new coordinator."""
    entry = _entry(hass, fake_pad)
    await fake_pad.stop()
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert _notice(hass, entry) is None
    freezer.tick(timedelta(minutes=61))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert _notice(hass, entry) is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert _notice(hass, entry) is None


async def test_failed_poll_after_unload_starts_no_clock(
    hass: HomeAssistant, fake_pad: RunningFakePad, freezer: FrozenDateTimeFactory
) -> None:
    """A poll that ends after the entry was unloaded is ignored."""
    entry = _entry(hass, fake_pad)
    assert entry.state is ConfigEntryState.NOT_LOADED
    async_note_failed_poll(hass, entry)
    freezer.tick(timedelta(minutes=61))
    await fake_pad.stop()
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert _notice(hass, entry) is None
