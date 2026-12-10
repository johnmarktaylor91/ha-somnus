#!/usr/bin/env python3
"""Non-interactive Home Assistant onboarding and mode-600 long-lived token generator.

Creates the owner account, completes onboarding steps, mints a long-lived access
token over WebSocket, writes it to a file with permissions 0600 (never printing
the token), and creates an area for the seeded mock bedroom entities (named
Bedroom unless --area-name says otherwise).
"""

from __future__ import annotations

import argparse
from pathlib import Path
import secrets
import sys
from typing import Any

from _ha_api import ApiError, HaWebSocket, http_json, wait_for_http, write_token_file

BEDROOM_ENTITIES = (
    "binary_sensor.bedroom_occupancy",
    "sensor.bedroom_temperature",
    "sensor.bedroom_humidity",
    "sensor.bedroom_co2",
    "light.bedroom_lamp",
    "cover.bedroom_shades",
)


def _complete_onboarding(base_url: str, name: str, username: str) -> str:
    """Run HA onboarding HTTP steps and return a short-lived access token."""
    client_id = f"{base_url.rstrip('/')}/"
    steps = wait_for_http(base_url, "/api/onboarding", timeout_s=120.0)
    if not isinstance(steps, list):
        raise ApiError(f"Unexpected /api/onboarding response: {steps}")

    done_map = {str(s["step"]): bool(s.get("done", False)) for s in steps if isinstance(s, dict)}
    if done_map.get("user"):
        raise ApiError(
            "Home Assistant is already onboarded; pass an existing token or reset config"
        )

    password = secrets.token_urlsafe(18)
    status, user_resp = http_json(
        base_url,
        "/api/onboarding/users",
        method="POST",
        payload={
            "client_id": client_id,
            "name": name,
            "username": username,
            "password": password,
            "language": "en",
        },
    )
    if status != 200 or not isinstance(user_resp, dict) or "auth_code" not in user_resp:
        raise ApiError(f"Onboarding user creation failed (HTTP {status}): {user_resp}")

    status, tok_resp = http_json(
        base_url,
        "/auth/token",
        method="POST",
        form_data={
            "grant_type": "authorization_code",
            "code": str(user_resp["auth_code"]),
            "client_id": client_id,
        },
    )
    if status != 200 or not isinstance(tok_resp, dict) or "access_token" not in tok_resp:
        raise ApiError(f"Auth token exchange failed (HTTP {status})")
    access_token = str(tok_resp["access_token"])

    if not done_map.get("core_config"):
        st, _ = http_json(
            base_url, "/api/onboarding/core_config", method="POST", token=access_token, payload={}
        )
        if st != 200:
            raise ApiError(f"Onboarding core_config failed (HTTP {st})")

    if not done_map.get("analytics"):
        st, _ = http_json(
            base_url, "/api/onboarding/analytics", method="POST", token=access_token, payload={}
        )
        if st != 200:
            raise ApiError(f"Onboarding analytics failed (HTTP {st})")

    if not done_map.get("integration"):
        st, _ = http_json(
            base_url,
            "/api/onboarding/integration",
            method="POST",
            token=access_token,
            payload={"client_id": client_id, "redirect_uri": client_id},
        )
        if st != 200:
            raise ApiError(f"Onboarding integration step failed (HTTP {st})")

    return access_token


def _mint_token_and_seed_bedroom(
    base_url: str, short_token: str, area_name: str, area_entities: tuple[str, ...]
) -> str:
    """Create a long-lived token and assign the seeded bedroom entities to their area."""
    with HaWebSocket(base_url, short_token) as ws:
        ll_token = ws.call(
            "auth/long_lived_access_token",
            client_name="somnus-e2e-harness",
            lifespan=1,
        )
        if not isinstance(ll_token, str) or not ll_token:
            raise ApiError("Failed to mint long-lived access token")

        areas = ws.call("config/area_registry/list")
        bedroom_id = _find_or_create_area(ws, areas, area_name)
        entities = ws.call("config/entity_registry/list")
        registered = {
            str(e["entity_id"])
            for e in (entities or [])
            if isinstance(e, dict) and e.get("entity_id")
        }
        assigned = 0
        for entity_id in area_entities:
            if entity_id in registered:
                ws.call("config/entity_registry/update", entity_id=entity_id, area_id=bedroom_id)
                assigned += 1
        sys.stdout.write(
            f"Seeded area '{area_name}' ({bedroom_id}) and assigned {assigned} entities.\n"
        )
        return ll_token


def _find_or_create_area(ws: HaWebSocket, areas: Any, area_name: str) -> str:
    for area in areas or []:
        if isinstance(area, dict) and str(area.get("name", "")).lower() == area_name.lower():
            return str(area["area_id"])
    created = ws.call("config/area_registry/create", name=area_name)
    if not isinstance(created, dict) or not created.get("area_id"):
        raise ApiError(f"Failed to create area {area_name!r}")
    return str(created["area_id"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ha-url", default="http://127.0.0.1:8123", help="Home Assistant URL")
    parser.add_argument(
        "--token-file",
        type=Path,
        default=Path(__file__).resolve().parent / ".state" / "ha_token",
        help="Destination file for long-lived token (written with mode 0600)",
    )
    parser.add_argument("--name", default="Demo Owner", help="Owner display name")
    parser.add_argument("--username", default="demo_owner", help="Owner login username")
    parser.add_argument("--area-name", default="Bedroom", help="Name of the bedroom's area")
    parser.add_argument(
        "--area-entity",
        action="append",
        default=None,
        help="Entity to put in the area (repeatable; defaults to the seed-config bedroom set)",
    )
    args = parser.parse_args(argv)
    area_entities = tuple(args.area_entity) if args.area_entity else BEDROOM_ENTITIES

    try:
        short_token = _complete_onboarding(args.ha_url, args.name, args.username)
        ll_token = _mint_token_and_seed_bedroom(
            args.ha_url, short_token, args.area_name, area_entities
        )
        write_token_file(args.token_file, ll_token)
    except ApiError as err:
        sys.stderr.write(f"Onboarding error: {err}\n")
        return 1

    mode = oct(args.token_file.stat().st_mode & 0o777)
    sys.stdout.write(
        f"Onboarding complete. Long-lived token saved to {args.token_file} (mode {mode}).\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
