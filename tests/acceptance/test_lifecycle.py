"""Scheduled refreshes, repairs, options, and diagnostics."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import json
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant.typing import ClientSessionGenerator

from somnus_fake.pytest_plugin import RunningFakePad
from somnus_fake.server import RecordedRequest

from .support import (
    DOMAIN,
    MAC,
    climate,
    entities,
    entity_state,
    poll,
    setup_pad,
    start_poll,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


@pytest.mark.freeze_time(tick=True, real_asyncio=True)
async def test_disconnect_and_recover(
    hass: HomeAssistant, fake_pad: RunningFakePad, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_pad(hass, fake_pad)
    ids = list(entities(hass, entry).values())
    assert len(ids) == 5
    await fake_pad.stop()
    await poll(hass, freezer)
    assert all(hass.states.get(eid).state == "unavailable" for eid in ids)
    fake_pad.pad.set_current("side0", 21.5)
    await fake_pad.restart()
    await poll(hass, freezer)
    assert all(hass.states.get(eid).state not in {"unknown", "unavailable"} for eid in ids)
    assert float(entity_state(hass, entry, "side0_temperature").state) == 21.5


@pytest.mark.freeze_time(tick=True, real_asyncio=True)
async def test_old_poll_cannot_undo_write(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.somnus.somnus_local import SomnusClient

    delay_delivery = False
    captured, release = asyncio.Event(), asyncio.Event()
    get_state = SomnusClient.get_state

    async def delayed_result(client: SomnusClient) -> Any:
        state = await get_state(client)
        if delay_delivery:
            captured.set()
            await release.wait()
        return state

    # Delay delivery *after* the public client releases its HTTP lock. The poll
    # has read "off"; the subsequent service receives "on" from the actual pad.
    monkeypatch.setattr(SomnusClient, "get_state", delayed_result)
    entry = await setup_pad(hass, fake_pad)
    delay_delivery = True
    fake_pad.pad.latency_s = 0.01
    fake_pad.pad.requests.clear()
    start_poll(hass, freezer)
    try:
        await asyncio.wait_for(captured.wait(), 2)
        write = asyncio.create_task(climate(hass, entry, "turn_on"))
        # A coordinator may serialize the entire poll and write. Release the
        # poll in that case; the same final state and wire order must hold.
        done, _ = await asyncio.wait({write}, timeout=0.5)
        if done:
            await write
            assert entity_state(hass, entry, "side0_climate").state == "heat_cool"
    finally:
        release.set()
    await write
    await hass.async_block_till_done(wait_background_tasks=True)
    assert fake_pad.pad.requests == [
        RecordedRequest("GET", "/api/state", None),
        RecordedRequest("POST", "/api/power", {"side0": {"is_on": True}}),
    ]
    assert entity_state(hass, entry, "side0_climate").state == "heat_cool"


def issues(hass: HomeAssistant, entry: ConfigEntry) -> list[ir.IssueEntry]:
    return [
        issue
        for (domain, issue_id), issue in ir.async_get(hass).issues.items()
        if domain == DOMAIN and entry.entry_id in issue_id
    ]


@pytest.mark.freeze_time(tick=True, real_asyncio=True)
@pytest.mark.parametrize(
    ("kind", "suffix", "severity"),
    [("water_low", "side0_water_low", "warning"), ("device_fault", "fault", "error")],
)
async def test_two_bad_polls_one_clear(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    freezer: FrozenDateTimeFactory,
    kind: str,
    suffix: str,
    severity: str,
) -> None:
    entry = await setup_pad(hass, fake_pad)
    assert not issues(hass, entry)
    assert entity_state(hass, entry, suffix).state == "off"
    for active, expected_issue in [(True, False), (True, True), (False, False)]:
        if kind == "device_fault":
            fake_pad.pad.error = active
        else:
            fake_pad.pad.set_water_low("side0", active)
        await poll(hass, freezer)
        assert entity_state(hass, entry, suffix).state == ("on" if active else "off")
        found = issues(hass, entry)
        if expected_issue:
            assert len(found) == 1 and kind in found[0].issue_id
            assert found[0].severity == severity and found[0].is_fixable is False
        else:
            assert not found


async def test_options_restore_zone_two(hass: HomeAssistant, fake_pad: RunningFakePad) -> None:
    entry = await setup_pad(hass, fake_pad, "dual")
    original = set(entities(hass, entry))
    zone_two = {
        f"{entry.entry_id}_side1_{key}"
        for key in ["climate", "temperature", "target_temperature", "water_low"]
    }
    assert zone_two <= original
    for mode, expected in [("single", original - zone_two), ("dual", original)]:
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        assert flow["type"] == "form"
        result = await hass.config_entries.options.async_configure(
            flow["flow_id"], {"zone_mode": mode}
        )
        assert result["type"] == "create_entry"
        await hass.async_block_till_done()
        assert entry.options["zone_mode"] == mode
        assert set(entities(hass, entry)) == expected
        assert all(hass.states.get(eid) is not None for eid in entities(hass, entry).values())


def dictionaries(value: Any) -> Iterator[dict]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from dictionaries(child)
    elif isinstance(value, list):
        for child in value:
            yield from dictionaries(child)


async def test_diagnostics_redact_and_report_state(
    hass: HomeAssistant, fake_pad: RunningFakePad, hass_client: ClientSessionGenerator
) -> None:
    fake_pad.pad.set_current("side0", 22.25)
    fake_pad.pad.set_current("side1", 26.75)
    fake_pad.pad.set_water_low("side1", True)
    entry = await setup_pad(hass, fake_pad, "dual", unique_id=MAC)
    data = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    serialized = json.dumps(data).lower()
    assert fake_pad.host not in serialized
    for mac in [MAC, MAC.replace(":", ""), MAC.replace(":", "-")]:
        assert mac not in serialized
    records = list(dictionaries(data))
    assert any(d.get("zone_mode") == "dual" for d in records)
    assert any(d.get("error") is False for d in records)
    for side, body in fake_pad.pad.state_json().items():
        if side == "error":
            continue
        public_state = {
            "is_on": body["is_on"],
            "target_temperature": body["target_t"],
            "current_temperature": body["current_t"],
            "water_low": body["is_wl_low"],
        }
        assert any(
            isinstance(record.get(side), dict)
            and any(
                all(record[side].get(k) == v for k, v in expected.items())
                for expected in (body, public_state)
            )
            for record in records
        ), side


@pytest.mark.freeze_time(tick=True, real_asyncio=True)
async def test_unload_clears_repairs(
    hass: HomeAssistant, fake_pad: RunningFakePad, freezer: FrozenDateTimeFactory
) -> None:
    entry = await setup_pad(hass, fake_pad)
    fake_pad.pad.set_water_low("side0", True)
    fake_pad.pad.error = True
    await poll(hass, freezer)
    await poll(hass, freezer)
    assert len(issues(hass, entry)) == 2
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert issues(hass, entry) == []
