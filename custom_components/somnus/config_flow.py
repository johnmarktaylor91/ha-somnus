"""Config and options flow for the Somnus Lab integration."""

from __future__ import annotations

from typing import Any, Final, override

from homeassistant.config_entries import (
    SOURCE_IGNORE,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
import probatio

from . import (
    async_clear_address_suspended_issue,
    async_clear_legacy_issues,
    async_has_reserved_endpoint,
    async_reserve_endpoint,
    clear_last_seen_host,
    drop_dhcp_key,
    get_endpoint_lock,
    pause_entry,
    unbind_paused_host,
)
from .const import (
    CONF_ADDRESS_SUSPENDED,
    CONF_LAST_SEEN_HOST,
    CONF_ZONE_MODE,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DOMAIN,
    GENERIC_HOSTNAME,
    LOGGER,
    parse_ip_address,
    parse_ip_endpoint,
)
from .coordinator import (
    SomnusConfigEntry,
    bump_endpoint_generation,
    get_endpoint_generation,
    get_entry_zone_mode,
)
from .observations import (
    abort_discovery_cards,
    current_dhcp_sequence,
    has_different_observed_mac,
    is_current_dhcp_observation,
    is_latest_arrival,
    latest_dhcp_sequence,
    note_arrival,
    record_dhcp_observation,
    record_entry_observed_mac,
    resolve_bind_identity,
    sync_entry_observed_macs,
    with_observed_macs,
)
from .somnus_local import (
    SomnusClient,
    SomnusConnectionError,
    SomnusHTTPError,
    SomnusProtocolError,
    SomnusRequestError,
    SomnusServerError,
    ZoneMode,
)

_INVALID_ENDPOINT_LOGGED_KEY: Final = f"{DOMAIN}_invalid_endpoint_logged"
_RELOADABLE: Final = (
    ConfigEntryState.LOADED,
    ConfigEntryState.SETUP_IN_PROGRESS,
    ConfigEntryState.SETUP_RETRY,
)

_PORT_VALIDATOR = probatio.All(probatio.Coerce(int), probatio.Range(min=1, max=65535))
_ZONE_MODE_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=[ZoneMode.SINGLE.value, ZoneMode.DUAL.value],
        translation_key=CONF_ZONE_MODE,
    )
)


def _entry_endpoint_key(hass: HomeAssistant, entry: ConfigEntry) -> tuple[str, int] | None:
    """Return canonical (ip, port) for a stored entry, or None if unbound or invalid."""
    if entry.data.get(CONF_ADDRESS_SUSPENDED) and CONF_HOST not in entry.data:
        return None
    raw_host = entry.data.get(CONF_HOST, "")
    raw_port = entry.data.get(CONF_PORT, DEFAULT_PORT)
    try:
        return parse_ip_endpoint(raw_host, raw_port)
    except ValueError:
        logged: set[str] = hass.data.setdefault(_INVALID_ENDPOINT_LOGGED_KEY, set())
        if entry.entry_id not in logged:
            logged.add(entry.entry_id)
            LOGGER.warning(
                "Ignoring config entry %s with invalid IP endpoint %r:%r during "
                "conflict checks; reconfigure or remove that entry to repair it",
                entry.entry_id,
                raw_host,
                raw_port,
            )
        return None


def _find_entries_by_endpoint(
    hass: HomeAssistant,
    target_key: tuple[str, int],
    *,
    exclude_entry_id: str | None = None,
    include_suspended: bool = True,
) -> list[ConfigEntry]:
    """Return config entries matching target_key by canonical IP and port."""
    matches: list[ConfigEntry] = []
    for entry in hass.config_entries.async_entries(DOMAIN, include_ignore=False):
        if entry.entry_id == exclude_entry_id:
            continue
        if not include_suspended and entry.data.get(CONF_ADDRESS_SUSPENDED):
            continue
        if _entry_endpoint_key(hass, entry) == target_key:
            matches.append(entry)
    return matches


