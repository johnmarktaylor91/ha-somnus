"""Climate platform for the Somnus Lab integration."""

from __future__ import annotations

from typing import Any, override

from homeassistant.components.climate import ClimateEntity
from homeassistant.components.climate.const import (
    ATTR_HVAC_MODE,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import (
    ATTR_TEMPERATURE,
    PRECISION_HALVES,
    PRECISION_TENTHS,
    PRECISION_WHOLE,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import APP_MAX_F, APP_MIN_F, DOMAIN
from .coordinator import SomnusConfigEntry, SomnusDataUpdateCoordinator
from .entity import SomnusEntity
from .somnus_local import TARGET_MAX_C, TARGET_MIN_C, Side, SideState, ZoneMode

PARALLEL_UPDATES = 1

_APP_MIN_C = TemperatureConverter.convert(
    APP_MIN_F, UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.CELSIUS
)
_APP_MAX_C = TemperatureConverter.convert(
    APP_MAX_F, UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.CELSIUS
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SomnusConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Somnus climate entities from a config entry."""
    coordinator = entry.runtime_data
    single_mode = coordinator.zone_mode is ZoneMode.SINGLE
    sides = (Side.ZONE_1,) if single_mode else (Side.ZONE_1, Side.ZONE_2)
    async_add_entities(
        SomnusClimateEntity(coordinator, side, single_mode=single_mode) for side in sides
    )


class SomnusClimateEntity(SomnusEntity, ClimateEntity):
    """Thermostat entity controlling a Somnus sleep pad zone."""

    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS

    def __init__(
        self,
        coordinator: SomnusDataUpdateCoordinator,
        side: Side,
        *,
        single_mode: bool,
    ) -> None:
        """Initialize the climate entity for a zone."""
        super().__init__(coordinator)
        self._side = side
        self._attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT_COOL]
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{side.value}_climate"
        if single_mode:
            self._attr_name = None
            self._attr_translation_key = "climate"
        else:
            self._attr_translation_key = "side_a" if side is Side.ZONE_1 else "side_b"

    @property
    def _side_state(self) -> SideState:
        """Return the latest state for this zone."""
        return self.coordinator.data.zone(self._side)

    @property
    def _shows_fahrenheit(self) -> bool:
        """Return True when Home Assistant displays temperatures in Fahrenheit."""
        return self.hass.config.units.temperature_unit == UnitOfTemperature.FAHRENHEIT

    @property
    @override
    def precision(self) -> float:
        """Return whole degrees in Fahrenheit, as the Somnus app shows, else tenths."""
        return PRECISION_WHOLE if self._shows_fahrenheit else PRECISION_TENTHS

    @property
    @override
    def target_temperature_step(self) -> float:
        """Return the target step in the displayed unit."""
        return PRECISION_WHOLE if self._shows_fahrenheit else PRECISION_HALVES

    @property
    @override
    def min_temp(self) -> float:
        """Return the lowest target in Celsius: 54 F, or the pad's own limit."""
        return _APP_MIN_C if self._shows_fahrenheit else TARGET_MIN_C

    @property
    @override
    def max_temp(self) -> float:
        """Return the highest target in Celsius: 108 F, or the pad's own limit."""
        return _APP_MAX_C if self._shows_fahrenheit else TARGET_MAX_C

    @property
    @override
    def hvac_mode(self) -> HVACMode:
        """Return the current HVAC mode."""
        return HVACMode.HEAT_COOL if self._side_state.is_on else HVACMode.OFF

    @property
    @override
    def native_current_temperature(self) -> float | None:
        """Return the current water temperature, or None before first reading."""
        return self._side_state.current_temperature

    @property
    @override
    def native_target_temperature(self) -> float:
        """Return the configured target temperature."""
        return self._side_state.target_temperature

    def _validate_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Validate that the requested HVAC mode is supported."""
        if hvac_mode not in self.hvac_modes:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unsupported_hvac_mode",
                translation_placeholders={"hvac_mode": str(hvac_mode)},
            )

    @override
    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set HVAC mode by toggling zone power."""
        self._validate_hvac_mode(hvac_mode)
        await self.coordinator.async_set_power(self._side, hvac_mode == HVACMode.HEAT_COOL)

    @override
    async def async_turn_on(self) -> None:
        """Turn the zone on."""
        await self.coordinator.async_set_power(self._side, True)

    @override
    async def async_turn_off(self) -> None:
        """Turn the zone off."""
        await self.coordinator.async_set_power(self._side, False)

    @override
    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set target temperature, optionally followed by an HVAC mode change."""
        temperature: float | None = kwargs.get(ATTR_TEMPERATURE)
        hvac_mode: HVACMode | None = kwargs.get(ATTR_HVAC_MODE)
        if hvac_mode is not None:
            self._validate_hvac_mode(hvac_mode)
        if temperature is not None:
            await self.coordinator.async_set_target_temperature(self._side, float(temperature))
        if hvac_mode is not None:
            await self.async_set_hvac_mode(hvac_mode)
