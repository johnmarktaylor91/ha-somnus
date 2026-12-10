"""Data models for the Somnus local HTTP API."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
import math
from types import MappingProxyType
from typing import Any, Final

from .exceptions import SomnusProtocolError

TARGET_MIN_C: Final[float] = 12.0
TARGET_MAX_C: Final[float] = 42.3


class Side(StrEnum):
    """Zone identifiers used by the Somnus local HTTP API."""

    ZONE_1 = "side0"
    ZONE_2 = "side1"


class ZoneMode(StrEnum):
    """Configured zone operating mode matching the Somnus app."""

    SINGLE = "single"
    DUAL = "dual"


def _require_bool(mapping: Mapping[str, Any], key: str, context: str) -> bool:
    """Extract a required boolean field from a decoded JSON object."""
    if key not in mapping:
        raise SomnusProtocolError(f"Missing required key {key!r} in {context}")
    value = mapping[key]
    if not isinstance(value, bool):
        raise SomnusProtocolError(f"Expected bool for {context}.{key}, got {type(value).__name__}")
    return value


def _parse_finite_float(value: Any, key: str, context: str) -> float:
    """Validate and convert a JSON numeric value to a finite float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SomnusProtocolError(
            f"Expected number for {context}.{key}, got {type(value).__name__}"
        )
    try:
        result = float(value)
    except OverflowError as err:
        raise SomnusProtocolError(f"Expected finite number for {context}.{key}") from err
    if not math.isfinite(result):
        raise SomnusProtocolError(f"Expected finite number for {context}.{key}")
    return result


def _require_number(mapping: Mapping[str, Any], key: str, context: str) -> float:
    """Extract a required finite float field from a decoded JSON object."""
    if key not in mapping:
        raise SomnusProtocolError(f"Missing required key {key!r} in {context}")
    return _parse_finite_float(mapping[key], key, context)


def _require_optional_number(mapping: Mapping[str, Any], key: str, context: str) -> float | None:
    """Extract a required field that is either None or a finite float."""
    if key not in mapping:
        raise SomnusProtocolError(f"Missing required key {key!r} in {context}")
    value = mapping[key]
    if value is None:
        return None
    return _parse_finite_float(value, key, context)


@dataclass(frozen=True, slots=True)
class SideState:
    """Immutable state snapshot for a single sleep pad zone."""

    is_on: bool
    target_temperature: float
    current_temperature: float | None
    water_low: bool

    @classmethod
    def from_dict(cls, data: Any, *, side_name: str = "side") -> SideState:
        """Parse a zone object from the API response."""
        if not isinstance(data, Mapping):
            raise SomnusProtocolError(f"Expected object for {side_name}, got {type(data).__name__}")
        return cls(
            is_on=_require_bool(data, "is_on", side_name),
            target_temperature=_require_number(data, "target_t", side_name),
            current_temperature=_require_optional_number(data, "current_t", side_name),
            water_low=_require_bool(data, "is_wl_low", side_name),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a plain JSON-compatible dictionary."""
        return {
            "is_on": self.is_on,
            "target_temperature": self.target_temperature,
            "current_temperature": self.current_temperature,
            "water_low": self.water_low,
        }


@dataclass(frozen=True, slots=True)
class PadState:
    """Immutable state snapshot for the full Somnus sleep pad."""

    zones: Mapping[Side, SideState]
    error: bool

    def __post_init__(self) -> None:
        """Copy and freeze the zones mapping to prevent external mutation."""
        object.__setattr__(self, "zones", MappingProxyType(dict(self.zones)))

    def __hash__(self) -> int:
        """Hash by sorted zone items and error flag."""
        return hash((tuple(sorted(self.zones.items())), self.error))

    def __reduce__(self) -> tuple[type[PadState], tuple[dict[Side, SideState], bool]]:
        """Support pickling and deep copying despite MappingProxyType storage."""
        return (type(self), (dict(self.zones), self.error))

    def zone(self, side: Side) -> SideState:
        """Return the state for the requested zone."""
        return self.zones[side]

    @classmethod
    def from_dict(cls, data: Any) -> PadState:
        """Parse the full pad state body returned by the HTTP API."""
        if not isinstance(data, Mapping):
            raise SomnusProtocolError(
                f"Expected JSON object for pad state, got {type(data).__name__}"
            )
        zones: dict[Side, SideState] = {}
        for side in (Side.ZONE_1, Side.ZONE_2):
            if side.value not in data:
                raise SomnusProtocolError(f"Missing required key {side.value!r} in pad state")
            zones[side] = SideState.from_dict(data[side.value], side_name=side.value)
        error = _require_bool(data, "error", "pad state")
        return cls(zones=zones, error=error)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a plain JSON-compatible dictionary."""
        return {
            "zones": {side.value: state.to_dict() for side, state in self.zones.items()},
            "error": self.error,
        }
