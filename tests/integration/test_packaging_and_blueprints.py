"""Packaging, metadata, translation parity, brand, and blueprint schema tests."""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import shutil
import tomllib
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.automation.config import AUTOMATION_BLUEPRINT_SCHEMA
from homeassistant.components.blueprint.models import Blueprint
from homeassistant.components.climate.const import HVACMode
from homeassistant.const import (
    CONF_DELAY,
    CONF_HOST,
    CONF_PORT,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import script as ha_script
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from homeassistant.util.yaml import load_yaml
from PIL import Image
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    get_test_config_dir,
)
import yaml

from custom_components.somnus.const import CONF_ZONE_MODE, DEFAULT_NAME, DOMAIN
from custom_components.somnus.somnus_local import ZoneMode
from custom_components.somnus.somnus_local import __version__ as LIBRARY_VERSION
from somnus_fake.pytest_plugin import RunningFakePad

APACHE_2_0_SHA256 = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"

REPO_ROOT = Path(__file__).resolve().parents[2]
INTEGRATION_DIR = REPO_ROOT / "custom_components" / "somnus"
BLUEPRINTS_DIR = REPO_ROOT / "blueprints" / "automation" / "somnus"

HA_2026_10_4_QUALITY_SCALE_RULES: set[str] = {
    # Bronze (20)
    "action-setup",
    "appropriate-polling",
    "brands",
    "common-modules",
    "config-flow",
    "config-flow-test-coverage",
    "dependency-transparency",
    "docs-actions",
    "docs-conditions",
    "docs-high-level-description",
    "docs-installation-instructions",
    "docs-removal-instructions",
    "docs-triggers",
    "entity-event-setup",
    "entity-unique-id",
    "has-entity-name",
    "runtime-data",
    "test-before-configure",
    "test-before-setup",
    "unique-config-entry",
    # Silver (10)
    "action-exceptions",
    "config-entry-unloading",
    "docs-configuration-parameters",
    "docs-installation-parameters",
    "entity-unavailable",
    "integration-owner",
    "log-when-unavailable",
    "parallel-updates",
    "reauthentication-flow",
    "test-coverage",
    # Gold (21)
    "devices",
    "diagnostics",
    "discovery",
    "discovery-update-info",
    "docs-data-update",
    "docs-examples",
    "docs-known-limitations",
    "docs-supported-devices",
    "docs-supported-functions",
    "docs-troubleshooting",
    "docs-use-cases",
    "dynamic-devices",
    "entity-category",
    "entity-device-class",
    "entity-disabled-by-default",
    "entity-translations",
    "exception-translations",
    "icon-translations",
    "reconfiguration-flow",
    "repair-issues",
    "stale-devices",
    # Platinum (3)
    "async-dependency",
    "inject-websession",
    "strict-typing",
}


def _collect_keys(data: dict[str, Any], prefix: str = "") -> set[str]:
    keys: set[str] = set()
    for key, value in data.items():
        path = f"{prefix}.{key}" if prefix else key
        keys.add(path)
        if isinstance(value, dict):
            keys.update(_collect_keys(value, path))
    return keys