def _find_entries_by_host(hass: HomeAssistant, target_ip: str) -> list[ConfigEntry]:
    """Return every config entry (paused ones too) bound to target_ip."""
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN, include_ignore=False)
        if (entry_key := _entry_endpoint_key(hass, entry)) is not None and entry_key[0] == target_ip
    ]


async def _async_validate_pad(hass: HomeAssistant, host: str, port: int) -> str | None:
    """Validate that a working Somnus pad answers at host:port; return error key or None."""
    client = SomnusClient(
        host=host,
        port=port,
        session=async_get_clientsession(hass),
    )
    try:
        await client.get_state()
    except SomnusConnectionError:
        return "cannot_connect"
    except SomnusProtocolError, SomnusHTTPError, SomnusRequestError, SomnusServerError:
        return "not_somnus"
    except Exception:
        LOGGER.exception("Unexpected exception while validating Somnus pad at %s:%s", host, port)
        return "unknown"
    return None


def current_last_seen_observation(
    hass: HomeAssistant, entry: ConfigEntry
) -> tuple[str, str, int] | None:
    """Return (mac, host, sequence) when entry has a current DHCP suggestion elsewhere."""
    seen = entry.data.get(CONF_LAST_SEEN_HOST)
    current = entry.data.get(CONF_HOST)
    mac = entry.unique_id
    if not isinstance(seen, str) or not seen or seen == current or not isinstance(mac, str):
        return None
    sequence = current_dhcp_sequence(hass, mac, (seen, DEFAULT_PORT))
    if sequence is None:
        return None
    return mac, seen, sequence


def _is_expected_observation_current(
    hass: HomeAssistant,
    entry: ConfigEntry,
    expected: tuple[str, str, int],
) -> bool:
    """Return True when the pinned Repairs suggestion is still current for both MAC and host."""
    mac, host, sequence = expected
    return (
        entry.unique_id == mac
        and entry.data.get(CONF_LAST_SEEN_HOST) == host
        and is_current_dhcp_observation(hass, mac, (host, DEFAULT_PORT), sequence)
    )


def _clear_stale_last_seen_hosts(hass: HomeAssistant, mac: str, host: str) -> None:
    """Clear stored last-seen suggestions contradicted by DHCP observing mac at host."""
    for entry in hass.config_entries.async_entries(DOMAIN, include_ignore=False):
        seen = entry.data.get(CONF_LAST_SEEN_HOST)
        if not isinstance(seen, str):
            continue
        if (entry.unique_id != mac and seen == host) or (entry.unique_id == mac and seen != host):
            clear_last_seen_host(hass, entry)


def _has_endpoint_conflict(
    hass: HomeAssistant,
    target_key: tuple[str, int],
    *,
    exclude_entry_id: str | None = None,
    include_suspended: bool = True,
) -> bool:
    """Return True when target_key is held by a conflicting entry or active reservation."""
    conflicts = _find_entries_by_endpoint(
        hass,
        target_key,
        exclude_entry_id=exclude_entry_id,
        include_suspended=include_suspended,
    )
    return bool(conflicts or async_has_reserved_endpoint(hass, target_key))


def _entry_state_abort_reason(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    expected_generation: int,
    expected_observation: tuple[str, str, int] | None,
) -> str | None:
    """Return an abort reason when entry changed since the form opened or its suggestion expired."""
    entry_changed = (
        hass.config_entries.async_get_entry(entry.entry_id) is None
        or get_endpoint_generation(hass, entry.entry_id) != expected_generation
    )
    observation_outdated = (
        expected_observation is not None
        and not _is_expected_observation_current(hass, entry, expected_observation)
    )
    if observation_outdated and (not entry_changed or entry.data.get(CONF_ADDRESS_SUSPENDED)):
        return "last_seen_outdated"
    if entry_changed:
        return "entry_changed"
    return None


