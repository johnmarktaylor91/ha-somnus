"""Sensor platform for the Somnus Lab integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SomnusConfigEntry, SomnusDataUpdateCoordinator
from .entity import SomnusEntity
from .somnus_local import Side, SideState, ZoneMode

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class SomnusSensorEntityDescription(SensorEntityDescription):
    """Describes a temperature read from one side of the pad."""

    value_fn: Callable[[SideState], float | None]


SENSORS: Final = (
    SomnusSensorEntityDescription(
        key="temperature",
        value_fn=lambda side: side.current_temperature,
    ),
    SomnusSensorEntityDescription(
        key="target_temperature",
        value_fn=lambda side: side.target_temperature,
    ),
)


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
        SomnusTemperatureSensorEntity(coordinator, side, description, single_mode=single_mode)
        for side in sides
        for description in SENSORS
    )


class SomnusTemperatureSensorEntity(SomnusEntity, SensorEntity):
    """Water temperature or target temperature sensor for one side of the pad."""

    entity_description: SomnusSensorEntityDescription
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_suggested_display_precision = 1

    def __init__(
        self,
        coordinator: SomnusDataUpdateCoordinator,
        side: Side,
        description: SomnusSensorEntityDescription,
        *,
        single_mode: bool,
    ) -> None:
        """Initialize one temperature sensor for a side."""
        super().__init__(coordinator)
        self.entity_description = description
        self._side = side
        key = description.key
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{side.value}_{key}"
        if single_mode:
            self._attr_translation_key = key
        else:
            prefix = "side_a" if side is Side.ZONE_1 else "side_b"
            self._attr_translation_key = f"{prefix}_{key}"

    @property
    @override
    def native_value(self) -> float | None:
        """Return the temperature this sensor describes."""
        return self.entity_description.value_fn(self.coordinator.data.zone(self._side))
