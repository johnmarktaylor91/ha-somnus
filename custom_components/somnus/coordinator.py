"""DataUpdateCoordinator for the Somnus Lab integration."""

from __future__ import annotations

from typing import Final, override
from weakref import WeakSet

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .availability import async_note_contact, async_note_failed_poll
from .const import (
    CONF_ZONE_MODE,
    DEFAULT_PORT,
    DOMAIN,
    ISSUE_DEVICE_FAULT,
    ISSUE_WATER_LOW,
    LOGGER,
    REPAIR_POLL_THRESHOLD,
    SCAN_INTERVAL,
    parse_ip_address,
)
from .somnus_local import (
    PadState,
    Side,
    SomnusClient,
    SomnusConnectionError,
    SomnusError,
    SomnusRequestError,
    SomnusServerError,
    SomnusValidationError,
    SomnusWriteCancelledError,
    SomnusZoneModeError,
    ZoneMode,
)

type SomnusConfigEntry = ConfigEntry[SomnusDataUpdateCoordinator]

_ENDPOINT_GENERATIONS_KEY: Final = f"{DOMAIN}_endpoint_generations"
_ENDPOINT_CLIENTS_KEY: Final = f"{DOMAIN}_endpoint_clients"


@callback
def get_endpoint_generation(hass: HomeAssistant, entry_id: str) -> int:
    """Return the current endpoint generation for a config entry."""
    generations: dict[str, int] | None = hass.data.get(_ENDPOINT_GENERATIONS_KEY)
    return generations.get(entry_id, 0) if generations is not None else 0


@callback
def bump_endpoint_generation(hass: HomeAssistant, entry_id: str) -> int:
    """Increment the endpoint generation for a config entry to invalidate active writers."""
    generations: dict[str, int] = hass.data.setdefault(_ENDPOINT_GENERATIONS_KEY, {})
    generation = generations.get(entry_id, 0) + 1
    generations[entry_id] = generation
    clients: dict[str, WeakSet[SomnusClient]] = hass.data.get(_ENDPOINT_CLIENTS_KEY, {})
    for client in tuple(clients.get(entry_id, ())):
        client.cancel_pending_writes()
    return generation


@callback
def register_endpoint_client(hass: HomeAssistant, entry_id: str, client: SomnusClient) -> None:
    """Track a client so a generation change cancels its outstanding writes."""
    clients: dict[str, WeakSet[SomnusClient]] = hass.data.setdefault(_ENDPOINT_CLIENTS_KEY, {})
    clients.setdefault(entry_id, WeakSet()).add(client)


@callback
def clear_endpoint_generation(hass: HomeAssistant, entry_id: str) -> None:
    """Drop stored endpoint generation metadata when a config entry is removed."""
    generations: dict[str, int] | None = hass.data.get(_ENDPOINT_GENERATIONS_KEY)
    if generations is not None:
        generations.pop(entry_id, None)
    clients: dict[str, WeakSet[SomnusClient]] | None = hass.data.get(_ENDPOINT_CLIENTS_KEY)
    if clients is not None:
        clients.pop(entry_id, None)


def get_entry_zone_mode(entry: ConfigEntry) -> ZoneMode:
    """Return the configured ZoneMode for a config entry, defaulting safely to SINGLE."""
    raw = entry.options.get(CONF_ZONE_MODE, ZoneMode.SINGLE.value)
    try:
        return ZoneMode(raw)
    except ValueError:
        LOGGER.warning(
            "Invalid zone_mode %r in config entry %s; falling back to single-zone mode",
            raw,
            entry.entry_id,
        )
        return ZoneMode.SINGLE


def _translate_action_error(err: SomnusError) -> HomeAssistantError:
    """Map a somnus_local exception to a translated Home Assistant exception."""
    if isinstance(err, SomnusWriteCancelledError):
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="endpoint_changed",
        )
    if isinstance(err, SomnusZoneModeError):
        return ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="zone_mode_violation",
        )
    if isinstance(err, SomnusValidationError):
        return ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_value",
        )
    if isinstance(err, SomnusConnectionError):
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
        )
    if isinstance(err, SomnusRequestError):
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="request_rejected",
            translation_placeholders={"error": err.message},
        )
    if isinstance(err, SomnusServerError):
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="device_error",
            translation_placeholders={"error": err.message},
        )
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="invalid_response",
    )


def _translate_poll_error(err: SomnusError) -> UpdateFailed:
    """Map a somnus_local exception to a translated UpdateFailed."""
    if isinstance(err, SomnusConnectionError):
        return UpdateFailed(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
        )
    if isinstance(err, SomnusRequestError):
        return UpdateFailed(
            translation_domain=DOMAIN,
            translation_key="request_rejected",
            translation_placeholders={"error": err.message},
        )
    if isinstance(err, SomnusServerError):
        return UpdateFailed(
            translation_domain=DOMAIN,
            translation_key="device_error",
            translation_placeholders={"error": err.message},
        )
    return UpdateFailed(
        translation_domain=DOMAIN,
        translation_key="invalid_response",
    )