def _check_bind_target(
    hass: HomeAssistant,
    target_key: tuple[str, int],
    *,
    entry: ConfigEntry | None = None,
    moving_paused: bool = False,
    expected_generation: int | None = None,
    expected_observation: tuple[str, str, int] | None = None,
) -> str | None:
    """Return an abort reason when entry state changed or target_key conflicts, else None."""
    if (
        entry is not None
        and expected_generation is not None
        and (
            state_reason := _entry_state_abort_reason(
                hass,
                entry,
                expected_generation=expected_generation,
                expected_observation=expected_observation,
            )
        )
    ):
        return state_reason
    if _has_endpoint_conflict(
        hass,
        target_key,
        exclude_entry_id=None if entry is None else entry.entry_id,
        include_suspended=not moving_paused,
    ):
        return "already_configured"
    return None


async def async_remove_entry_at_generation(
    hass: HomeAssistant,
    entry_id: str,
    *,
    expected_generation: int,
) -> str | None:
    """Remove entry_id under the endpoint lock only if its generation matches."""
    async with get_endpoint_lock(hass):
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            return None
        if get_endpoint_generation(hass, entry.entry_id) != expected_generation:
            return "entry_changed"
        await hass.config_entries.async_remove(entry.entry_id)
    return None


async def async_validate_and_rebind_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    host: str,
    port: int,
    *,
    expected_generation: int,
    expected_observation: tuple[str, str, int] | None = None,
) -> tuple[str | None, str | None]:
    """Validate host:port and bind entry to it, resuming if paused.

    Returns (error_key, abort_reason). Two entries are never bound to the same address at
    once: active entries always block, and when a paused entry is bound to an address held
    only by another paused entry (such as two swapped pads), the other paused entry's stale
    host binding is released while it stays paused. Both expected_generation and any
    expected_observation are checked before probing and rechecked under the endpoint lock
    at commit.
    """
    target_key = (host, port)
    moving_paused = bool(entry.data.get(CONF_ADDRESS_SUSPENDED))
    if (
        abort_reason := _check_bind_target(
            hass,
            target_key,
            entry=entry,
            moving_paused=moving_paused,
            expected_generation=expected_generation,
            expected_observation=expected_observation,
        )
    ) is not None:
        return None, abort_reason

    error = await _async_validate_pad(hass, host, port)
    if error is not None:
        return error, None

    async with get_endpoint_lock(hass):
        if (
            abort_reason := _check_bind_target(
                hass,
                target_key,
                entry=entry,
                moving_paused=moving_paused,
                expected_generation=expected_generation,
                expected_observation=expected_observation,
            )
        ) is not None:
            return None, abort_reason
        if moving_paused:
            for other in _find_entries_by_endpoint(
                hass,
                target_key,
                exclude_entry_id=entry.entry_id,
                include_suspended=True,
            ):
                unbind_paused_host(hass, other)
        async_reserve_endpoint(hass, target_key)
        drop_dhcp_key(hass, entry)
        assigned_mac, observed_macs = resolve_bind_identity(
            hass,
            host,
            current_mac=entry.unique_id,
            entry=entry,
        )
        bump_endpoint_generation(hass, entry.entry_id)
        async_clear_address_suspended_issue(hass, entry.entry_id)
        async_clear_legacy_issues(hass, entry.entry_id)
        updated_data = with_observed_macs(
            {
                k: v
                for k, v in entry.data.items()
                if k not in (CONF_ADDRESS_SUSPENDED, CONF_LAST_SEEN_HOST)
            },
            observed_macs,
        )
        updated_data[CONF_HOST] = host
        updated_data[CONF_PORT] = port
        hass.config_entries.async_update_entry(entry, data=updated_data, unique_id=assigned_mac)
        sync_entry_observed_macs(hass, entry)
        hass.config_entries.async_schedule_reload(entry.entry_id)
    return None, None


def _build_user_schema(
    host: str | None = None,
    port: int = DEFAULT_PORT,
    zone_mode: str = ZoneMode.SINGLE.value,
) -> probatio.Schema:
    """Build the schema for the user config step."""
    host_field = (
        probatio.Required(CONF_HOST) if host is None else probatio.Required(CONF_HOST, default=host)
    )
    return probatio.Schema(
        {
            host_field: str,
            probatio.Required(CONF_PORT, default=port): _PORT_VALIDATOR,
            probatio.Required(CONF_ZONE_MODE, default=zone_mode): _ZONE_MODE_SELECTOR,
        }
    )


