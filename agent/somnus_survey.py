#!/usr/bin/env python3
"""Read-only Home Assistant survey and Somnus automation matcher (stdlib only).

Reads HA_URL and HA_TOKEN from the environment, inspects states, services,
config entries, and (over stdlib WebSocket when available) the entity, device,
and area registries plus in-progress config flows, matches the home against
agent/catalogue.yaml (or its generated agent/catalogue.json fallback), and
prints a JSON report.

Never sends POST, PUT, PATCH, or DELETE requests. Never prints HA_TOKEN.
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
from http.client import HTTPMessage
import json
import os
from pathlib import Path
import socket
import ssl
import struct
import sys
from typing import IO, Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

DEFAULT_CATALOGUE_YAML = Path(__file__).resolve().parent / "catalogue.yaml"
DEFAULT_CATALOGUE_JSON = Path(__file__).resolve().parent / "catalogue.json"
DEFAULT_TIMEOUT = 10.0
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
FLOW_PROGRESS_COMMAND = "config_entries/flow/progress"
FAHRENHEIT_PAD_RANGE = (54, 108)


class SurveyError(Exception):
    """Base error for Somnus survey failures (never carries secret tokens)."""


class SurveyAuthError(SurveyError):
    """Raised when Home Assistant rejects authentication."""


class SurveyTransportError(SurveyError):
    """Raised when an HTTP or WebSocket read fails."""


@dataclass(frozen=True)
class EntityInfo:
    """Normalized read-only view of a Home Assistant entity or notify service."""

    entity_id: str
    domain: str
    state: str
    friendly_name: str
    device_class: str | None
    unit: str | None
    attributes: dict[str, Any]
    area_id: str | None
    area_name: str | None
    integration: str | None
    source: str


@dataclass(frozen=True)
class HomeInventory:
    """Read-only snapshot of a Home Assistant instance."""

    ha_version: str
    unit_system: str
    registry_source: str
    warnings: tuple[str, ...]
    config_entries: tuple[dict[str, Any], ...]
    entities: tuple[EntityInfo, ...]
    temperature_unit: str = ""
    areas: tuple[str, ...] = ()
    # None means in-progress config flows could not be read (REST-only mode).
    flows_in_progress: tuple[dict[str, Any], ...] | None = None


@dataclass(frozen=True)
class SomnusSummary:
    """Somnus integration entities and config entries found in the home."""

    configured: bool
    zone_mode_inferred: str
    config_entries: tuple[dict[str, Any], ...]
    climate: tuple[str, ...]
    temperature: tuple[str, ...]
    water_low: tuple[str, ...]
    fault: tuple[str, ...]
    all_entity_ids: frozenset[str]


class _SocketBuffer:
    """Buffered byte reader over a raw or TLS socket."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._buf = bytearray()

    def read_until(self, marker: bytes, max_bytes: int = 65536) -> bytes:
        """Read bytes until marker appears (inclusive)."""
        while True:
            idx = self._buf.find(marker)
            if idx != -1:
                end = idx + len(marker)
                out = bytes(self._buf[:end])
                del self._buf[:end]
                return out
            if len(self._buf) > max_bytes:
                raise SurveyTransportError("WebSocket handshake header too large")
            chunk = self._sock.recv(4096)
            if not chunk:
                raise SurveyTransportError("Connection closed during WebSocket handshake")
            self._buf.extend(chunk)

    def read_exact(self, length: int) -> bytes:
        """Read exactly length bytes from the buffered socket."""
        while len(self._buf) < length:
            chunk = self._sock.recv(max(4096, length - len(self._buf)))
            if not chunk:
                raise SurveyTransportError("Unexpected EOF reading WebSocket frame")
            self._buf.extend(chunk)
        out = bytes(self._buf[:length])
        del self._buf[:length]
        return out


class _StdlibWebSocket:
    """Minimal RFC 6455 client using only the Python standard library."""

    def __init__(self, sock: socket.socket, reader: _SocketBuffer) -> None:
        self._sock = sock
        self._reader = reader

    @classmethod
    def connect(cls, base_url: str, timeout: float) -> _StdlibWebSocket:
        """Open a WebSocket connection to <base_url>/api/websocket."""
        parsed = urlparse(base_url.rstrip("/"))
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise SurveyTransportError("HA_URL must start with http:// or https://")
        use_tls = parsed.scheme == "https"
        port = parsed.port or (443 if use_tls else 80)
        ws_path = f"{parsed.path}/api/websocket" if parsed.path else "/api/websocket"
        raw_sock = socket.create_connection((parsed.hostname, port), timeout=timeout)
        sock: socket.socket = (
            ssl.create_default_context().wrap_socket(raw_sock, server_hostname=parsed.hostname)
            if use_tls
            else raw_sock
        )
        sock.settimeout(timeout)
        try:
            reader = _perform_ws_handshake(sock, parsed.netloc, ws_path)
        except Exception:
            sock.close()
            raise
        return cls(sock, reader)

    def send_json(self, payload: dict[str, Any]) -> None:
        """Send a masked text WebSocket frame containing JSON."""
        self._send_frame(0x1, json.dumps(payload).encode("utf-8"))

    def _send_frame(self, opcode: int, data: bytes) -> None:
        mask_key = os.urandom(4)
        length = len(data)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
        self._sock.sendall(bytes(header) + masked)

    def recv_json(self) -> dict[str, Any]:
        """Receive the next JSON text message, handling fragmentation and pings."""
        fragments = bytearray()
        while True:
            b1, b2 = self._reader.read_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            payload = self._read_frame_payload(b2)
            if opcode == 0x9:  # ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                raise SurveyTransportError("WebSocket closed by server")
            fragments.extend(payload)
            if fin:
                decoded = json.loads(fragments.decode("utf-8"))
                if not isinstance(decoded, dict):
                    raise SurveyTransportError("Expected JSON object on WebSocket")
                return decoded

    def _read_frame_payload(self, second_byte: int) -> bytes:
        masked = bool(second_byte & 0x80)
        length = second_byte & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._reader.read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._reader.read_exact(8))[0]
        mask_key = self._reader.read_exact(4) if masked else b""
        data = self._reader.read_exact(length)
        if masked:
            return bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
        return data

    def close(self) -> None:
        """Send a close frame and close the underlying socket."""
        try:
            self._send_frame(0x8, b"")
        except OSError:
            pass
        finally:
            self._sock.close()


