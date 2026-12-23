"""Entity, coordinator, repair, diagnostics, and unload tests for Somnus."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from unittest.mock import patch

from homeassistant.components.climate.const import (
    ATTR_HVAC_MODE,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_TEMPERATURE,
    HVACMode,
)
from homeassistant.components.climate.const import (
    DOMAIN as CLIMATE_DOMAIN,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    CONF_HOST,
    CONF_PORT,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.somnus.const import CONF_ZONE_MODE, DEFAULT_NAME, DOMAIN
from custom_components.somnus.coordinator import get_entry_zone_mode
from custom_components.somnus.diagnostics import async_get_config_entry_diagnostics
from custom_components.somnus.somnus_local import (
    Side,
    SomnusConnectionError,
    SomnusError,
    SomnusHTTPError,
    SomnusProtocolError,
    SomnusRequestError,
    SomnusServerError,
    SomnusValidationError,
    SomnusZoneModeError,
    ZoneMode,
)
from custom_components.somnus.somnus_local import (
    __version__ as LIBRARY_VERSION,
)
from somnus_fake.pytest_plugin import RunningFakePad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


async def _setup_entry(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    *,
    zone_mode: ZoneMode = ZoneMode.SINGLE,
    unique_id: str | None = None,
) -> MockConfigEntry:
    """Create and set up a Somnus config entry against the running fake pad."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: zone_mode.value},
        unique_id=unique_id,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_setup_fails_when_pad_unreachable(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """First refresh failure results in SETUP_RETRY (ConfigEntryNotReady)."""
    await fake_pad.stop()
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_single_and_dual_mode_entities_and_device_info(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """Exact entity counts, unique IDs, and device metadata."""
    entry_single = await _setup_entry(
        hass, fake_pad, zone_mode=ZoneMode.SINGLE, unique_id="cc:ba:97:aa:bb:84"
    )
    entity_reg = er.async_get(hass)
    single_entries = er.async_entries_for_config_entry(entity_reg, entry_single.entry_id)
    assert {e.unique_id for e in single_entries} == {
        f"{entry_single.entry_id}_side0_climate",
        f"{entry_single.entry_id}_side0_temperature",
        f"{entry_single.entry_id}_side0_target_temperature",
        f"{entry_single.entry_id}_side0_water_low",
        f"{entry_single.entry_id}_fault",
    }

    device_reg = dr.async_get(hass)
    device = device_reg.async_get_device_by_identifier(
        (DOMAIN, entry_single.entry_id), entry_single.entry_id
    )
    assert device is not None
    assert device.manufacturer == "Somnus Lab"
    assert device.model == "Sleep Pad"
    assert device.name == "Somnus Sleep Pad"
    assert device.configuration_url is None
    assert (dr.CONNECTION_NETWORK_MAC, "cc:ba:97:aa:bb:84") in device.connections

    await hass.config_entries.async_unload(entry_single.entry_id)

    entry_dual = await _setup_entry(hass, fake_pad, zone_mode=ZoneMode.DUAL)
    dual_entries = er.async_entries_for_config_entry(entity_reg, entry_dual.entry_id)
    assert {e.unique_id for e in dual_entries} == {
        f"{entry_dual.entry_id}_side0_climate",
        f"{entry_dual.entry_id}_side1_climate",
        f"{entry_dual.entry_id}_side0_temperature",
        f"{entry_dual.entry_id}_side1_temperature",
        f"{entry_dual.entry_id}_side0_target_temperature",
        f"{entry_dual.entry_id}_side1_target_temperature",
        f"{entry_dual.entry_id}_side0_water_low",
        f"{entry_dual.entry_id}_side1_water_low",
        f"{entry_dual.entry_id}_fault",
    }


async def test_null_current_temp_reports_unknown(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """A null current_t reports None on climate and unknown on sensor."""
    fake_pad.pad.set_current("side0", None)
    await _setup_entry(hass, fake_pad, zone_mode=ZoneMode.SINGLE)

    climate_state = hass.states.get("climate.somnus_sleep_pad")
    sensor_state = hass.states.get("sensor.somnus_sleep_pad_temperature")
    assert climate_state is not None
    assert climate_state.attributes.get("current_temperature") is None
    assert sensor_state is not None
    assert sensor_state.state == STATE_UNKNOWN


async def test_climate_controls_attributes_and_single_zone_safety(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """Climate actions, immediate state update, range check, no side1 writes."""
    # Complexity: a linear sequence of assertions (radon counts each assert);
    # cognitive complexity stays at 3 or below, so splitting would only scatter one scenario.
    fake_pad.pad.single_zone = True
    await _setup_entry(hass, fake_pad, zone_mode=ZoneMode.SINGLE)
    fake_pad.pad.requests.clear()

    entity_id = "climate.somnus_sleep_pad"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == HVACMode.OFF
    assert state.attributes["hvac_modes"] == [HVACMode.OFF, HVACMode.HEAT_COOL]
    assert state.attributes["min_temp"] == 12.0
    assert state.attributes["max_temp"] == 42.3
    assert state.attributes["target_temp_step"] == 0.5
    assert "hvac_action" not in state.attributes

    # Set temperature only: does NOT power on and sends no extra GET
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_TEMPERATURE,
        {ATTR_ENTITY_ID: entity_id, ATTR_TEMPERATURE: 18.5},
        blocking=True,
    )
    assert len(fake_pad.pad.requests) == 1
    assert fake_pad.pad.requests[0].path == "/api/target_t"
    assert fake_pad.pad.requests[0].body == {"side0": {"target_t": 18.5}}
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == HVACMode.OFF
    assert state.attributes["temperature"] == 18.5

    # Turn on
    await hass.services.async_call(
        CLIMATE_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: entity_id}, blocking=True
    )
    assert fake_pad.pad.requests[-1].path == "/api/power"
    assert fake_pad.pad.requests[-1].body == {"side0": {"is_on": True}}
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == HVACMode.HEAT_COOL

    # Set hvac mode off
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_HVAC_MODE,
        {ATTR_ENTITY_ID: entity_id, ATTR_HVAC_MODE: HVACMode.OFF},
        blocking=True,
    )
    assert fake_pad.pad.requests[-1].body == {"side0": {"is_on": False}}
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == HVACMode.OFF

    # Set temperature + hvac_mode sends target then power
    req_before = len(fake_pad.pad.requests)
    await hass.services.async_call(
        CLIMATE_DOMAIN,
        SERVICE_SET_TEMPERATURE,
        {
            ATTR_ENTITY_ID: entity_id,
            ATTR_TEMPERATURE: 22.0,
            ATTR_HVAC_MODE: HVACMode.HEAT_COOL,
        },
        blocking=True,
    )
    assert [r.path for r in fake_pad.pad.requests[req_before:]] == ["/api/target_t", "/api/power"]
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == HVACMode.HEAT_COOL
    assert state.attributes["temperature"] == 22.0

    # Turn off
    await hass.services.async_call(
        CLIMATE_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: entity_id}, blocking=True
    )
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == HVACMode.OFF

    # Out-of-range temperature 50 is rejected and sends nothing
    count_before = len(fake_pad.pad.requests)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {ATTR_ENTITY_ID: entity_id, ATTR_TEMPERATURE: 50},
            blocking=True,
        )
    assert len(fake_pad.pad.requests) == count_before

    # Zero single-zone violations
    assert fake_pad.pad.single_zone_violations == []


