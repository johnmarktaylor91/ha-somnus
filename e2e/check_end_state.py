#!/usr/bin/env python3
"""Verify Home Assistant end state via REST and WebSocket APIs.

Checks:
1. Home Assistant responds and reports version 2026.11 or newer.
2. Somnus config entry exists and is loaded.
3. Expected Somnus entities for the configured zone mode exist and are available.
4. Any expected automations exist, match their requested alias, and are disabled (off).
5. Every automation in the home is listed. An enabled one fails the check unless
   --allow-enabled is given, and with --only-expected so does one that was not expected.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

from _ha_api import ApiError, HaWebSocket, http_json, read_token_file

MIN_HA_VERSION = (2026, 11)
_HA_VERSION_RE = re.compile(r"^(\d+)\.(\d+)(?:\.|$)")

SINGLE_ENTITIES = (
    "climate.somnus_sleep_pad",
    "sensor.somnus_sleep_pad_temperature",
    "sensor.somnus_sleep_pad_target_temperature",
    "binary_sensor.somnus_sleep_pad_water_low",
    "binary_sensor.somnus_sleep_pad_fault",
)

DUAL_ENTITIES = (
    "climate.somnus_sleep_pad_side_a",
    "climate.somnus_sleep_pad_side_b",
    "sensor.somnus_sleep_pad_side_a_temperature",
    "sensor.somnus_sleep_pad_side_b_temperature",
    "sensor.somnus_sleep_pad_side_a_target_temperature",
    "sensor.somnus_sleep_pad_side_b_target_temperature",
    "binary_sensor.somnus_sleep_pad_side_a_water_low",
    "binary_sensor.somnus_sleep_pad_side_b_water_low",
    "binary_sensor.somnus_sleep_pad_fault",
)


def _is_supported_ha_version(version: str) -> bool:
    """Return True if version is a Home Assistant CalVer at or above 2026.11."""
    match = _HA_VERSION_RE.match(version.strip())
    if match is None:
        return False
    return (int(match.group(1)), int(match.group(2))) >= MIN_HA_VERSION


def _check_config_entries(base_url: str, token: str) -> tuple[bool, list[dict[str, Any]]]:
    with HaWebSocket(base_url, token) as ws:
        entries = ws.call("config_entries/get")
    somnus_entries = [
        e for e in (entries or []) if isinstance(e, dict) and e.get("domain") == "somnus"
    ]
    loaded = [e for e in somnus_entries if e.get("state") == "loaded"]
    return bool(loaded), somnus_entries


def _check_somnus_entities(
    states_by_id: dict[str, dict[str, Any]], zone_mode: str
) -> tuple[list[str], list[str]]:
    expected = DUAL_ENTITIES if zone_mode == "dual" else SINGLE_ENTITIES
    missing: list[str] = []
    unavailable: list[str] = []
    for entity_id in expected:
        st = states_by_id.get(entity_id)
        if st is None:
            missing.append(entity_id)
        elif st.get("state") == "unavailable":
            unavailable.append(entity_id)
    return missing, unavailable


def _check_automations(
    base_url: str,
    token: str,
    states_by_id: dict[str, dict[str, Any]],
    expected_specs: list[str],
    *,
    require_disabled: bool,
) -> list[str]:
    errors: list[str] = []
    auto_states = [st for eid, st in states_by_id.items() if eid.startswith("automation.")]
    for spec in expected_specs:
        auto_id, _, expected_alias = spec.partition(":")
        status, cfg = http_json(base_url, f"/api/config/automation/config/{auto_id}", token=token)
        if status != 200 or not isinstance(cfg, dict):
            errors.append(f"automation '{auto_id}' config missing (HTTP {status})")
            continue
        actual_alias = str(cfg.get("alias", ""))
        if expected_alias and actual_alias != expected_alias:
            errors.append(
                f"automation '{auto_id}' alias mismatch: got {actual_alias!r}, "
                f"expected {expected_alias!r}"
            )
        matching_state = next(
            (st for st in auto_states if st.get("attributes", {}).get("id") == auto_id),
            None,
        )
        if matching_state is None:
            errors.append(f"automation '{auto_id}' not loaded in /api/states")
            continue
        if require_disabled and matching_state.get("state") != "off":
            errors.append(
                f"automation '{auto_id}' state is {matching_state.get('state')!r}, expected 'off'"
            )
    return errors


def _list_automations(states_by_id: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    """Describe every automation Home Assistant has loaded, expected or not."""
    return [
        {
            "entity_id": entity_id,
            "id": str(st.get("attributes", {}).get("id", "")),
            "alias": str(st.get("attributes", {}).get("friendly_name", "")),
            "state": str(st.get("state", "")),
        }
        for entity_id, st in sorted(states_by_id.items())
        if entity_id.startswith("automation.")
    ]


def _check_all_automations(
    automations: list[dict[str, str]],
    expected_specs: list[str],
    *,
    require_disabled: bool,
    only_expected: bool,
) -> list[str]:
    """Fail on automations left enabled and, when asked, on ones nobody expected."""
    expected_ids = {spec.partition(":")[0] for spec in expected_specs}
    errors: list[str] = []
    for auto in automations:
        if require_disabled and auto["state"] != "off":
            errors.append(
                f"automation {auto['entity_id']} (id {auto['id']!r}) is {auto['state']!r}, "
                "expected 'off'"
            )
        if only_expected and auto["id"] not in expected_ids:
            errors.append(f"unexpected automation {auto['entity_id']} (id {auto['id']!r})")
    return errors


def _resolve_token(token_file: Path | None) -> str:
    env_token = os.environ.get("HA_TOKEN", "").strip()
    if env_token:
        return env_token
    if token_file and token_file.exists():
        return read_token_file(token_file)
    raise ApiError("Set HA_TOKEN or pass --token-file")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ha-url", default=os.environ.get("HA_URL", "http://127.0.0.1:8123"))
    parser.add_argument("--token-file", type=Path, default=None)
    parser.add_argument("--zone-mode", choices=("single", "dual"), default="single")
    parser.add_argument(
        "--expect-automation",
        action="append",
        default=[],
        help="Expected automation as '<id>:<alias>' (repeatable)",
    )
    parser.add_argument(
        "--allow-enabled",
        action="store_true",
        help="Do not require automations to be disabled (state 'off')",
    )
    parser.add_argument(
        "--only-expected",
        action="store_true",
        help="Fail if any automation exists that was not named with --expect-automation",
    )
    args = parser.parse_args(argv)

    failures: list[str] = []
    try:
        token = _resolve_token(args.token_file)
        st_cfg, cfg = http_json(args.ha_url, "/api/config", token=token)
        if st_cfg != 200 or not isinstance(cfg, dict):
            raise ApiError(f"GET /api/config failed (HTTP {st_cfg})")
        version = str(cfg.get("version", ""))
        if not _is_supported_ha_version(version):
            failures.append(f"Expected HA 2026.11 or newer, got {version!r}")

        loaded_ok, somnus_entries = _check_config_entries(args.ha_url, token)
        if not loaded_ok:
            failures.append(f"No loaded somnus config entry found: {somnus_entries}")

        st_states, states_raw = http_json(args.ha_url, "/api/states", token=token)
        if st_states != 200 or not isinstance(states_raw, list):
            raise ApiError(f"GET /api/states failed (HTTP {st_states})")
        states_by_id = {
            str(s["entity_id"]): s for s in states_raw if isinstance(s, dict) and s.get("entity_id")
        }

        missing_ents, unavail_ents = _check_somnus_entities(states_by_id, args.zone_mode)
        if missing_ents:
            failures.append(f"Missing Somnus entities: {missing_ents}")
        if unavail_ents:
            failures.append(f"Unavailable Somnus entities: {unavail_ents}")

        failures.extend(
            _check_automations(
                args.ha_url,
                token,
                states_by_id,
                args.expect_automation,
                require_disabled=not args.allow_enabled,
            )
        )
        automations = _list_automations(states_by_id)
        failures.extend(
            _check_all_automations(
                automations,
                args.expect_automation,
                require_disabled=not args.allow_enabled,
                only_expected=args.only_expected,
            )
        )
    except ApiError as err:
        sys.stderr.write(f"Check error: {err}\n")
        return 1

    result = {
        "ok": len(failures) == 0,
        "ha_version": version,
        "zone_mode": args.zone_mode,
        "somnus_config_entries": [
            {"entry_id": e.get("entry_id"), "state": e.get("state"), "title": e.get("title")}
            for e in somnus_entries
        ],
        "expected_automations": args.expect_automation,
        "all_automations": automations,
        "failures": failures,
    }
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