def _perform_ws_handshake(sock: socket.socket, host_header: str, ws_path: str) -> _SocketBuffer:
    """Perform HTTP/1.1 GET Upgrade handshake and validate Sec-WebSocket-Accept."""
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    request_lines = [
        f"GET {ws_path} HTTP/1.1",
        f"Host: {host_header}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {key}",
        "Sec-WebSocket-Version: 13",
        "",
        "",
    ]
    sock.sendall("\r\n".join(request_lines).encode("ascii"))
    reader = _SocketBuffer(sock)
    raw_headers = reader.read_until(b"\r\n\r\n").decode("iso-8859-1")
    lines = raw_headers.split("\r\n")
    if not lines or " 101 " not in lines[0]:
        status = lines[0] if lines else "empty response"
        raise SurveyTransportError(f"WebSocket upgrade rejected: {status}")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    expected = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode(
        "ascii"
    )
    if headers.get("sec-websocket-accept") != expected:
        raise SurveyTransportError("WebSocket Sec-WebSocket-Accept mismatch")
    return reader


def _validate_base_url(ha_url: str) -> str:
    """Validate and normalize HA_URL."""
    cleaned = ha_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise SurveyError("HA_URL must be a valid http:// or https:// URL")
    return cleaned


class _NoRedirectHandler(HTTPRedirectHandler):
    """Refuse HTTP redirects so the bearer token is never re-sent to another URL."""

    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> Request | None:
        return None


_OPENER = build_opener(_NoRedirectHandler())


def _http_get_json(base_url: str, path: str, token: str, timeout: float) -> Any:
    """Send a strictly read-only HTTP GET request and parse JSON."""
    url = f"{base_url}{path}"
    req = Request(
        url,
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
    )
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
    except HTTPError as err:
        if err.code in (401, 403):
            msg = f"Authentication failed on GET {path} (HTTP {err.code})"
            raise SurveyAuthError(msg) from None
        if 300 <= err.code < 400:
            raise SurveyTransportError(
                f"HTTP {err.code} redirect on GET {path}; redirects are not followed. "
                "Set HA_URL to the final address."
            ) from None
        raise SurveyTransportError(f"HTTP {err.code} on GET {path}") from None
    except URLError as err:
        raise SurveyTransportError(f"Could not reach {base_url}{path}: {err.reason}") from None
    except OSError as err:
        raise SurveyTransportError(f"Network error on GET {path}: {err}") from None

    try:
        return json.loads(body)
    except json.JSONDecodeError as err:
        raise SurveyTransportError(f"Invalid JSON from GET {path}: {err.msg}") from None


def _fetch_registries_ws(base_url: str, token: str, timeout: float) -> dict[str, list[Any]]:
    """Fetch entity, device, area registries and config entries via read-only WS commands."""
    ws = _StdlibWebSocket.connect(base_url, timeout)
    try:
        hello = ws.recv_json()
        if hello.get("type") != "auth_required":
            raise SurveyTransportError(f"Unexpected WS greeting: {hello.get('type')}")
        ws.send_json({"type": "auth", "access_token": token})
        auth_reply = ws.recv_json()
        if auth_reply.get("type") != "auth_ok":
            raise SurveyAuthError("WebSocket authentication failed")

        commands = [
            (1, "entity_registry", "config/entity_registry/list"),
            (2, "device_registry", "config/device_registry/list"),
            (3, "area_registry", "config/area_registry/list"),
            (4, "config_entries", "config_entries/get"),
        ]
        results: dict[str, list[Any]] = {}
        for msg_id, key, cmd_type in commands:
            ws.send_json({"id": msg_id, "type": cmd_type})
            results[key] = _read_ws_result(ws, msg_id, cmd_type)
        ws.send_json({"id": 5, "type": FLOW_PROGRESS_COMMAND})
        try:
            results["flows_in_progress"] = _read_ws_result(ws, 5, FLOW_PROGRESS_COMMAND)
        except SurveyTransportError as err:
            # Optional read: registries are still valid, so report it instead of failing.
            results["ws_warnings"] = [f"Could not read in-progress config flows: {err}"]
        return results
    finally:
        ws.close()