def build_address_schema(host: str | None, port: int) -> probatio.Schema:
    """Build the host and port schema shared by Reconfigure and Repairs."""
    host_field = (
        probatio.Required(CONF_HOST) if not host else probatio.Required(CONF_HOST, default=host)
    )
    return probatio.Schema(
        {
            host_field: str,
            probatio.Required(CONF_PORT, default=port): _PORT_VALIDATOR,
        }
    )


def _build_discovery_confirm_schema(
    *,
    include_port: bool,
    port: int = DEFAULT_PORT,
    zone_mode: str = ZoneMode.SINGLE.value,
) -> probatio.Schema:
    """Build the schema for the DHCP discovery confirmation step."""
    schema: dict[Any, Any] = {}
    if include_port:
        schema[probatio.Required(CONF_PORT, default=port)] = _PORT_VALIDATOR
    schema[probatio.Required(CONF_ZONE_MODE, default=zone_mode)] = _ZONE_MODE_SELECTOR
    return probatio.Schema(schema)


class SomnusConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Somnus Lab."""

    VERSION = 1

    _discovered_host: str = ""
    _discovered_mac: str = ""
    _discovered_port: int = DEFAULT_PORT
    _needs_port: bool = False
    _observation_endpoint: tuple[str, int] = ("", DEFAULT_PORT)
    _observation_sequence: int = 0
    _reconfigure_generation: int | None = None

    def _abort_dhcp(self, reason: str) -> ConfigFlowResult:
        """Drop any DHCP discovery key from flow context before aborting."""
        self.context.pop("discovery_key", None)
        return self.async_abort(reason=reason)

    async def _async_validate_and_reserve_new(
        self, target_key: tuple[str, int]
    ) -> tuple[str | None, bool, dict[str, str]]:
        """Validate a new manual endpoint and atomically reserve it under the endpoint lock."""
        if _check_bind_target(self.hass, target_key) is not None:
            return None, True, {}
        host, port = target_key
        error = await _async_validate_pad(self.hass, host, port)
        if error is not None:
            return error, False, {}
        async with get_endpoint_lock(self.hass):
            if _check_bind_target(self.hass, target_key) is not None:
                return None, True, {}
            assigned_mac, observed_macs = resolve_bind_identity(
                self.hass,
                host,
                current_mac=self.unique_id,
                exclude_flow_id=self.flow_id,
            )
            if assigned_mac is not None:
                await self.async_set_unique_id(assigned_mac, raise_on_progress=False)
            async_reserve_endpoint(self.hass, target_key)
        return None, False, observed_macs

    def _move_unpaused_entry(self, mac_entry: ConfigEntry, host: str) -> None:
        """Move an unpaused entry to a free address observed for its MAC."""
        bump_endpoint_generation(self.hass, mac_entry.entry_id)
        self.hass.config_entries.async_update_entry(
            mac_entry, data={**mac_entry.data, CONF_HOST: host}
        )
        if mac_entry.state in _RELOADABLE:
            self.hass.config_entries.async_schedule_reload(mac_entry.entry_id)

    def _handle_ignored_mac_dhcp(self, host: str, *, observe: bool) -> ConfigFlowResult:
        """Pause any configured entry at host while keeping the ignored pad's card off."""
        if observe:
            for entry in _find_entries_by_host(self.hass, host):
                pause_entry(self.hass, entry)
        return self._abort_dhcp("already_configured")

    def _handle_known_mac_dhcp(
        self,
        mac_entry: ConfigEntry,
        host: str,
        *,
        observe: bool,
    ) -> ConfigFlowResult:
        """Apply a DHCP observation for a MAC that an existing entry holds."""
        if mac_entry.source == SOURCE_IGNORE:
            return self._handle_ignored_mac_dhcp(host, observe=observe)
        bound = _find_entries_by_host(self.hass, host)
        others = [entry for entry in bound if entry.entry_id != mac_entry.entry_id]
        if others:
            if observe:
                for other in others:
                    pause_entry(self.hass, other)
                pause_entry(self.hass, mac_entry, last_seen_host=host)
            return self._abort_dhcp("already_configured")
        if mac_entry.data.get(CONF_ADDRESS_SUSPENDED):
            if observe:
                pause_entry(self.hass, mac_entry, last_seen_host=host)
            return self._abort_dhcp("already_configured")
        if observe and mac_entry not in bound:
            self._move_unpaused_entry(mac_entry, host)
        drop_dhcp_key(self.hass, mac_entry)
        return self._abort_dhcp("already_configured")

    def _adopt_manual_entry(self, adopted: ConfigEntry, mac: str) -> ConfigFlowResult:
        """Assign mac to a manual entry matched at its IP address."""
        self.hass.config_entries.async_update_entry(
            adopted, data=with_observed_macs(adopted.data, None), unique_id=mac
        )
        sync_entry_observed_macs(self.hass, adopted)
        drop_dhcp_key(self.hass, adopted)
        if adopted.state in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS):
            self.hass.config_entries.async_schedule_reload(adopted.entry_id)
        return self._abort_dhcp("already_configured")

    def _handle_bound_unknown_mac_dhcp(
        self,
        bound: list[ConfigEntry],
        host: str,
        mac: str,
        *,
        observe: bool,
    ) -> ConfigFlowResult:
        """Apply a DHCP observation of an unknown MAC at an address entries are bound to."""
        if (
            len(bound) == 1
            and bound[0].unique_id is None
            and not bound[0].data.get(CONF_ADDRESS_SUSPENDED)
        ):
            if has_different_observed_mac(self.hass, bound[0], host, mac):
                pause_entry(self.hass, bound[0])
                return self._abort_dhcp("already_configured")
            return self._adopt_manual_entry(bound[0], mac)

        if observe:
            for entry in bound:
                if (
                    entry.unique_id is not None
                    or entry.data.get(CONF_ADDRESS_SUSPENDED)
                    or record_entry_observed_mac(self.hass, entry, host, mac)
                ):
                    pause_entry(self.hass, entry)
        return self._abort_dhcp("already_configured")

    async def _async_check_discovery_locked(
        self,
        host: str,
        mac: str,
        port: int | None = None,
        *,
        observe: bool = True,
        reserve: bool = False,
    ) -> ConfigFlowResult | None:
        """Evaluate a DHCP discovery under the endpoint lock and optionally reserve it."""
        async with get_endpoint_lock(self.hass):
            if not is_current_dhcp_observation(
                self.hass, mac, self._observation_endpoint, self._observation_sequence
            ):
                return self._abort_dhcp("discovery_outdated")
            if observe:
                _clear_stale_last_seen_hosts(self.hass, mac, host)
            mac_entry = self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, mac)
            if mac_entry is not None:
                return self._handle_known_mac_dhcp(mac_entry, host, observe=observe)
            bound = _find_entries_by_host(self.hass, host)
            if bound:
                return self._handle_bound_unknown_mac_dhcp(bound, host, mac, observe=observe)
            if port is not None:
                target_key = (host, port)
                if async_has_reserved_endpoint(self.hass, target_key):
                    return self._abort_dhcp("already_configured")
                if reserve:
                    resolve_bind_identity(
                        self.hass,
                        host,
                        current_mac=self.unique_id,
                        exclude_flow_id=self.flow_id,
                    )
                    async_reserve_endpoint(self.hass, target_key)
        return None

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: SomnusConfigEntry,
    ) -> SomnusOptionsFlowHandler:
        """Return the options flow handler for a config entry."""
        return SomnusOptionsFlowHandler()

    @override
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle manual setup initiated by the user."""
        if user_input is None:
            return self.async_show_form(
                step_id="user",
                data_schema=_build_user_schema(),
            )

        raw_host = user_input[CONF_HOST].strip()
        port = int(user_input[CONF_PORT])
        zone_mode = str(user_input[CONF_ZONE_MODE])
        errors: dict[str, str] = {}

        try:
            target_key = parse_ip_endpoint(raw_host, port)
        except ValueError:
            host = raw_host
            errors[CONF_HOST] = "invalid_ip"
        else:
            host, port = target_key
            error, is_duplicate, observed_macs = await self._async_validate_and_reserve_new(
                target_key
            )
            if is_duplicate:
                return self.async_abort(reason="already_configured")
            if error is None:
                return self.async_create_entry(
                    title=DEFAULT_NAME,
                    data=with_observed_macs({CONF_HOST: host, CONF_PORT: port}, observed_macs),
                    options={CONF_ZONE_MODE: zone_mode},
                )
            errors["base"] = error

        return self.async_show_form(
            step_id="user",
            data_schema=_build_user_schema(host=host, port=port, zone_mode=zone_mode),
            errors=errors,
        )

    @override
    async def async_step_dhcp(self, discovery_info: DhcpServiceInfo) -> ConfigFlowResult:
        """Handle DHCP discovery of a Somnus Sleep Pad."""
        mac = format_mac(discovery_info.macaddress)
        host = parse_ip_address(discovery_info.ip)
        arrival = note_arrival(self.hass, mac)
        if discovery_info.hostname.lower().startswith(GENERIC_HOSTNAME) and not (
            self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, mac)
        ):
            # Check before recording anything, so an unrelated device with the same
            # default name can neither raise a card nor pause a configured pad.
            if await _async_validate_pad(self.hass, host, DEFAULT_PORT) is not None:
                return self._abort_dhcp("not_somnus")
            if not is_latest_arrival(self.hass, mac, arrival):
                return self._abort_dhcp("discovery_outdated")
        self._observation_endpoint = (host, DEFAULT_PORT)
        previous_sequence = latest_dhcp_sequence(self.hass, mac)
        self._observation_sequence = record_dhcp_observation(
            self.hass, mac, self._observation_endpoint
        )
        if self._observation_sequence != previous_sequence:
            abort_discovery_cards(self.hass, host, mac=mac, exclude_flow_id=self.flow_id)
        if abort := await self._async_check_discovery_locked(host, mac, observe=True):
            return abort
        await self.async_set_unique_id(mac)

        self._discovered_host = host
        self._discovered_mac = mac
        self._discovered_port = DEFAULT_PORT
        self.context["title_placeholders"] = {"host": host}

        probe_error = await _async_validate_pad(
            self.hass, self._discovered_host, self._discovered_port
        )
        self._needs_port = probe_error is not None
        check_port = None if self._needs_port else self._discovered_port
        if abort := await self._async_check_discovery_locked(
            self._discovered_host, self._discovered_mac, check_port, observe=True
        ):
            return abort
        return await self.async_step_discovery_confirm()

    async def _async_confirm_discovery_submit(
        self, port: int, zone_mode: str, *, include_port: bool
    ) -> tuple[ConfigFlowResult | None, str | None]:
        """Validate a discovery confirmation submission; return (result, error_key)."""
        if self._needs_port or include_port:
            if abort := await self._async_check_discovery_locked(
                self._discovered_host, self._discovered_mac, port, observe=False
            ):
                return abort, None
            error = await _async_validate_pad(self.hass, self._discovered_host, port)
            if error is not None:
                self._needs_port = True
                return None, error
        if abort := await self._async_check_discovery_locked(
            self._discovered_host,
            self._discovered_mac,
            port,
            observe=False,
            reserve=True,
        ):
            return abort, None
        self.context.pop("discovery_key", None)
        return (
            self.async_create_entry(
                title=DEFAULT_NAME,
                data={CONF_HOST: self._discovered_host, CONF_PORT: port},
                options={CONF_ZONE_MODE: zone_mode},
            ),
            None,
        )

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm a DHCP-discovered pad at an unoccupied address."""
        errors: dict[str, str] = {}
        port = self._discovered_port
        zone_mode = ZoneMode.SINGLE.value

        if user_input is not None:
            port = int(user_input.get(CONF_PORT, self._discovered_port))
            zone_mode = str(user_input.get(CONF_ZONE_MODE, ZoneMode.SINGLE.value))
            result, error = await self._async_confirm_discovery_submit(
                port, zone_mode, include_port=CONF_PORT in user_input
            )
            if result is not None:
                return result
            if error is not None:
                errors["base"] = error

        return self.async_show_form(
            step_id="discovery_confirm",
            data_schema=_build_discovery_confirm_schema(
                include_port=self._needs_port,
                port=port,
                zone_mode=zone_mode,
            ),
            description_placeholders={"host": self._discovered_host},
            errors=errors,
        )

    def _show_reconfigure_form(
        self,
        entry: ConfigEntry,
        *,
        host: str | None = None,
        port: int | None = None,
        errors: dict[str, str] | None = None,
        from_entry: bool = False,
    ) -> ConfigFlowResult:
        """Record the entry's current generation and display the Reconfigure form."""
        self._reconfigure_generation = get_endpoint_generation(self.hass, entry.entry_id)
        if from_entry:
            bound_host = (
                None if entry.data.get(CONF_ADDRESS_SUSPENDED) else entry.data.get(CONF_HOST)
            )
            try:
                host = parse_ip_address(bound_host)
            except ValueError:
                host = None
            port = int(entry.data.get(CONF_PORT, DEFAULT_PORT))
        form_port = int(entry.data.get(CONF_PORT, DEFAULT_PORT)) if port is None else port
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=build_address_schema(host, form_port),
            errors=errors or {},
        )

    def _resolve_reconfigure_entry_changed(self, entry_id: str) -> ConfigFlowResult:
        """Abort if removed, else refresh the Reconfigure form from current entry state."""
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            return self.async_abort(reason="entry_changed")
        return self._show_reconfigure_form(entry, errors={"base": "entry_changed"}, from_entry=True)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguration of host and port for an existing entry."""
        reconfigure_entry = self._get_reconfigure_entry()
        if user_input is None:
            return self._show_reconfigure_form(reconfigure_entry, from_entry=True)

        expected_generation = self._reconfigure_generation
        if expected_generation is None or expected_generation != get_endpoint_generation(
            self.hass, reconfigure_entry.entry_id
        ):
            return self._show_reconfigure_form(
                reconfigure_entry, errors={"base": "entry_changed"}, from_entry=True
            )

        raw_host = user_input[CONF_HOST].strip()
        port = int(user_input[CONF_PORT])
        try:
            host, port = parse_ip_endpoint(raw_host, port)
        except ValueError:
            return self._show_reconfigure_form(
                reconfigure_entry,
                host=raw_host,
                port=port,
                errors={CONF_HOST: "invalid_ip"},
            )

        error, abort_reason = await async_validate_and_rebind_entry(
            self.hass,
            reconfigure_entry,
            host,
            port,
            expected_generation=expected_generation,
        )
        if abort_reason == "entry_changed":
            return self._resolve_reconfigure_entry_changed(reconfigure_entry.entry_id)
        if abort_reason is not None:
            return self.async_abort(reason=abort_reason)
        if error is None:
            return self.async_abort(reason="reconfigure_successful")
        if (
            self.hass.config_entries.async_get_entry(reconfigure_entry.entry_id) is None
            or get_endpoint_generation(self.hass, reconfigure_entry.entry_id) != expected_generation
        ):
            return self._resolve_reconfigure_entry_changed(reconfigure_entry.entry_id)
        return self._show_reconfigure_form(
            reconfigure_entry, host=host, port=port, errors={"base": error}
        )


class SomnusOptionsFlowHandler(OptionsFlowWithReload):
    """Handle options flow for Somnus Lab."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Configure the zone mode option."""
        if user_input is not None:
            return self.async_create_entry(data={CONF_ZONE_MODE: str(user_input[CONF_ZONE_MODE])})

        current_mode = get_entry_zone_mode(self.config_entry).value
        return self.async_show_form(
            step_id="init",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_ZONE_MODE, default=current_mode): _ZONE_MODE_SELECTOR,
                }
            ),
        )