async def test_write_errors_and_exception_translations(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """Write errors raise translated HomeAssistantError/ServiceValidationError."""
    entry = await _setup_entry(hass, fake_pad, zone_mode=ZoneMode.SINGLE)
    entity_id = "climate.somnus_sleep_pad"

    # HTTP 500 -> HomeAssistantError with translation_key="device_error", state unchanged
    fake_pad.pad.fail_next(1, status=500)
    with pytest.raises(HomeAssistantError) as exc_info:
        await hass.services.async_call(
            CLIMATE_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: entity_id}, blocking=True
        )
    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "device_error"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == HVACMode.OFF

    coordinator = entry.runtime_data
    error_cases: list[tuple[SomnusError, type[HomeAssistantError], str]] = [
        (SomnusZoneModeError("no side1"), ServiceValidationError, "zone_mode_violation"),
        (SomnusValidationError("bad temp"), ServiceValidationError, "invalid_value"),
        (SomnusConnectionError("down"), HomeAssistantError, "cannot_connect"),
        (SomnusRequestError("bad body"), HomeAssistantError, "request_rejected"),
        (SomnusProtocolError("bad json"), HomeAssistantError, "invalid_response"),
        (SomnusHTTPError(503, "unavailable"), HomeAssistantError, "invalid_response"),
    ]
    for lib_err, ha_exc, expected_key in error_cases:
        with (
            patch.object(coordinator.client, "set_power", side_effect=lib_err),
            pytest.raises(ha_exc) as raised,
        ):
            await coordinator.async_set_power(Side.ZONE_1, True)
        assert raised.value.translation_domain == DOMAIN
        assert raised.value.translation_key == expected_key
        assert raised.value.__cause__ is lib_err

    # Also test set_target_temperature error path
    with (
        patch.object(
            coordinator.client, "set_target_temperature", side_effect=SomnusServerError("x")
        ),
        pytest.raises(HomeAssistantError) as raised,
    ):
        await coordinator.async_set_target_temperature(Side.ZONE_1, 20.0)
    assert raised.value.translation_key == "device_error"

    # set_temperature with unsupported hvac_mode fails before any write
    req_before_bad_mode = len(fake_pad.pad.requests)
    with pytest.raises(ServiceValidationError) as bad_mode_exc:
        await hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {
                ATTR_ENTITY_ID: entity_id,
                ATTR_TEMPERATURE: 25.0,
                ATTR_HVAC_MODE: HVACMode.HEAT,
            },
            blocking=True,
        )
    assert bad_mode_exc.value.translation_domain == DOMAIN
    assert bad_mode_exc.value.translation_key == "unsupported_hvac_mode"
    assert bad_mode_exc.value.translation_placeholders == {"hvac_mode": "heat"}
    assert [r for r in fake_pad.pad.requests[req_before_bad_mode:] if r.method == "POST"] == []

    # Direct unsupported HVAC mode call on entity raises translated ServiceValidationError
    climate_comp = hass.data["entity_components"][CLIMATE_DOMAIN]
    climate_entity = climate_comp.get_entity(entity_id)
    assert climate_entity is not None
    with pytest.raises(ServiceValidationError) as cool_exc:
        await climate_entity.async_set_hvac_mode(HVACMode.COOL)
    assert cool_exc.value.translation_key == "unsupported_hvac_mode"
    assert cool_exc.value.translation_placeholders == {"hvac_mode": "cool"}