def _read_ws_result(ws: _StdlibWebSocket, msg_id: int, cmd_type: str) -> list[Any]:
    """Read WebSocket frames until the matching result id arrives."""
    for _ in range(32):
        msg = ws.recv_json()
        if msg.get("id") != msg_id:
            continue
        if not msg.get("success", False):
            err = msg.get("error", {})
            code = err.get("code", "unknown") if isinstance(err, dict) else "unknown"
            raise SurveyTransportError(f"WS {cmd_type} failed ({code})")
        result = msg.get("result")
        return result if isinstance(result, list) else []
    raise SurveyTransportError(f"Timed out waiting for WS reply to {cmd_type}")


def collect_home_inventory(
    ha_url: str,
    token: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    rest_only: bool = False,
) -> HomeInventory:
    """Collect a read-only snapshot of states, services, config entries, and registries."""
    base_url = _validate_base_url(ha_url)
    warnings: list[str] = []

    config_raw = _http_get_json(base_url, "/api/config", token, timeout)
    states_raw = _http_get_json(base_url, "/api/states", token, timeout)
    if not isinstance(config_raw, dict) or not isinstance(states_raw, list):
        raise SurveyTransportError("Unexpected payload shape from /api/config or /api/states")

    services_raw = _optional_rest_list(base_url, "/api/services", token, timeout, warnings)
    registries, registry_source = _collect_registries(
        base_url, token, timeout, rest_only=rest_only, warnings=warnings
    )

    return build_home_inventory(
        config=config_raw,
        states=states_raw,
        services=services_raw,
        entity_registry=registries["entity_registry"],
        device_registry=registries["device_registry"],
        area_registry=registries["area_registry"],
        config_entries=registries["config_entries"],
        flows_in_progress=registries.get("flows_in_progress"),
        registry_source=registry_source,
        warnings=warnings,
    )


def _optional_rest_list(
    base_url: str, path: str, token: str, timeout: float, warnings: list[str]
) -> list[Any]:
    """Fetch an optional GET list endpoint without aborting the survey."""
    try:
        data = _http_get_json(base_url, path, token, timeout)
    except SurveyTransportError as err:
        warnings.append(f"Optional endpoint {path} unavailable: {err}")
        return []
    return data if isinstance(data, list) else []


def _collect_registries(
    base_url: str,
    token: str,
    timeout: float,
    *,
    rest_only: bool,
    warnings: list[str],
) -> tuple[dict[str, list[Any]], str]:
    """Fetch registries over WebSocket, or fall back to REST-only data."""
    empty: dict[str, list[Any]] = {
        "entity_registry": [],
        "device_registry": [],
        "area_registry": [],
        "config_entries": [],
    }
    if not rest_only:
        try:
            fetched = _fetch_registries_ws(base_url, token, timeout)
            warnings.extend(str(w) for w in fetched.pop("ws_warnings", []))
            return fetched, "websocket"
        except SurveyAuthError:
            raise
        except (SurveyTransportError, OSError, ValueError) as err:
            warnings.append(
                f"WebSocket registries unavailable ({err}); fell back to REST-only data. "
                "Area matching uses entity_id and friendly_name heuristics."
            )
    else:
        warnings.append(
            "Running in REST-only mode; entity, device, and area registries were not queried."
        )

    empty["config_entries"] = _optional_rest_list(
        base_url, "/api/config/config_entries/entry", token, timeout, warnings
    )
    return empty, "rest_only"


def _dict_records(items: list[dict[str, Any]] | None) -> tuple[dict[str, Any], ...]:
    """Filter an optional raw API list down to mapping records."""
    return tuple(item for item in (items or ()) if isinstance(item, dict))


def _index_registries(
    area_registry: list[dict[str, Any]] | None,
    device_registry: list[dict[str, Any]] | None,
    entity_registry: list[dict[str, Any]] | None,
) -> tuple[dict[str, str], dict[str, str], dict[str, dict[str, Any]]]:
    """Build lookup tables for areas, device-to-area links, and entity registry entries."""
    area_by_id = {
        str(a["area_id"]): str(a.get("name", ""))
        for a in _dict_records(area_registry)
        if a.get("area_id")
    }
    device_area = {
        str(d["id"]): str(d["area_id"])
        for d in _dict_records(device_registry)
        if d.get("id") and d.get("area_id")
    }
    reg_by_entity = {
        str(e["entity_id"]): e for e in _dict_records(entity_registry) if e.get("entity_id")
    }
    return area_by_id, device_area, reg_by_entity


def build_home_inventory(
    *,
    config: dict[str, Any],
    states: list[dict[str, Any]],
    services: list[dict[str, Any]] | None = None,
    entity_registry: list[dict[str, Any]] | None = None,
    device_registry: list[dict[str, Any]] | None = None,
    area_registry: list[dict[str, Any]] | None = None,
    config_entries: list[dict[str, Any]] | None = None,
    flows_in_progress: list[dict[str, Any]] | None = None,
    registry_source: str = "websocket",
    warnings: list[str] | None = None,
) -> HomeInventory:
    """Normalize raw Home Assistant API payloads into a HomeInventory."""
    area_by_id, device_area, reg_by_entity = _index_registries(
        area_registry, device_registry, entity_registry
    )

    entities: list[EntityInfo] = []
    seen_ids: set[str] = set()
    for raw in states:
        info = _normalize_state_entity(raw, reg_by_entity, device_area, area_by_id)
        if info is not None and info.entity_id not in seen_ids:
            entities.append(info)
            seen_ids.add(info.entity_id)

    for info in _extract_notify_services(services or [], seen_ids):
        entities.append(info)
        seen_ids.add(info.entity_id)

    return HomeInventory(
        ha_version=str(config.get("version", "unknown")),
        unit_system=_resolve_unit_system(config),
        registry_source=registry_source,
        warnings=tuple(warnings or ()),
        config_entries=_dict_records(config_entries),
        entities=tuple(entities),
        temperature_unit=_resolve_temperature_unit(config),
        areas=tuple(sorted(name for name in area_by_id.values() if name)),
        flows_in_progress=(None if flows_in_progress is None else _dict_records(flows_in_progress)),
    )