def test_manifest_fields_and_dhcp_matchers() -> None:
    """manifest.json has the expected DHCP matchers and fields."""
    manifest = json.loads((INTEGRATION_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["domain"] == "somnus"
    assert manifest["name"] == "Somnus Lab"
    assert manifest["codeowners"] == ["@johnmarktaylor91"]
    assert manifest["config_flow"] is True
    assert manifest["dhcp"] == [
        {"hostname": "somnuslabsleeppad*"},
        {"hostname": "mpy-esp32s3*"},
        {"registered_devices": True},
    ]
    assert manifest["documentation"] == "https://github.com/johnmarktaylor91/ha-somnus"
    assert manifest["issue_tracker"] == "https://github.com/johnmarktaylor91/ha-somnus/issues"
    assert manifest["integration_type"] == "device"
    assert manifest["iot_class"] == "local_polling"
    assert manifest["requirements"] == []
    assert manifest["version"] == "0.2.0"


def test_hacs_json_and_quality_scale_yaml() -> None:
    """hacs.json has the expected fields; quality_scale.yaml covers all 54 rules validly."""
    hacs = json.loads((REPO_ROOT / "hacs.json").read_text(encoding="utf-8"))
    assert hacs == {
        "name": "Somnus Sleep Pad",
        "homeassistant": "2026.11.0",
        "render_readme": True,
    }

    qs = yaml.safe_load((INTEGRATION_DIR / "quality_scale.yaml").read_text(encoding="utf-8"))
    rules = qs["rules"]
    assert len(HA_2026_10_4_QUALITY_SCALE_RULES) == 54
    assert set(rules.keys()) == HA_2026_10_4_QUALITY_SCALE_RULES
    for rule_name, entry in rules.items():
        if isinstance(entry, str):
            assert entry in {"done", "todo"}, f"Unexpected bare status for {rule_name}: {entry}"
        else:
            assert isinstance(entry, dict)
            assert entry["status"] in {"done", "todo", "exempt"}
            assert isinstance(entry["comment"], str) and entry["comment"].strip()


def test_translations_match_strings_json() -> None:
    """Every translations/*.json has the exact same key tree as strings.json."""
    strings = json.loads((INTEGRATION_DIR / "strings.json").read_text(encoding="utf-8"))
    expected_keys = _collect_keys(strings)
    translation_files = sorted((INTEGRATION_DIR / "translations").glob("*.json"))
    assert {f.name for f in translation_files} == {"de.json", "en.json", "sv.json"}
    for path in translation_files:
        data = json.loads(path.read_text(encoding="utf-8"))
        assert _collect_keys(data) == expected_keys, f"Key mismatch in {path.name}"


def test_license_is_verbatim_apache_2_0() -> None:
    """LICENSE matches the canonical verbatim Apache License 2.0 text."""
    digest = hashlib.sha256((REPO_ROOT / "LICENSE").read_bytes()).hexdigest()
    assert digest == APACHE_2_0_SHA256


def test_version_strings_agree() -> None:
    """pyproject.toml, somnus_local.__version__, and manifest.json versions agree."""
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    manifest = json.loads((INTEGRATION_DIR / "manifest.json").read_text(encoding="utf-8"))
    project_version = pyproject["project"]["version"]
    assert project_version == LIBRARY_VERSION == manifest["version"]


def test_brand_icons_dimensions() -> None:
    """Brand icon.png (256x256) and icon@2x.png (512x512) are valid PNGs."""
    for filename, expected_size in (("icon.png", (256, 256)), ("icon@2x.png", (512, 512))):
        img_path = INTEGRATION_DIR / "brand" / filename
        assert img_path.is_file()
        with Image.open(img_path) as image:
            assert image.format == "PNG"
            assert image.size == expected_size


@pytest.mark.parametrize(
    "filename",
    [
        "bedtime_precool.yaml",
        "warm_wakeup.yaml",
        "away_off.yaml",
        "problem_notify.yaml",
    ],
)
def test_bundled_blueprints_load_with_ha_schema(filename: str) -> None:
    """Every bundled blueprint loads cleanly with Home Assistant's Blueprint schema."""
    bp_path = BLUEPRINTS_DIR / filename
    assert bp_path.is_file()
    raw = load_yaml(str(bp_path))
    blueprint = Blueprint(
        raw,
        expected_domain="automation",
        path=filename,
        schema=AUTOMATION_BLUEPRINT_SCHEMA,
    )
    assert blueprint.domain == "automation"
    assert blueprint.name
    assert blueprint.inputs


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """Isolate blueprint tests in a private temp config dir instead of shared testing_config."""
    return hass_tmp_config_dir


def _install_blueprints_in_config(hass: HomeAssistant) -> None:
    """Copy the repository's blueprints into Home Assistant's isolated private config directory."""
    config_dir = Path(hass.config.config_dir).resolve()
    assert config_dir != Path(get_test_config_dir()).resolve()
    dest = config_dir / "blueprints" / "automation" / "somnus"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(BLUEPRINTS_DIR, dest)


async def _setup_fahrenheit_pad(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> tuple[MockConfigEntry, str]:
    """Set up a single-zone Somnus pad on a US_CUSTOMARY_SYSTEM (Fahrenheit) HA instance."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    fake_pad.pad.single_zone = True
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, "climate.somnus_sleep_pad"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_bedtime_precool_blueprint_in_fahrenheit(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """bedtime_precool runs cleanly under US_CUSTOMARY_SYSTEM and clamps to entity limits."""
    _install_blueprints_in_config(hass)
    _, entity_id = await _setup_fahrenheit_pad(hass, fake_pad)
    fake_pad.pad.requests.clear()

    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": [
                {
                    "id": "somnus_precool_f",
                    "alias": "Somnus Precool F",
                    "use_blueprint": {
                        "path": "somnus/bedtime_precool.yaml",
                        "input": {
                            "climate_entity": entity_id,
                            "bedtime": "22:00:00",
                            "target_temperature": 65.0,
                        },
                    },
                },
                {
                    "id": "somnus_precool_clamped_f",
                    "alias": "Somnus Precool Clamped F",
                    "use_blueprint": {
                        "path": "somnus/bedtime_precool.yaml",
                        "input": {
                            "climate_entity": entity_id,
                            "bedtime": "22:30:00",
                            "target_temperature": 120.0,
                        },
                    },
                },
            ]
        },
    )
    await hass.async_block_till_done()

    try:
        await hass.services.async_call(
            "automation",
            "trigger",
            {"entity_id": "automation.somnus_precool_f", "skip_condition": True},
            blocking=True,
        )
        await hass.async_block_till_done()
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == HVACMode.HEAT_COOL
        assert state.attributes["temperature"] == pytest.approx(65.0, abs=0.2)

        # Above max_temp (120 F) is clamped to entity max_temp rather than failing
        await hass.services.async_call(
            "automation",
            "trigger",
            {"entity_id": "automation.somnus_precool_clamped_f", "skip_condition": True},
            blocking=True,
        )
        await hass.async_block_till_done()
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes["temperature"] == pytest.approx(
            state.attributes["max_temp"], abs=0.2
        )
    finally:
        await hass.services.async_call(
            "automation", "turn_off", {"entity_id": "all"}, blocking=True
        )
        await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.freeze_time("2026-12-10 06:29:00+00:00", tick=False)
async def test_warm_wakeup_blueprint_ramping_before_wake_time_in_fahrenheit(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    freezer: FrozenDateTimeFactory,
) -> None:
    """warm_wakeup triggers at wake_time - ramp_minutes and finishes at wake_time in F."""
    await hass.config.async_set_time_zone("UTC")
    _install_blueprints_in_config(hass)
    fake_pad.pad.sides["side0"].target_t = 18.33  # ~65.0 F
    _, entity_id = await _setup_fahrenheit_pad(hass, fake_pad)
    fake_pad.pad.requests.clear()

    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": [
                {
                    "id": "somnus_wakeup_f",
                    "alias": "Somnus Wakeup F",
                    "use_blueprint": {
                        "path": "somnus/warm_wakeup.yaml",
                        "input": {
                            "climate_entity": entity_id,
                            "wake_time": "07:00:00",
                            "target_temperature": 95.0,
                            "ramp_minutes": 30,
                            "steps": 3,
                        },
                    },
                }
            ]
        },
    )
    await hass.async_block_till_done()

    timeline: list[tuple[str, timedelta, int]] = []

    async def _record_delay(self: ha_script._ScriptRun) -> None:
        delay_delta = self._get_pos_time_period_template(CONF_DELAY)
        post_count = sum(1 for r in fake_pad.pad.requests if r.method == "POST")
        timeline.append(("delay", delay_delta, post_count))
        freezer.tick(delay_delta)

    try:
        # At 06:29, nothing has fired yet.
        assert [r for r in fake_pad.pad.requests if r.method == "POST"] == []

        # At 06:30:00 (wake_time - 30m): triggers, powers on, then delays before each step so the
        # final step lands at wake_time (07:00:00).
        with patch.object(ha_script._ScriptRun, "_async_step_delay", _record_delay):
            freezer.move_to(datetime.fromisoformat("2026-12-10T06:30:00+00:00"))
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done()

        posts = [r for r in fake_pad.pad.requests if r.method == "POST"]
        assert [p.path for p in posts] == [
            "/api/power",
            "/api/target_t",
            "/api/target_t",
            "/api/target_t",
        ]
        # Each of the 3 delays is 10 minutes (3 * 10 = 30 min, ending at 07:00:00), and each delay
        # precedes its corresponding target write (after /api/power at index 1, then 2, then 3).
        assert [count for _, _, count in timeline] == [1, 2, 3]
        assert all(d.total_seconds() == pytest.approx(600.0, abs=0.01) for _, d, _ in timeline)
        assert dt_util.utcnow() == datetime.fromisoformat("2026-12-10T07:00:00+00:00")
        targets = [p.body["side0"]["target_t"] for p in posts[1:] if p.body is not None]
        assert targets[0] == pytest.approx(23.89, abs=0.2)  # ~75 F
        assert targets[1] == pytest.approx(29.44, abs=0.2)  # ~85 F
        assert targets[2] == pytest.approx(35.0, abs=0.2)  # 95 F
    finally:
        await hass.services.async_call(
            "automation", "turn_off", {"entity_id": "all"}, blocking=True
        )
        await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.freeze_time("2026-12-10 06:54:00+00:00", tick=False)
async def test_warm_wakeup_preserves_seconds_and_non_divisible_steps(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Wake-time seconds are respected and 5 min / 19 steps reaches wake time with no drift."""
    await hass.config.async_set_time_zone("UTC")
    _install_blueprints_in_config(hass)
    fake_pad.pad.sides["side0"].target_t = 18.33
    _, entity_id = await _setup_fahrenheit_pad(hass, fake_pad)
    fake_pad.pad.requests.clear()

    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": [
                {
                    "id": "somnus_wakeup_precise",
                    "alias": "Somnus Wakeup Precise",
                    "use_blueprint": {
                        "path": "somnus/warm_wakeup.yaml",
                        "input": {
                            "climate_entity": entity_id,
                            "wake_time": "07:00:45",
                            "target_temperature": 95.0,
                            "ramp_minutes": 5,
                            "steps": 19,
                        },
                    },
                }
            ]
        },
    )
    await hass.async_block_till_done()

    timeline: list[tuple[int, timedelta, datetime, datetime]] = []

    async def _record_delay(self: ha_script._ScriptRun) -> None:
        delay_delta = self._get_pos_time_period_template(CONF_DELAY)
        post_count = sum(1 for r in fake_pad.pad.requests if r.method == "POST")
        before = dt_util.utcnow()
        freezer.tick(delay_delta)
        timeline.append((post_count, delay_delta, before, dt_util.utcnow()))

    try:
        # Before the start minute (06:54:59), nothing triggers and no POSTs are sent.
        freezer.move_to(datetime.fromisoformat("2026-12-10T06:54:59+00:00"))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)
        assert [r for r in fake_pad.pad.requests if r.method == "POST"] == []
        assert timeline == []

        # At 06:55:00 the template trigger fires, waits 45s to 06:55:45 before turning the pad on,
        # and then executes 19 steps totaling 300s to finish at 07:00:45.
        with patch.object(ha_script._ScriptRun, "_async_step_delay", _record_delay):
            freezer.move_to(datetime.fromisoformat("2026-12-10T06:55:00+00:00"))
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done()

        posts = [r for r in fake_pad.pad.requests if r.method == "POST"]
        assert len(timeline) == 20  # 1 pre-start sub-minute delay + 19 step delays
        pre_posts, pre_delay, pre_before, pre_after = timeline[0]
        assert pre_posts == 0
        assert pre_before == datetime.fromisoformat("2026-12-10T06:55:00+00:00")
        assert pre_delay.total_seconds() == pytest.approx(45.0, abs=0.01)
        assert pre_after == datetime.fromisoformat("2026-12-10T06:55:45+00:00")

        step_entries = timeline[1:]
        assert [count for count, _, _, _ in step_entries] == list(range(1, 20))
        assert step_entries[0][2] == datetime.fromisoformat("2026-12-10T06:55:45+00:00")
        assert len(posts) == 20  # 1 power-on + 19 temperature steps
        total_delay_s = sum(delay.total_seconds() for _, delay, _, _ in step_entries)
        assert total_delay_s == pytest.approx(300.0, abs=0.01)
        expected_wake = datetime.fromisoformat("2026-12-10T07:00:45+00:00")
        assert abs((dt_util.utcnow() - expected_wake).total_seconds()) < 0.01
    finally:
        await hass.services.async_call(
            "automation", "turn_off", {"entity_id": "all"}, blocking=True
        )
        await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    (
        "setup_iso",
        "wake_time",
        "ramp_minutes",
        "steps",
        "no_fire_isos",
        "trigger_minute_iso",
        "expected_start_iso",
        "expected_wake_iso",
    ),
    [
        # Spring forward (2026-03-08, 02:00 EST -> 03:00 EDT): 03:30:45 EDT - 120m = 00:30:45 EST.
        (
            "2026-03-08T00:29:00-05:00",
            "03:30:45",
            120,
            6,
            ["2026-03-08T00:29:59-05:00"],
            "2026-03-08T00:30:00-05:00",
            "2026-03-08T00:30:45-05:00",
            "2026-03-08T03:30:45-04:00",
        ),
        # Fall back into fold=0 (2026-11-01): 02:30:45 EST - 120m = 01:30:45 EDT (not 00:30:45 EDT).
        (
            "2026-11-01T00:29:00-04:00",
            "02:30:45",
            120,
            6,
            [
                "2026-11-01T00:30:00-04:00",
                "2026-11-01T00:30:45-04:00",
                "2026-11-01T01:29:59-04:00",
            ],
            "2026-11-01T01:30:00-04:00",
            "2026-11-01T01:30:45-04:00",
            "2026-11-01T02:30:45-05:00",
        ),
        # Fall back into fold=1 (2026-11-01): 03:30:45 EST - 120m = 01:30:45 EST (not 01:30:45 EDT).
        (
            "2026-11-01T01:29:00-04:00",
            "03:30:45",
            120,
            6,
            [
                "2026-11-01T01:30:00-04:00",
                "2026-11-01T01:30:45-04:00",
                "2026-11-01T01:29:59-05:00",
            ],
            "2026-11-01T01:30:00-05:00",
            "2026-11-01T01:30:45-05:00",
            "2026-11-01T03:30:45-05:00",
        ),
    ],
    ids=["spring_forward", "fall_back_fold0", "fall_back_fold1"],
)
async def test_warm_wakeup_across_america_new_york_dst_transitions(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    freezer: FrozenDateTimeFactory,
    setup_iso: str,
    wake_time: str,
    ramp_minutes: int,
    steps: int,
    no_fire_isos: list[str],
    trigger_minute_iso: str,
    expected_start_iso: str,
    expected_wake_iso: str,
) -> None:
    """Start and every step deadline derive from one timezone-aware wake instant across DST."""
    # Complexity: a linear sequence of assertions (radon counts each assert);
    # cognitive complexity stays at 3 or below, so splitting would only scatter one scenario.
    ny = ZoneInfo("America/New_York")
    freezer.move_to(datetime.fromisoformat(setup_iso))
    await hass.config.async_set_time_zone("America/New_York")
    _install_blueprints_in_config(hass)
    fake_pad.pad.sides["side0"].target_t = 18.33
    _, entity_id = await _setup_fahrenheit_pad(hass, fake_pad)
    fake_pad.pad.requests.clear()

    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": [
                {
                    "id": "somnus_wakeup_dst",
                    "alias": "Somnus Wakeup DST",
                    "use_blueprint": {
                        "path": "somnus/warm_wakeup.yaml",
                        "input": {
                            "climate_entity": entity_id,
                            "wake_time": wake_time,
                            "target_temperature": 95.0,
                            "ramp_minutes": ramp_minutes,
                            "steps": steps,
                        },
                    },
                }
            ]
        },
    )
    await hass.async_block_till_done()

    timeline: list[tuple[int, timedelta, datetime]] = []

    async def _record_delay(self: ha_script._ScriptRun) -> None:
        delay_delta = self._get_pos_time_period_template(CONF_DELAY)
        post_count = sum(1 for r in fake_pad.pad.requests if r.method == "POST")
        freezer.tick(delay_delta)
        timeline.append((post_count, delay_delta, dt_util.utcnow().astimezone(ny)))

    try:
        for early_iso in no_fire_isos:
            freezer.move_to(datetime.fromisoformat(early_iso))
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done(wait_background_tasks=True)
            assert [r for r in fake_pad.pad.requests if r.method == "POST"] == []
            assert timeline == []

        # Entering the start minute waits the sub-minute pre-start delay (with pad still off),
        # then turns on at expected_start_iso and finishes every step at expected_wake_iso.
        with patch.object(ha_script._ScriptRun, "_async_step_delay", _record_delay):
            freezer.move_to(datetime.fromisoformat(trigger_minute_iso))
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done()

        posts = [r for r in fake_pad.pad.requests if r.method == "POST"]
        assert len(posts) == steps + 1
        assert posts[0].path == "/api/power"
        assert len(timeline) == steps + 1

        expected_start = datetime.fromisoformat(expected_start_iso)
        expected_wake = datetime.fromisoformat(expected_wake_iso)

        pre_posts, pre_delay, pre_after = timeline[0]
        assert pre_posts == 0
        assert pre_delay.total_seconds() == pytest.approx(45.0, abs=0.01)
        assert abs(pre_after.timestamp() - expected_start.timestamp()) < 0.01
        assert pre_after.utcoffset() == expected_start.utcoffset()

        step_entries = timeline[1:]
        assert [count for count, _, _ in step_entries] == list(range(1, steps + 1))
        step_times = [dt for _, _, dt in step_entries]
        assert expected_wake.timestamp() - expected_start.timestamp() == ramp_minutes * 60
        for idx, step_dt in enumerate(step_times, start=1):
            expected_step_ts = expected_start.timestamp() + (ramp_minutes * 60) * idx / steps
            assert abs(step_dt.timestamp() - expected_step_ts) < 0.01
        final_local = step_times[-1]
        assert final_local.year == expected_wake.year
        assert final_local.month == expected_wake.month
        assert final_local.day == expected_wake.day
        assert (final_local.hour, final_local.minute, final_local.second) == (
            expected_wake.hour,
            expected_wake.minute,
            expected_wake.second,
        )
        assert final_local.utcoffset() == expected_wake.utcoffset()
    finally:
        await hass.services.async_call(
            "automation", "turn_off", {"entity_id": "all"}, blocking=True
        )
        await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_away_off_and_problem_notify_blueprints_in_fahrenheit(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """away_off handles home->named_zone and zone->0; problem_notify ignores restart."""
    _install_blueprints_in_config(hass)
    fake_pad.pad.sides["side0"].is_on = True
    _, climate_id = await _setup_fahrenheit_pad(hass, fake_pad)
    water_sensor = "binary_sensor.somnus_sleep_pad_water_low"

    hass.states.async_set("person.alex", "home")
    hass.states.async_set("zone.home", "1")
    notified: list[dict[str, Any]] = []

    async def _record_notify(call: ServiceCall) -> None:
        notified.append(dict(call.data))

    hass.services.async_register("test", "notify_stub", _record_notify)

    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": [
                {
                    "id": "somnus_away_person",
                    "alias": "Somnus Away Person",
                    "use_blueprint": {
                        "path": "somnus/away_off.yaml",
                        "input": {
                            "presence_entity": "person.alex",
                            "climate_entities": [climate_id],
                            "for_minutes": 0,
                        },
                    },
                },
                {
                    "id": "somnus_away_zone",
                    "alias": "Somnus Away Zone",
                    "use_blueprint": {
                        "path": "somnus/away_off.yaml",
                        "input": {
                            "presence_entity": "zone.home",
                            "climate_entities": [climate_id],
                            "for_minutes": 0,
                        },
                    },
                },
                {
                    "id": "somnus_problem_notify",
                    "alias": "Somnus Problem Notify",
                    "use_blueprint": {
                        "path": "somnus/problem_notify.yaml",
                        "input": {
                            "problem_sensor": water_sensor,
                            "notify_action": [
                                {
                                    "action": "test.notify_stub",
                                    "data": {"message": "pad problem"},
                                }
                            ],
                        },
                    },
                },
            ]
        },
    )
    await hass.async_block_till_done()

    # Loss of presence tracking (unavailable/unknown) must NOT turn off an occupied bed.
    hass.states.async_set("person.alex", STATE_UNAVAILABLE)
    await hass.async_block_till_done()
    assert hass.states.get(climate_id).state == HVACMode.HEAT_COOL  # type: ignore[union-attr]
    assert fake_pad.pad.sides["side0"].is_on is True

    hass.states.async_set("person.alex", "home")
    await hass.async_block_till_done()
    hass.states.async_set("person.alex", STATE_UNKNOWN)
    await hass.async_block_till_done()
    assert hass.states.get(climate_id).state == HVACMode.HEAT_COOL  # type: ignore[union-attr]
    assert fake_pad.pad.sides["side0"].is_on is True

    # Person moving from home directly to another named zone turns pad off.
    hass.states.async_set("person.alex", "home")
    await hass.async_block_till_done()
    hass.states.async_set("person.alex", "work")
    await hass.async_block_till_done()
    assert hass.states.get(climate_id).state == HVACMode.OFF  # type: ignore[union-attr]

    # Turn pad back on and verify zone unavailable->0 does not trigger, while 1->0 turns it off.
    await hass.services.async_call("climate", "turn_on", {"entity_id": climate_id}, blocking=True)
    assert hass.states.get(climate_id).state == HVACMode.HEAT_COOL  # type: ignore[union-attr]
    hass.states.async_set("zone.home", STATE_UNAVAILABLE)
    await hass.async_block_till_done()
    hass.states.async_set("zone.home", "0")
    await hass.async_block_till_done()
    assert hass.states.get(climate_id).state == HVACMode.HEAT_COOL  # type: ignore[union-attr]

    hass.states.async_set("zone.home", "1")
    await hass.async_block_till_done()
    hass.states.async_set("zone.home", "0")
    await hass.async_block_till_done()
    assert hass.states.get(climate_id).state == HVACMode.OFF  # type: ignore[union-attr]

    # problem_notify fires on off->on, NOT on unavailable->on (restart case).
    hass.states.async_set(water_sensor, STATE_UNAVAILABLE)
    await hass.async_block_till_done()
    hass.states.async_set(water_sensor, STATE_ON)
    await hass.async_block_till_done()
    assert notified == []

    hass.states.async_set(water_sensor, STATE_OFF)
    await hass.async_block_till_done()
    hass.states.async_set(water_sensor, STATE_ON)
    await hass.async_block_till_done()
    assert notified == [{"message": "pad problem"}]
