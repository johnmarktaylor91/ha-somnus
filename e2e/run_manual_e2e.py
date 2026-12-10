#!/usr/bin/env python3
"""Scripted manual (no-agent) install, setup, survey, and verification runner.

Exercises the full AGENT-SETUP.md manual path against a running e2e Docker stack:
1. Copies custom_components/somnus and blueprints/automation/somnus into runtime-config.
2. Restarts Home Assistant and waits for it to come back online.
3. Adds the fake pad (somnus-fake at 198.51.100.10:8080) via REST config flow.
4. Runs agent/somnus_survey.py read-only and prints its summary.
5. Creates two sample automations (one bundled blueprint, one template), disabled.
6. Runs e2e/check_end_state.py to verify everything through the HA API.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any

from _ha_api import (
    ApiError,
    http_json,
    read_token_file,
    wait_for_ha_down,
    wait_for_ha_running,
)

E2E_DIR = Path(__file__).resolve().parent
REPO_ROOT = E2E_DIR.parent


def _install_files(runtime_config: Path) -> None:
    cc_src = REPO_ROOT / "custom_components" / "somnus"
    cc_dst = runtime_config / "custom_components" / "somnus"
    if cc_dst.exists():
        shutil.rmtree(cc_dst)
    shutil.copytree(cc_src, cc_dst)

    bp_src = REPO_ROOT / "blueprints" / "automation" / "somnus"
    bp_dst = runtime_config / "blueprints" / "automation" / "somnus"
    if bp_dst.exists():
        shutil.rmtree(bp_dst)
    shutil.copytree(bp_src, bp_dst)
    sys.stdout.write("Copied custom_components/somnus and blueprints/automation/somnus.\n")


def _restart_and_wait(base_url: str, token: str) -> None:
    wait_for_ha_running(base_url, token, timeout_s=120.0)
    status, _ = http_json(
        base_url, "/api/services/homeassistant/restart", method="POST", token=token, payload={}
    )
    if status not in (200, 201):
        raise ApiError(f"Restart service returned HTTP {status}")
    sys.stdout.write("Restart requested; waiting for Home Assistant to restart...\n")
    wait_for_ha_down(base_url, token, timeout_s=30.0)
    cfg = wait_for_ha_running(base_url, token, timeout_s=120.0)
    sys.stdout.write(f"Home Assistant is back (version {cfg.get('version')}, state=RUNNING).\n")


def _add_somnus_pad(base_url: str, token: str, host: str, port: int, zone_mode: str) -> str:
    st, flow = http_json(
        base_url,
        "/api/config/config_entries/flow",
        method="POST",
        token=token,
        payload={"handler": "somnus", "show_advanced_options": False},
    )
    if st != 200 or not isinstance(flow, dict) or not flow.get("flow_id"):
        raise ApiError(f"Start somnus config flow failed (HTTP {st}): {flow}")
    flow_id = str(flow["flow_id"])

    st2, res = http_json(
        base_url,
        f"/api/config/config_entries/flow/{flow_id}",
        method="POST",
        token=token,
        payload={"host": host, "port": port, "zone_mode": zone_mode},
    )
    if st2 != 200 or not isinstance(res, dict) or res.get("type") != "create_entry":
        raise ApiError(f"Submit somnus config flow failed (HTTP {st2}): {res}")
    entry_id = str(res["result"]["entry_id"])
    sys.stdout.write(f"Added Somnus Sleep Pad (entry_id={entry_id}, zone_mode={zone_mode}).\n")
    time.sleep(2.0)
    return entry_id


def _run_survey(base_url: str, token: str, out_file: Path) -> dict[str, Any]:
    env = os.environ.copy()
    env["HA_URL"] = base_url
    env["HA_TOKEN"] = token
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "agent" / "somnus_survey.py")],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise ApiError(f"somnus_survey.py failed (exit {proc.returncode}): {proc.stderr}")
    if token in proc.stdout or token in proc.stderr:
        raise ApiError("SECURITY FAILURE: token appeared in somnus_survey.py output")
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(proc.stdout, encoding="utf-8")
    report: dict[str, Any] = json.loads(proc.stdout)
    sys.stdout.write(
        "Survey complete: "
        f"registry_source={report['home_assistant']['registry_source']}, "
        f"summary={report['summary']}\n"
    )
    return report


def _create_disabled_automations(base_url: str, token: str, report: dict[str, Any]) -> list[str]:
    climate_id = report["somnus"]["entities"]["climate"][0]
    by_id = {e["id"]: e for e in report["catalogue"]}
    room_temp = by_id["room_aware_offset"]["matched_required"]["room_temperature"][0]

    automations = [
        (
            "somnus_bedtime_precool",
            {
                "id": "somnus_bedtime_precool",
                "alias": "Somnus Bedtime Precool",
                "description": "Created by e2e harness from bundled blueprint; disabled.",
                "initial_state": False,
                "use_blueprint": {
                    "path": "somnus/bedtime_precool.yaml",
                    "input": {
                        "climate_entity": climate_id,
                        "bedtime": "22:00:00",
                        "target_temperature": 18.5,
                    },
                },
            },
        ),
        (
            "somnus_room_aware_offset",
            {
                "id": "somnus_room_aware_offset",
                "alias": "Somnus Room-Aware Temperature Offset",
                "description": "Created by e2e harness from catalogue template; disabled.",
                "initial_state": False,
                "mode": "single",
                "triggers": [{"trigger": "time_pattern", "minutes": "/15"}],
                "conditions": [
                    {"condition": "state", "entity_id": climate_id, "state": "heat_cool"}
                ],
                "actions": [
                    {
                        "action": "climate.set_temperature",
                        "target": {"entity_id": climate_id},
                        "data": {
                            "temperature": (
                                "{{ ([[19.0 - (states('"
                                + room_temp
                                + "') | float(21.0) - 21.0) * 0.5, 14.0] | max, 32.0]"
                                " | min) | round(1) }}"
                            )
                        },
                    }
                ],
            },
        ),
    ]

    expected: list[str] = []
    for auto_id, cfg in automations:
        st, resp = http_json(
            base_url,
            f"/api/config/automation/config/{auto_id}",
            method="POST",
            token=token,
            payload=cfg,
        )
        if st != 200:
            raise ApiError(f"Create automation {auto_id} failed (HTTP {st}): {resp}")
        expected.append(f"{auto_id}:{cfg['alias']}")
        sys.stdout.write(f"Created disabled automation {auto_id} ({cfg['alias']}).\n")

    time.sleep(2.0)
    return expected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ha-url", default="http://127.0.0.1:8123")
    parser.add_argument("--token-file", type=Path, default=E2E_DIR / ".state" / "ha_token")
    parser.add_argument("--runtime-config", type=Path, default=E2E_DIR / "runtime-config")
    parser.add_argument("--pad-host", default="198.51.100.10")
    parser.add_argument("--pad-port", type=int, default=8080)
    parser.add_argument("--zone-mode", choices=("single", "dual"), default="single")
    parser.add_argument("--survey-out", type=Path, default=E2E_DIR / ".state" / "survey.json")
    args = parser.parse_args(argv)

    try:
        token = read_token_file(args.token_file)
        _install_files(args.runtime_config)
        _restart_and_wait(args.ha_url, token)
        _add_somnus_pad(args.ha_url, token, args.pad_host, args.pad_port, args.zone_mode)
        report = _run_survey(args.ha_url, token, args.survey_out)
        expected = _create_disabled_automations(args.ha_url, token, report)
    except ApiError as err:
        sys.stderr.write(f"Manual e2e error: {err}\n")
        return 1

    cmd = [
        sys.executable,
        str(E2E_DIR / "check_end_state.py"),
        "--ha-url",
        args.ha_url,
        "--token-file",
        str(args.token_file),
        "--zone-mode",
        args.zone_mode,
    ]
    for item in expected:
        cmd.extend(["--expect-automation", item])

    proc = subprocess.run(cmd, check=False)
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