def _resolve_temperature_unit(config: dict[str, Any]) -> str:
    """Return the temperature unit Home Assistant uses for services and states."""
    us = config.get("unit_system")
    if isinstance(us, dict) and us.get("temperature"):
        return str(us["temperature"])
    return ""


def _resolve_unit_system(config: dict[str, Any]) -> str:
    """Derive a concise unit system label from /api/config."""
    us = config.get("unit_system")
    if isinstance(us, dict):
        temp = str(us.get("temperature", ""))
        if "F" in temp:
            return "imperial"
        if "C" in temp:
            return "metric"
    return "unknown"


def _normalize_state_entity(
    raw: dict[str, Any],
    reg_by_entity: dict[str, dict[str, Any]],
    device_area: dict[str, str],
    area_by_id: dict[str, str],
) -> EntityInfo | None:
    """Build an EntityInfo from one /api/states record plus registry metadata."""
    entity_id = raw.get("entity_id")
    if not isinstance(entity_id, str) or "." not in entity_id:
        return None
    domain = entity_id.split(".", 1)[0]
    attrs = raw.get("attributes")
    attr_dict = dict(attrs) if isinstance(attrs, dict) else {}
    reg = reg_by_entity.get(entity_id, {})

    area_id_raw = reg.get("area_id") or (
        device_area.get(str(reg.get("device_id"))) if reg.get("device_id") else None
    )
    area_id = str(area_id_raw) if area_id_raw else None
    area_name = area_by_id.get(area_id) if area_id else None

    dc = (
        attr_dict.get("device_class") or reg.get("device_class") or reg.get("original_device_class")
    )
    unit = attr_dict.get("unit_of_measurement")
    integration = reg.get("platform")
    friendly = str(attr_dict.get("friendly_name") or entity_id)

    return EntityInfo(
        entity_id=entity_id,
        domain=domain,
        state=str(raw.get("state", "unknown")),
        friendly_name=friendly,
        device_class=str(dc) if dc is not None else None,
        unit=str(unit) if unit is not None else None,
        attributes=attr_dict,
        area_id=area_id,
        area_name=area_name,
        integration=str(integration) if integration is not None else None,
        source="state",
    )


def _extract_notify_services(
    services: list[dict[str, Any]], seen_ids: set[str]
) -> list[EntityInfo]:
    """Expose notify.* actions from /api/services as matchable notify candidates."""
    out: list[EntityInfo] = []
    for entry in services:
        if not isinstance(entry, dict) or entry.get("domain") != "notify":
            continue
        svc_map = entry.get("services")
        if not isinstance(svc_map, dict):
            continue
        for svc_name, svc_meta in sorted(svc_map.items()):
            target_id = f"notify.{svc_name}"
            if target_id in seen_ids:
                continue
            desc_name = (
                str(svc_meta.get("name", target_id)) if isinstance(svc_meta, dict) else target_id
            )
            out.append(
                EntityInfo(
                    entity_id=target_id,
                    domain="notify",
                    state="available",
                    friendly_name=desc_name,
                    device_class=None,
                    unit=None,
                    attributes={},
                    area_id=None,
                    area_name=None,
                    integration=None,
                    source="service",
                )
            )
    return out


def _somnus_roles_for(entity: EntityInfo) -> tuple[str, ...]:
    """Return the Somnus summary role(s) a single Somnus entity fills."""
    if entity.domain == "climate":
        return ("climate",)
    if entity.domain == "sensor":
        if entity.entity_id.endswith("target_temperature"):
            return ()  # What the owner asked for, not the water temperature.
        is_temp = entity.device_class == "temperature" or "temperature" in entity.entity_id
        return ("temperature",) if is_temp else ()
    if entity.domain == "binary_sensor":
        roles: list[str] = []
        if "water_low" in entity.entity_id:
            roles.append("water_low")
        if "fault" in entity.entity_id:
            roles.append("fault")
        return tuple(roles)
    return ()


