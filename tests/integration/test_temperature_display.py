"""Current Home Assistant fields, Fahrenheit display, target sensor and side names."""

from __future__ import annotations

from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.somnus.const import CONF_ZONE_MODE, DEFAULT_NAME, DOMAIN
from custom_components.somnus.somnus_local import ZoneMode
from somnus_fake.pytest_plugin import RunningFakePad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

CLIMATE = "climate.somnus_sleep_pad"
TARGET = "sensor.somnus_sleep_pad_target_temperature"


async def _setup(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    mode: ZoneMode = ZoneMode.SINGLE,
    unique_id: str | None = None,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: mode.value},
        unique_id=unique_id,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    fake_pad.pad.requests.clear()


async def _set_target(hass: HomeAssistant, temperature: float) -> None:
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": CLIMATE, "temperature": temperature},
        blocking=True,
    )


@pytest.mark.parametrize("unique_id", [None, "cc:ba:97:aa:bb:84"])
async def test_no_deprecated_home_assistant_features(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    caplog: pytest.LogCaptureFixture,
    unique_id: str | None,
) -> None:
    """Home Assistant logs nothing about features that will stop working."""
    await _setup(hass, fake_pad, unique_id=unique_id)
    assert hass.states.get(CLIMATE) is not None
    assert "deprecated" not in caplog.text.lower()


async def test_fahrenheit_matches_the_app(hass: HomeAssistant, fake_pad: RunningFakePad) -> None:
    """Fahrenheit homes see 54 to 108 in whole degrees and can use both ends."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    fake_pad.pad.set_current("side0", 18.7)
    await _setup(hass, fake_pad)
    state = hass.states.get(CLIMATE)
    assert state is not None
    assert state.attributes["min_temp"] == 54
    assert state.attributes["max_temp"] == 108
    assert state.attributes["target_temp_step"] == 1
    assert state.attributes["current_temperature"] == 66

    for fahrenheit, celsius in ((54, 12.22), (61, 16.11), (108, 42.22)):
        await _set_target(hass, fahrenheit)
        assert fake_pad.pad.requests[-1].body == {"side0": {"target_t": celsius}}
        state = hass.states.get(CLIMATE)
        assert state is not None
        assert state.attributes["temperature"] == fahrenheit

    sent = len(fake_pad.pad.requests)
    for outside in (53, 109):
        with pytest.raises(ServiceValidationError):
            await _set_target(hass, outside)
    assert len(fake_pad.pad.requests) == sent


async def test_every_whole_fahrenheit_degree_reads_back(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """Rounding to the pad's hundredths of a degree never shifts the shown target."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    await _setup(hass, fake_pad)
    for fahrenheit in range(54, 109):
        await _set_target(hass, fahrenheit)
        state = hass.states.get(CLIMATE)
        assert state is not None
        assert state.attributes["temperature"] == fahrenheit


async def test_target_sensor_follows_the_target(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """The target sensor updates with a command and is kept in long-term statistics."""
    await _setup(hass, fake_pad)
    await _set_target(hass, 18.5)
    await hass.async_block_till_done()
    state = hass.states.get(TARGET)
    assert state is not None
    assert float(state.state) == 18.5
    assert state.attributes["state_class"] == "measurement"
    assert state.attributes["device_class"] == "temperature"


async def test_dual_zone_uses_the_app_side_names(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """side0 is Side A and side1 is Side B."""
    fake_pad.pad.sides["side0"].target_t = 15.0
    fake_pad.pad.sides["side1"].target_t = 25.0
    await _setup(hass, fake_pad, ZoneMode.DUAL)
    for side, target in (("a", 15.0), ("b", 25.0)):
        state = hass.states.get(f"{CLIMATE}_side_{side}")
        assert state is not None
        assert state.name == f"Somnus Sleep Pad Side {side.upper()}"
        assert state.attributes["temperature"] == target
        sensor = hass.states.get(f"sensor.somnus_sleep_pad_side_{side}_target_temperature")
        assert sensor is not None
        assert float(sensor.state) == target
