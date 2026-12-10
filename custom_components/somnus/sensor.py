"""Sensor platform for the Somnus Lab integration."""

from __future__ import annotations

from typing import override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SomnusConfigEntry, SomnusDataUpdateCoordinator
from .entity import SomnusEntity
from .somnus_local import Side, ZoneMode

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SomnusConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Somnus temperature sensor entities from a config entry."""
    coordinator = entry.runtime_data
    single_mode = coordinator.zone_mode is ZoneMode.SINGLE
    sides = (Side.ZONE_1,) if single_mode else (Side.ZONE_1, Side.ZONE_2)
    async_add_entities(
        SomnusTemperatureSensorEntity(coordinator, side, single_mode=single_mode) for side in sides
    )


class SomnusTemperatureSensorEntity(SomnusEntity, SensorEntity):
    """Current water temperature sensor for a Somnus sleep pad zone."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_suggested_display_precision = 1

    def __init__(
        self,
        coordinator: SomnusDataUpdateCoordinator,
        side: Side,
        *,
        single_mode: bool,
    ) -> None:
        """Initialize the temperature sensor for a zone."""
        super().__init__(coordinator)
        self._side = side
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{side.value}_temperature"
        if single_mode:
            self._attr_translation_key = "temperature"
        else:
            self._attr_translation_key = (
                "zone_1_temperature" if side is Side.ZONE_1 else "zone_2_temperature"
            )

    @property
    @override
    def native_value(self) -> float | None:
        """Return the current zone water temperature."""
        return self.coordinator.data.zone(self._side).current_temperature