def extract_somnus_summary(inventory: HomeInventory) -> SomnusSummary:
    """Identify Somnus config entries and categorize Somnus entities."""
    somnus_entries = tuple(
        {
            "entry_id": str(c.get("entry_id", "")),
            "title": str(c.get("title", "")),
            "state": str(c.get("state", "unknown")),
        }
        for c in inventory.config_entries
        if c.get("domain") == "somnus"
    )

    somnus_entities = [e for e in inventory.entities if _is_somnus_entity(e)]
    by_role: dict[str, list[str]] = {
        "climate": [],
        "temperature": [],
        "water_low": [],
        "fault": [],
    }
    for entity in somnus_entities:
        for role in _somnus_roles_for(entity):
            by_role[role].append(entity.entity_id)

    climate = tuple(sorted(by_role["climate"]))
    if len(climate) >= 2:
        zone_mode = "dual"
    elif len(climate) == 1:
        zone_mode = "single"
    else:
        zone_mode = "none"

    configured = bool(somnus_entries) or bool(somnus_entities)
    return SomnusSummary(
        configured=configured,
        zone_mode_inferred=zone_mode,
        config_entries=somnus_entries,
        climate=climate,
        temperature=tuple(sorted(by_role["temperature"])),
        water_low=tuple(sorted(by_role["water_low"])),
        fault=tuple(sorted(by_role["fault"])),
        all_entity_ids=frozenset(e.entity_id for e in somnus_entities),
    )


def _is_somnus_entity(entity: EntityInfo) -> bool:
    """Return True if an entity belongs to the somnus integration."""
    if entity.integration is not None:
        return entity.integration == "somnus"
    if entity.domain not in ("climate", "sensor", "binary_sensor"):
        return False
    obj_id = entity.entity_id.split(".", 1)[1].lower()
    return obj_id.startswith("somnus_") or obj_id == "somnus"


def load_catalogue(catalogue_path: Path | None = None) -> tuple[dict[str, Any], str]:
    """Load catalogue from YAML (if PyYAML installed) or sibling/explicit JSON."""
    path = catalogue_path or DEFAULT_CATALOGUE_YAML
    if path.suffix.lower() == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise SurveyError(f"Catalogue root must be a mapping: {path}")
        return data, str(path)

    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        json_fallback = path.with_suffix(".json")
        if not json_fallback.exists():
            raise SurveyError(
                f"PyYAML is not installed and JSON fallback {json_fallback} was not found."
            ) from None
        data = json.loads(json_fallback.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise SurveyError(f"Catalogue root must be a mapping: {json_fallback}") from None
        return data, str(json_fallback)

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SurveyError(f"Catalogue root must be a mapping: {path}")
    return raw, str(path)


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in value]
    return [str(value)]


def _lower_set(value: Any) -> frozenset[str]:
    return frozenset(v.lower() for v in _as_str_list(value))


def _lower_tuple(value: Any) -> tuple[str, ...]:
    return tuple(v.lower() for v in _as_str_list(value))


def _in_allowed(value: str | None, allowed: frozenset[str]) -> bool:
    return not allowed or (value or "").lower() in allowed


@dataclass(frozen=True)
class _RequirementSpec:
    """Normalized filters parsed from one catalogue capability requirement."""

    domains: frozenset[str]
    device_classes: frozenset[str]
    units: frozenset[str]
    required_attrs: tuple[str, ...]
    area_keywords: tuple[str, ...]
    name_keywords: tuple[str, ...]
    excluded: frozenset[str]

    @classmethod
    def from_dict(cls, req: dict[str, Any]) -> _RequirementSpec:
        return cls(
            domains=_lower_set(req.get("domain")),
            device_classes=_lower_set(req.get("device_class")),
            units=_lower_set(req.get("unit")),
            required_attrs=tuple(_as_str_list(req.get("attributes"))),
            area_keywords=_lower_tuple(req.get("area_keywords")),
            name_keywords=_lower_tuple(req.get("name_keywords")),
            excluded=_lower_set(req.get("exclude_entity_ids")),
        )


def _matches_coarse_filters(
    ent: EntityInfo, spec: _RequirementSpec, somnus_ids: frozenset[str]
) -> bool:
    """Return True if ent passes availability, exclusion, type, and name filters."""
    if ent.state == "unavailable":
        return False
    if ent.entity_id in somnus_ids or ent.entity_id.lower() in spec.excluded:
        return False
    if not (
        _in_allowed(ent.domain, spec.domains)
        and _in_allowed(ent.device_class, spec.device_classes)
        and _in_allowed(ent.unit, spec.units)
    ):
        return False
    if not spec.name_keywords:
        return True
    return _matches_keywords(spec.name_keywords, f"{ent.entity_id} {ent.friendly_name}")


def _match_requirement(
    req: dict[str, Any],
    candidates: tuple[EntityInfo, ...],
    somnus_ids: frozenset[str],
) -> tuple[list[str], list[dict[str, str]]]:
    """Return (matched_entity_ids, near_matches) for one capability requirement."""
    spec = _RequirementSpec.from_dict(req)
    matched: list[str] = []
    near_matches: list[dict[str, str]] = []

    for ent in candidates:
        if not _matches_coarse_filters(ent, spec, somnus_ids):
            continue
        gap = _check_strict_filters(ent, spec.required_attrs, spec.area_keywords)
        if gap is None:
            matched.append(ent.entity_id)
        else:
            near_matches.append({"entity_id": ent.entity_id, "reason": gap})

    return sorted(matched), sorted(near_matches, key=lambda x: x["entity_id"])


def _matches_keywords(keywords: Sequence[str], haystack: str) -> bool:
    lowered = haystack.lower()
    return any(kw in lowered for kw in keywords)


