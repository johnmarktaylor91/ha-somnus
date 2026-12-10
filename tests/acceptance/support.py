"""Drive HA using config entries, registries, time events and services."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from somnus_fake.pytest_plugin import RunningFakePad

DOMAIN = "somnus"
MAC = "cc:ba:97:aa:bb:84"


async def setup_pad(
    hass: HomeAssistant,
    pad: RunningFakePad,
    mode: str = "single",
    unique_id: str | None = None,
) -> ConfigEntry:
    pad.pad.single_zone = mode == "single"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Somnus Sleep Pad",
        data={"host": pad.host, "port": pad.port},
        options={"zone_mode": mode},
        unique_id=unique_id,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


def entities(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, str]:
    rows = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    return {row.unique_id: row.entity_id for row in rows}


def entity_state(hass: HomeAssistant, entry: ConfigEntry, suffix: str) -> State:
    entity_id = entities(hass, entry)[f"{entry.entry_id}_{suffix}"]
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state


async def climate(hass: HomeAssistant, entry: ConfigEntry, service: str, **fields: Any) -> None:
    entity_id = entity_state(hass, entry, "side0_climate").entity_id
    await hass.services.async_call(
        "climate", service, {"entity_id": entity_id, **fields}, blocking=True
    )


def start_poll(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    # Advance before dispatch: a timer can start a connection timeout eagerly.
    before = hass.loop.time()
    elapsed = timedelta(seconds=31)
    freezer.move_to(dt_util.utcnow() + elapsed)
    # Some loop policies use real monotonic time even with a frozen wall clock.
    remaining = max(0.0, elapsed.total_seconds() - (hass.loop.time() - before))
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=remaining))


async def poll(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    start_poll(hass, freezer)
    await hass.async_block_till_done(wait_background_tasks=True)