async def test_unavailability_recovery_and_poll_errors(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """Entities go unavailable when pad stops and recover when pad restarts."""
    entry = await _setup_entry(hass, fake_pad, zone_mode=ZoneMode.SINGLE)
    coordinator = entry.runtime_data

    await fake_pad.stop()
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    for entity_id in (
        "climate.somnus_sleep_pad",
        "sensor.somnus_sleep_pad_temperature",
        "binary_sensor.somnus_sleep_pad_water_low",
        "binary_sensor.somnus_sleep_pad_fault",
    ):
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == STATE_UNAVAILABLE

    fake_pad.pad.sides["side0"].current_t = 23.4
    await fake_pad.restart()
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    sensor_state = hass.states.get("sensor.somnus_sleep_pad_temperature")
    assert sensor_state is not None
    assert float(sensor_state.state) == pytest.approx(23.4)

    # Cover other poll error translation branches
    for lib_err in (
        SomnusRequestError("bad"),
        SomnusServerError("fail"),
        SomnusProtocolError("corrupt"),
        SomnusError("generic"),
    ):
        with patch.object(coordinator.client, "get_state", side_effect=lib_err):
            await coordinator.async_refresh()
        assert not coordinator.last_update_success


async def test_stale_poll_does_not_overwrite_newer_write(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """A poll started before a write completes cannot overwrite the write's state."""
    entry = await _setup_entry(hass, fake_pad, zone_mode=ZoneMode.SINGLE)
    coordinator = entry.runtime_data

    # Simulate a slow poll whose HTTP read completes before a write finishes,
    # or whose coroutine finishes after a write already applied newer state.
    fake_pad.pad.latency_s = 0.05
    poll_started = asyncio.Event()
    allow_poll_return = asyncio.Event()
    orig_get_state = coordinator.client.get_state

    async def delayed_get_state():
        poll_started.set()
        state = await orig_get_state()
        await allow_poll_return.wait()
        return state

    with patch.object(coordinator.client, "get_state", side_effect=delayed_get_state):
        poll_task = asyncio.create_task(coordinator.async_refresh())
        await poll_started.wait()
        # Write completes while the earlier poll is still pending its return
        await coordinator.async_set_target_temperature(Side.ZONE_1, 25.0)
        assert coordinator.data.zone(Side.ZONE_1).target_temperature == 25.0
        allow_poll_return.set()
        await poll_task

    assert coordinator.data.zone(Side.ZONE_1).target_temperature == 25.0

    # Also verify a stale failing poll does not clobber a newer successful write
    fail_started = asyncio.Event()
    allow_fail = asyncio.Event()

    async def delayed_failing_get_state():
        fail_started.set()
        await allow_fail.wait()
        raise SomnusConnectionError("late failure")

    with patch.object(coordinator.client, "get_state", side_effect=delayed_failing_get_state):
        poll_task2 = asyncio.create_task(coordinator.async_refresh())
        await fail_started.wait()
        await coordinator.async_set_target_temperature(Side.ZONE_1, 26.0)
        allow_fail.set()
        await poll_task2

    assert coordinator.last_update_success is True
    assert coordinator.data.zone(Side.ZONE_1).target_temperature == 26.0


async def test_repairs_issues_single_mode_water_low_and_unload(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """2 consecutive polls create issues; 1 clear removes; unload clears."""
    # Complexity: a linear sequence of assertions (radon counts each assert);
    # cognitive complexity stays at 3 or below, so splitting would only scatter one scenario.
    entry = await _setup_entry(hass, fake_pad, zone_mode=ZoneMode.SINGLE)
    coordinator = entry.runtime_data
    issue_reg = ir.async_get(hass)

    # In single mode, water_low on side1 still reports on the single water_low sensor
    fake_pad.pad.set_water_low("side1", True)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.somnus_sleep_pad_water_low").state == STATE_ON  # type: ignore[union-attr]
    # Only 1 poll so far -> no Repairs issue yet
    assert issue_reg.async_get_issue(DOMAIN, coordinator.water_low_issue_id) is None

    # 2nd consecutive poll -> Repairs issue created (warning, not fixable)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    water_issue = issue_reg.async_get_issue(DOMAIN, coordinator.water_low_issue_id)
    assert water_issue is not None
    assert water_issue.severity is ir.IssueSeverity.WARNING
    assert water_issue.is_fixable is False
    assert entry.entry_id in water_issue.issue_id

    # 1 clear poll -> Repairs issue removed and binary sensor off
    fake_pad.pad.set_water_low("side1", False)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.somnus_sleep_pad_water_low").state == STATE_OFF  # type: ignore[union-attr]
    assert issue_reg.async_get_issue(DOMAIN, coordinator.water_low_issue_id) is None

    # Device fault: 2 consecutive polls -> error Repairs issue
    fake_pad.pad.error = True
    await coordinator.async_refresh()
    assert hass.states.get("binary_sensor.somnus_sleep_pad_fault").state == STATE_ON  # type: ignore[union-attr]
    assert issue_reg.async_get_issue(DOMAIN, coordinator.device_fault_issue_id) is None

    await coordinator.async_refresh()
    fault_issue = issue_reg.async_get_issue(DOMAIN, coordinator.device_fault_issue_id)
    assert fault_issue is not None
    assert fault_issue.severity is ir.IssueSeverity.ERROR
    assert fault_issue.is_fixable is False
    assert entry.entry_id in fault_issue.issue_id

    # Clearing fault removes issue
    fake_pad.pad.error = False
    await coordinator.async_refresh()
    assert issue_reg.async_get_issue(DOMAIN, coordinator.device_fault_issue_id) is None
    assert hass.states.get("binary_sensor.somnus_sleep_pad_fault").state == STATE_OFF  # type: ignore[union-attr]

    # Trigger fault issue again and verify unload clears it
    fake_pad.pad.error = True
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert issue_reg.async_get_issue(DOMAIN, coordinator.device_fault_issue_id) is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert issue_reg.async_get_issue(DOMAIN, coordinator.device_fault_issue_id) is None
    assert issue_reg.async_get_issue(DOMAIN, coordinator.water_low_issue_id) is None


async def test_dual_mode_binary_sensors_are_independent(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """In dual mode each zone's water_low sensor reflects only its own side."""
    fake_pad.pad.set_water_low("side0", True)
    fake_pad.pad.set_water_low("side1", False)
    await _setup_entry(hass, fake_pad, zone_mode=ZoneMode.DUAL)

    assert hass.states.get("binary_sensor.somnus_sleep_pad_side_a_water_low").state == STATE_ON  # type: ignore[union-attr]
    assert hass.states.get("binary_sensor.somnus_sleep_pad_side_b_water_low").state == STATE_OFF  # type: ignore[union-attr]


async def test_diagnostics_redacts_host_and_mac(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """Diagnostics redacts host and MAC while including zone_mode, state, version."""
    mac = "cc:ba:97:aa:bb:84"
    entry = await _setup_entry(hass, fake_pad, zone_mode=ZoneMode.DUAL, unique_id=mac)

    diag = await async_get_config_entry_diagnostics(hass, entry)
    serialized = json.dumps(diag)
    assert fake_pad.host not in serialized
    assert mac not in serialized
    assert diag["zone_mode"] == "dual"
    assert diag["last_update_success"] is True
    assert diag["library_version"] == LIBRARY_VERSION
    assert "side0" in diag["state"]["zones"]
    assert "side1" in diag["state"]["zones"]


async def test_coordinator_settings_and_invalid_zone_mode_fallback(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """30s poll, title name, always_update=False, safe zone_mode fallback."""
    entry = await _setup_entry(hass, fake_pad, zone_mode=ZoneMode.SINGLE)
    coordinator = entry.runtime_data
    assert coordinator.update_interval == timedelta(seconds=30)
    assert coordinator.name == DEFAULT_NAME
    assert entry.entry_id not in coordinator.name
    assert coordinator.always_update is False

    # Unchanged poll does not fire listeners when always_update=False.
    listener_calls = 0

    def _on_update() -> None:
        nonlocal listener_calls
        listener_calls += 1

    unsub = coordinator.async_add_listener(_on_update)
    try:
        await coordinator.async_refresh()
        assert listener_calls == 0

        fake_pad.pad.sides["side0"].current_t = 24.5
        await coordinator.async_refresh()
        assert listener_calls == 1
    finally:
        unsub()

    # Hand-edited invalid zone_mode falls back safely to SINGLE.
    bad_entry = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: "invalid_mode"},
    )
    assert get_entry_zone_mode(bad_entry) is ZoneMode.SINGLE
    _ = dt_util.utcnow()