def _check_strict_filters(
    ent: EntityInfo, required_attrs: Sequence[str], area_keywords: Sequence[str]
) -> str | None:
    """Return a near-match reason string if strict attribute/area filters fail, else None."""
    missing_attrs = [a for a in required_attrs if ent.attributes.get(a) is None]
    if missing_attrs:
        return f"missing attribute(s): {', '.join(missing_attrs)}"
    if area_keywords:
        if ent.area_name is not None:
            if not _matches_keywords(area_keywords, ent.area_name):
                return f"in area '{ent.area_name}', expected one of {list(area_keywords)}"
        elif not _matches_keywords(area_keywords, f"{ent.entity_id} {ent.friendly_name}"):
            return f"no matching bedroom area or name ({', '.join(area_keywords)})"
    return None


def _match_somnus_roles(
    roles: list[str], somnus: SomnusSummary
) -> tuple[dict[str, list[str]], list[dict[str, str]], bool]:
    """Match required Somnus roles. Returns (matched_map, missing_list, any_partial)."""
    matched: dict[str, list[str]] = {}
    missing: list[dict[str, str]] = []
    any_partial = False

    role_lookup: dict[str, tuple[tuple[str, ...], int, str]] = {
        "climate": (somnus.climate, 1, "Somnus climate entity"),
        "climate_dual": (somnus.climate, 2, "Dual-zone Somnus pad (2 climate entities)"),
        "temperature": (somnus.temperature, 1, "Somnus water temperature sensor"),
        "water_low": (somnus.water_low, 1, "Somnus water-low binary sensor"),
        "fault": (somnus.fault, 1, "Somnus device-fault binary sensor"),
    }

    for role in roles:
        entities, needed, desc = role_lookup.get(role, ((), 1, f"Somnus role '{role}'"))
        if len(entities) >= needed:
            matched[role] = list(entities)
            any_partial = True
        else:
            if len(entities) > 0:
                matched[role] = list(entities)
                any_partial = True
            missing.append(
                {
                    "slot": f"somnus:{role}",
                    "description": desc,
                    "reason": f"need {needed}, found {len(entities)}",
                }
            )
    return matched, missing, any_partial


def _evaluate_requires(
    requires: list[dict[str, Any]],
    inventory: HomeInventory,
    somnus_ids: frozenset[str],
) -> tuple[
    dict[str, list[str]],
    dict[str, list[dict[str, str]]],
    list[dict[str, str]],
    int,
    int,
]:
    """Evaluate required home capability slots for one catalogue entry."""
    matched_req: dict[str, list[str]] = {}
    near_req: dict[str, list[dict[str, str]]] = {}
    missing_req: list[dict[str, str]] = []
    req_hit_count = 0
    req_near_count = 0

    for req in requires:
        slot = str(req["slot"])
        min_count = int(req.get("min_count", 1))
        hits, nears = _match_requirement(req, inventory.entities, somnus_ids)
        if hits:
            matched_req[slot] = hits
            req_hit_count += 1
        if len(hits) < min_count:
            if nears:
                near_req[slot] = nears
                req_near_count += 1
            missing_req.append(
                {
                    "slot": slot,
                    "description": str(req.get("description", slot)),
                    "reason": f"need {min_count}, matched {len(hits)}",
                }
            )
    return matched_req, near_req, missing_req, req_hit_count, req_near_count


def _blocking_gaps(entry: dict[str, Any], inventory: HomeInventory) -> list[dict[str, str]]:
    """Return gaps that no extra device can close: a v0.2 feature or a Celsius-only entry."""
    gaps: list[dict[str, str]] = []
    if entry.get("needs_v0_2"):
        gaps.append(
            {
                "slot": "integration_v0_2",
                "description": "Somnus integration v0.2 feature",
                "reason": "deferred from v0.1 specification",
            }
        )
    if entry.get("celsius_only") and "F" in inventory.temperature_unit:
        gaps.append(
            {
                "slot": "unit_system",
                "description": "Home Assistant set to Celsius",
                "reason": ("this entry is marked celsius_only and cannot run in a Fahrenheit home"),
            }
        )
    return gaps


def evaluate_entry(
    entry: dict[str, Any], inventory: HomeInventory, somnus: SomnusSummary
) -> dict[str, Any]:
    """Evaluate a single catalogue entry mechanically against the home inventory."""
    somnus_roles = _as_str_list(entry.get("somnus_entities"))
    matched_somnus, missing_somnus, somnus_partial = _match_somnus_roles(somnus_roles, somnus)
    requires = entry.get("requires") or []
    optional = entry.get("optional") or []
    needs_v0_2 = bool(entry.get("needs_v0_2", False))

    matched_req, near_req, missing_req, req_hit_count, req_near_count = _evaluate_requires(
        requires, inventory, somnus.all_entity_ids
    )
    matched_opt: dict[str, list[str]] = {}
    for opt in optional:
        hits, _ = _match_requirement(opt, inventory.entities, somnus.all_entity_ids)
        if hits:
            matched_opt[str(opt["slot"])] = hits

    blockers = _blocking_gaps(entry, inventory)
    missing_all = blockers + list(missing_somnus) + missing_req
    # A pad that is already added cannot gain a missing role (for example a second
    # zone) by adding a sensor, so such entries are not "close".
    somnus_blocked = somnus.configured and bool(missing_somnus)

    status = _classify_status(
        blocked=bool(blockers) or somnus_blocked,
        somnus_ok=len(missing_somnus) == 0,
        somnus_partial=somnus_partial,
        total_requires=len(requires),
        missing_req_count=len(missing_req),
        req_hit_count=req_hit_count,
        req_near_count=req_near_count,
    )
    return {
        "id": str(entry["id"]),
        "title": str(entry["title"]),
        "tier": str(entry.get("tier", "everyday")),
        "what_it_does": str(entry["what_it_does"]),
        "status": status,
        "needs_v0_2": needs_v0_2,
        "default_enabled": bool(entry.get("default_enabled", False)),
        "blueprint": entry.get("blueprint"),
        "has_template": bool(entry.get("automation_template")),
        "undo": str(entry["undo"]),
        "matched_somnus": matched_somnus,
        "matched_required": matched_req,
        "matched_optional": matched_opt,
        "near_matches": near_req,
        "missing": missing_all,
    }


