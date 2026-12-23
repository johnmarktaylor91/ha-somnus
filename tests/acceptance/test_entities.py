"""Read entity state and invoke actions through Home Assistant."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import pytest

from somnus_fake.pytest_plugin import RunningFakePad
from somnus_fake.server import RecordedRequest

from .support import climate, entities, entity_state, setup_pad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


async def test_null_reading_is_unknown(hass: HomeAssistant, fake_pad: RunningFakePad) -> None:
    fake_pad.pad.set_current("side0", None)
    entry = await setup_pad(hass, fake_pad)
    state = entity_state(hass, entry, "side0_climate")
    assert state.state == "off" and state.attributes.get("current_temperature") is None
    assert entity_state(hass, entry, "side0_temperature").state == "unknown"


@pytest.mark.parametrize("mode", ["single", "dual"])
async def test_entity_registry(hass: HomeAssistant, fake_pad: RunningFakePad, mode: str) -> None:
    entry = await setup_pad(hass, fake_pad, mode)
    registered = entities(hass, entry)
    expected = {f"{entry.entry_id}_fault": "binary_sensor"}
    for side in ["side0"] if mode == "single" else ["side0", "side1"]:
        for suffix, domain in [
            ("climate", "climate"),
            ("temperature", "sensor"),
            ("target_temperature", "sensor"),
            ("water_low", "binary_sensor"),
        ]:
            expected[f"{entry.entry_id}_{side}_{suffix}"] = domain
    assert {uid: eid.split(".")[0] for uid, eid in registered.items()} == expected
    assert all(hass.states.get(eid) is not None for eid in registered.values())


async def test_climate_writes_publish_response(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    entry = await setup_pad(hass, fake_pad)
    fake_pad.pad.requests.clear()
    # Changed out of band: only the POST response can supply this fresh reading.
    fake_pad.pad.set_current("side0", 23.5)
    await climate(hass, entry, "set_temperature", temperature=18.5)
    target = RecordedRequest("POST", "/api/target_t", {"side0": {"target_t": 18.5}})
    assert fake_pad.pad.requests == [target]
    state = entity_state(hass, entry, "side0_climate")
    assert state.state == "off"
    assert state.attributes["temperature"] == 18.5
    assert state.attributes["current_temperature"] == 23.5
    await climate(hass, entry, "turn_on")
    assert entity_state(hass, entry, "side0_climate").state == "heat_cool"
    await climate(hass, entry, "set_hvac_mode", hvac_mode="off")
    assert entity_state(hass, entry, "side0_climate").state == "off"
    assert fake_pad.pad.requests == [
        target,
        RecordedRequest("POST", "/api/power", {"side0": {"is_on": True}}),
        RecordedRequest("POST", "/api/power", {"side0": {"is_on": False}}),
    ]


@pytest.mark.parametrize(("powered", "mode"), [(False, "off"), (True, "heat_cool")])
async def test_climate_capabilities(
    hass: HomeAssistant, fake_pad: RunningFakePad, powered: bool, mode: str
) -> None:
    fake_pad.pad.sides["side0"].is_on = powered
    entry = await setup_pad(hass, fake_pad)
    state = entity_state(hass, entry, "side0_climate")
    assert state.state == mode
    assert state.attributes["hvac_modes"] == ["off", "heat_cool"]
    assert state.attributes["min_temp"] == 12
    assert state.attributes["max_temp"] == 42.3
    assert state.attributes["target_temp_step"] == 0.5


async def test_out_of_range_sends_nothing(hass: HomeAssistant, fake_pad: RunningFakePad) -> None:
    entry = await setup_pad(hass, fake_pad)
    fake_pad.pad.requests.clear()
    with pytest.raises(ServiceValidationError):
        await climate(hass, entry, "set_temperature", temperature=50)
    assert fake_pad.pad.requests == []


async def test_all_single_zone_services(hass: HomeAssistant, fake_pad: RunningFakePad) -> None:
    entry = await setup_pad(hass, fake_pad)
    fake_pad.pad.requests.clear()
    calls = [
        ("turn_on", {}),
        ("turn_off", {}),
        ("set_temperature", {"temperature": 19.5}),
        ("set_hvac_mode", {"hvac_mode": "heat_cool"}),
        ("set_hvac_mode", {"hvac_mode": "off"}),
        ("set_temperature", {"temperature": 20, "hvac_mode": "heat_cool"}),
    ]
    for service, data in calls:
        await climate(hass, entry, service, **data)

    def power(on: bool) -> RecordedRequest:
        return RecordedRequest("POST", "/api/power", {"side0": {"is_on": on}})

    def target(temp: float) -> RecordedRequest:
        return RecordedRequest("POST", "/api/target_t", {"side0": {"target_t": temp}})

    assert fake_pad.pad.requests == [
        power(True),
        power(False),
        target(19.5),
        power(True),
        power(False),
        target(20),
        power(True),
    ]
    assert fake_pad.pad.single_zone_violations == []


async def test_failed_write_preserves_state(hass: HomeAssistant, fake_pad: RunningFakePad) -> None:
    entry = await setup_pad(hass, fake_pad)
    before = entity_state(hass, entry, "side0_climate")
    fake_pad.pad.requests.clear()
    fake_pad.pad.fail_next(status=500)
    with pytest.raises(HomeAssistantError) as exc:
        await climate(hass, entry, "turn_on")
    assert exc.value.translation_domain == "somnus" and exc.value.translation_key == "device_error"
    assert fake_pad.pad.requests == [
        RecordedRequest("POST", "/api/power", {"side0": {"is_on": True}})
    ]
    after = entity_state(hass, entry, "side0_climate")
    assert (after.state, after.attributes) == (before.state, before.attributes)