class SomnusDataUpdateCoordinator(DataUpdateCoordinator[PadState]):
    """Coordinator managing polling, serialized writes, and repair issues."""

    config_entry: SomnusConfigEntry

    def __init__(self, hass: HomeAssistant, entry: SomnusConfigEntry) -> None:
        """Initialize the Somnus coordinator."""
        self.endpoint_generation = get_endpoint_generation(hass, entry.entry_id)
        self.zone_mode = get_entry_zone_mode(entry)
        self.client = SomnusClient(
            host=parse_ip_address(entry.data[CONF_HOST]),
            port=entry.data.get(CONF_PORT, DEFAULT_PORT),
            session=async_get_clientsession(hass),
            zone_mode=self.zone_mode,
            write_guard=self._check_write_allowed,
        )
        register_endpoint_client(hass, entry.entry_id, self.client)
        self._seq = 0
        self._last_applied_seq = 0
        self._water_low_polls = 0
        self._fault_polls = 0
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=SCAN_INTERVAL,
            always_update=False,
        )

    @property
    def water_low_issue_id(self) -> str:
        """Return the Repairs issue ID for low water."""
        return f"{ISSUE_WATER_LOW}_{self.config_entry.entry_id}"

    @property
    def device_fault_issue_id(self) -> str:
        """Return the Repairs issue ID for a device fault."""
        return f"{ISSUE_DEVICE_FAULT}_{self.config_entry.entry_id}"

    def _next_seq(self) -> int:
        """Return the next monotonic sequence number."""
        self._seq += 1
        return self._seq

    @override
    async def _async_update_data(self) -> PadState:
        """Fetch fresh pad state, ignoring polls older than a completed write."""
        poll_seq = self._next_seq()
        try:
            state = await self.client.get_state()
        except SomnusError as err:
            if poll_seq < self._last_applied_seq and self.data is not None:
                # A write succeeded after this poll began, so this error predates
                # the newer state; keep the fresher data and let the next 30 s
                # poll report any ongoing connection problem.
                return self.data
            async_note_failed_poll(self.hass, self.config_entry)
            raise _translate_poll_error(err) from err

        if poll_seq < self._last_applied_seq and self.data is not None:
            return self.data

        self._last_applied_seq = poll_seq
        async_note_contact(self.hass, self.config_entry.entry_id)
        self._async_update_repair_issues(state)
        return state

    @callback
    def _check_write_allowed(self) -> None:
        """Raise if this coordinator's endpoint was displaced, suspended, or moved."""
        if self.endpoint_generation != get_endpoint_generation(
            self.hass, self.config_entry.entry_id
        ):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="endpoint_changed",
            )

    async def async_set_power(self, side: Side, is_on: bool) -> PadState:
        """Set zone power and immediately publish the returned state."""
        try:
            state = await self.client.set_power({side: is_on})
        except SomnusError as err:
            raise _translate_action_error(err) from err
        self._publish_write_state(state)
        return state

    async def async_set_target_temperature(self, side: Side, temperature: float) -> PadState:
        """Set zone target temperature and immediately publish the returned state."""
        try:
            state = await self.client.set_target_temperature({side: temperature})
        except SomnusError as err:
            raise _translate_action_error(err) from err
        self._publish_write_state(state)
        return state

    @callback
    def _publish_write_state(self, state: PadState) -> None:
        """Publish a write response and advance the applied sequence number."""
        self._last_applied_seq = self._next_seq()
        async_note_contact(self.hass, self.config_entry.entry_id)
        self.async_set_updated_data(state)

    @callback
    def _async_update_repair_issues(self, state: PadState) -> None:
        """Create or clear Repairs issues based on consecutive poll results."""
        any_water_low = state.zone(Side.ZONE_1).water_low or state.zone(Side.ZONE_2).water_low
        if any_water_low:
            self._water_low_polls += 1
            if self._water_low_polls >= REPAIR_POLL_THRESHOLD:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    self.water_low_issue_id,
                    is_fixable=False,
                    is_persistent=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=ISSUE_WATER_LOW,
                )
        else:
            self._water_low_polls = 0
            ir.async_delete_issue(self.hass, DOMAIN, self.water_low_issue_id)

        if state.error:
            self._fault_polls += 1
            if self._fault_polls >= REPAIR_POLL_THRESHOLD:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    self.device_fault_issue_id,
                    is_fixable=False,
                    is_persistent=False,
                    severity=ir.IssueSeverity.ERROR,
                    translation_key=ISSUE_DEVICE_FAULT,
                )
        else:
            self._fault_polls = 0
            ir.async_delete_issue(self.hass, DOMAIN, self.device_fault_issue_id)

    @callback
    def async_clear_issues(self) -> None:
        """Remove all Repairs issues owned by this config entry."""
        ir.async_delete_issue(self.hass, DOMAIN, self.water_low_issue_id)
        ir.async_delete_issue(self.hass, DOMAIN, self.device_fault_issue_id)