def _classify_status(
    *,
    blocked: bool,
    somnus_ok: bool,
    somnus_partial: bool,
    total_requires: int,
    missing_req_count: int,
    req_hit_count: int,
    req_near_count: int,
) -> str:
    """Classify an entry as ready, partly, or not_possible."""
    if blocked:
        return "not_possible"
    if somnus_ok and missing_req_count == 0:
        return "ready"
    if total_requires == 0:
        return "partly" if somnus_partial else "not_possible"
    if somnus_ok:
        return "partly" if (req_hit_count > 0 or req_near_count > 0) else "not_possible"
    return "partly" if req_hit_count > 0 else "not_possible"


def _with_bedroom_areas(entry: dict[str, Any], extra_areas: tuple[str, ...]) -> dict[str, Any]:
    """Return a copy of entry whose bedroom-area slots also accept the owner's area names."""
    if not extra_areas:
        return entry
    fitted = dict(entry)
    for field_name in ("requires", "optional"):
        fitted[field_name] = [
            {**req, "area_keywords": [*_as_str_list(req["area_keywords"]), *extra_areas]}
            if isinstance(req, dict) and req.get("area_keywords")
            else req
            for req in (entry.get(field_name) or [])
        ]
    return fitted


def _bedroom_keywords(entries: list[dict[str, Any]]) -> list[str]:
    """Collect every area keyword the catalogue uses to recognise the bedroom."""
    found: set[str] = set()
    for entry in entries:
        for field_name in ("requires", "optional"):
            for req in entry.get(field_name) or []:
                if isinstance(req, dict):
                    found.update(k.lower() for k in _as_str_list(req.get("area_keywords")))
    return sorted(found)


def _somnus_discovery_flows(inventory: HomeInventory) -> list[dict[str, str]] | None:
    """List in-progress Somnus config flows, or None when they could not be read."""
    if inventory.flows_in_progress is None:
        return None
    flows: list[dict[str, str]] = []
    for flow in inventory.flows_in_progress:
        if flow.get("handler") != "somnus":
            continue
        context = flow.get("context")
        source = context.get("source", "") if isinstance(context, dict) else ""
        flows.append(
            {
                "flow_id": str(flow.get("flow_id", "")),
                "step_id": str(flow.get("step_id", "")),
                "source": str(source),
            }
        )
    return flows


def _is_untracked_person(entity: EntityInfo) -> bool:
    """Return True if a person entity is unknown or has never reported home or not_home."""
    if entity.domain != "person":
        return False
    state = entity.state.strip().lower()
    if state in ("unknown", "unavailable", "none", ""):
        return True
    if state in ("home", "not_home"):
        return False
    has_source = bool(entity.attributes.get("source"))
    trackers = entity.attributes.get("device_trackers")
    has_trackers = isinstance(trackers, list) and bool(trackers)
    return not (has_source or has_trackers)


def _untracked_matched_people(
    inventory: HomeInventory, evaluated: list[dict[str, Any]]
) -> list[str]:
    """Return sorted entity IDs of matched person entities with no active presence state."""
    matched_ids: set[str] = set()
    for item in evaluated:
        for field_name in ("matched_required", "matched_optional"):
            for ids in item.get(field_name, {}).values():
                matched_ids.update(ids)
    return sorted(
        ent.entity_id
        for ent in inventory.entities
        if ent.entity_id in matched_ids and _is_untracked_person(ent)
    )


def _untracked_people_note(inventory: HomeInventory, evaluated: list[dict[str, Any]]) -> str | None:
    """Build a warning note when any matched person entity lacks active presence state."""
    untracked = _untracked_matched_people(inventory, evaluated)
    if not untracked:
        return None
    listed = ", ".join(untracked)
    subject = (
        f"Matched person entity {listed} has state unknown or has"
        if len(untracked) == 1
        else f"Matched person entities {listed} have state unknown or have"
    )
    return (
        f"{subject} never reported home or not_home, usually because no device tracker "
        "is linked yet. Presence-based automations (such as away-off or per-sleeper "
        "profiles) will not act until presence tracking is set up. Tell the owner this "
        "before offering presence items."
    )


def _build_notes(
    inventory: HomeInventory,
    somnus: SomnusSummary,
    bedroom_keywords: list[str],
    evaluated: list[dict[str, Any]],
) -> list[str]:
    """Plain-language notes the agent must act on before offering or creating anything."""
    notes: list[str] = []
    if "F" in inventory.temperature_unit:
        low_f, high_f = FAHRENHEIT_PAD_RANGE
        notes.append(
            "This home uses Fahrenheit. Every temperature, threshold, clamp and offset in the "
            "catalogue is written in Celsius, and Home Assistant passes Fahrenheit to "
            "climate.set_temperature here. Convert each absolute value with F = C * 9/5 + 32 "
            "and each difference or offset with F = C * 9/5 before creating anything, including "
            f"blueprint inputs and numbers inside templates. The pad accepts {low_f} to "
            f"{high_f} °F in whole degrees. Quote temperatures to the owner in °F."
        )
    used_areas = {e.area_name for e in inventory.entities if e.area_name}
    if inventory.areas and not any(_matches_keywords(bedroom_keywords, a) for a in used_areas):
        notes.append(
            "No entity is in an area whose name matches the bedroom keywords "
            f"({', '.join(bedroom_keywords)}). Areas found: {', '.join(inventory.areas)}. "
            "Ask the owner which area the pad is in, then run the survey again with "
            '--bedroom-area "<area name>" so room-based entries can match.'
        )
    if somnus.zone_mode_inferred == "dual":
        notes.append(
            "The pad is in dual zone mode. The somnus_climate, somnus_temperature and "
            "somnus_water_low placeholders each stand for one zone. Ask the owner which zone "
            "(or both) every picked automation should control, and name the zone in the alias."
        )
    people_note = _untracked_people_note(inventory, evaluated)
    if people_note:
        notes.append(people_note)
    return notes


def _count_statuses(evaluated: list[dict[str, Any]]) -> dict[str, int]:
    """Count catalogue entries by status for the report summary."""
    counts = {"total": len(evaluated), "ready": 0, "partly": 0, "not_possible": 0}
    for item in evaluated:
        counts[str(item["status"])] += 1
    return counts


def build_survey_report(
    inventory: HomeInventory,
    catalogue: dict[str, Any],
    *,
    catalogue_source: str = "",
    bedroom_areas: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Match an entire catalogue against a HomeInventory and build the JSON report."""
    somnus = extract_somnus_summary(inventory)
    entries = catalogue.get("entries")
    if not isinstance(entries, list):
        raise SurveyError("Catalogue must contain an 'entries' list")

    extra_areas = tuple(a.strip().lower() for a in bedroom_areas if a.strip())
    fitted = [_with_bedroom_areas(entry, extra_areas) for entry in entries]
    evaluated = [evaluate_entry(entry, inventory, somnus) for entry in fitted]
    bedroom_keywords = _bedroom_keywords(fitted)
    counts = _count_statuses(evaluated)
    return {
        "schema_version": 1,
        "catalogue_source": catalogue_source,
        "home_assistant": {
            "version": inventory.ha_version,
            "unit_system": inventory.unit_system,
            "temperature_unit": inventory.temperature_unit,
            "areas": list(inventory.areas),
            "bedroom_area_keywords": bedroom_keywords,
            "registry_source": inventory.registry_source,
            "entity_count": len(inventory.entities),
            "warnings": list(inventory.warnings),
        },
        "somnus": {
            "configured": somnus.configured,
            "zone_mode_inferred": somnus.zone_mode_inferred,
            "config_entries": list(somnus.config_entries),
            "entities": {
                "climate": list(somnus.climate),
                "temperature": list(somnus.temperature),
                "water_low": list(somnus.water_low),
                "fault": list(somnus.fault),
            },
            "discovery_flows": _somnus_discovery_flows(inventory),
        },
        "notes": _build_notes(inventory, somnus, bedroom_keywords, evaluated),
        "summary": counts,
        "catalogue": evaluated,
    }


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only Home Assistant survey for Somnus Sleep Pad automations. "
            "Reads HA_URL and HA_TOKEN from environment variables."
        )
    )
    parser.add_argument(
        "--ha-url",
        default=None,
        help="Home Assistant base URL (defaults to HA_URL environment variable)",
    )
    parser.add_argument(
        "--catalogue",
        type=Path,
        default=DEFAULT_CATALOGUE_YAML,
        help="Path to catalogue.yaml or catalogue.json",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help="Per-request timeout in seconds (default: 10)",
    )
    parser.add_argument(
        "--rest-only",
        action="store_true",
        help="Skip WebSocket registry calls and use REST GET endpoints only",
    )
    parser.add_argument(
        "--bedroom-area",
        action="append",
        default=[],
        metavar="NAME",
        help=(
            "Name of the area the pad is in when it is not called bedroom "
            "(repeatable; ask the owner, never guess)"
        ),
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Emit compact single-line JSON instead of indented JSON",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    args = _parse_args(argv)
    ha_url = args.ha_url or os.environ.get("HA_URL", "")
    token = os.environ.get("HA_TOKEN", "")
    if not ha_url:
        sys.stderr.write("Error: set HA_URL environment variable or pass --ha-url.\n")
        return 2
    if not token:
        sys.stderr.write("Error: set HA_TOKEN environment variable (never pass token on CLI).\n")
        return 2

    try:
        catalogue, cat_source = load_catalogue(args.catalogue)
        inventory = collect_home_inventory(
            ha_url, token, timeout=args.timeout, rest_only=args.rest_only
        )
        report = build_survey_report(
            inventory,
            catalogue,
            catalogue_source=cat_source,
            bedroom_areas=tuple(args.bedroom_area),
        )
    except SurveyError as err:
        sys.stderr.write(f"Error: {err}\n")
        return 1

    indent = None if args.compact else 2
    sys.stdout.write(json.dumps(report, indent=indent, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
