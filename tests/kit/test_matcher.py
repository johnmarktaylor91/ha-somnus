"""Tests for mechanical catalogue matching across bare, typical, and gadget-heavy homes."""

from __future__ import annotations

from typing import Any

from agent.somnus_survey import (
    HomeInventory,
    _match_requirement,
    build_home_inventory,
    build_survey_report,
    extract_somnus_summary,
    load_catalogue,
)

BASE_CONFIG: dict[str, Any] = {
    "version": "2026.12.3",
    "unit_system": {"temperature": "°C"},
}


def _somnus_single_states() -> list[dict[str, Any]]:
    return [
        {
            "entity_id": "climate.somnus_sleep_pad",
            "state": "off",
            "attributes": {
                "friendly_name": "Somnus Sleep Pad",
                "hvac_modes": ["off", "heat_cool"],
                "temperature": 19.0,
                "current_temperature": 20.5,
            },
        },
        {
            "entity_id": "sensor.somnus_sleep_pad_temperature",
            "state": "20.5",
            "attributes": {
                "friendly_name": "Somnus Sleep Pad Temperature",
                "device_class": "temperature",
                "unit_of_measurement": "°C",
            },
        },
        {
            "entity_id": "sensor.somnus_sleep_pad_target_temperature",
            "state": "19.0",
            "attributes": {
                "friendly_name": "Somnus Sleep Pad Target temperature",
                "device_class": "temperature",
                "unit_of_measurement": "°C",
            },
        },
        {
            "entity_id": "binary_sensor.somnus_sleep_pad_water_low",
            "state": "off",
            "attributes": {
                "friendly_name": "Somnus Sleep Pad Water low",
                "device_class": "problem",
            },
        },
        {
            "entity_id": "binary_sensor.somnus_sleep_pad_fault",
            "state": "off",
            "attributes": {
                "friendly_name": "Somnus Sleep Pad Fault",
                "device_class": "problem",
            },
        },
    ]


def _somnus_single_registry() -> list[dict[str, Any]]:
    return [
        {"entity_id": "climate.somnus_sleep_pad", "platform": "somnus", "area_id": "bedroom"},
        {
            "entity_id": "sensor.somnus_sleep_pad_temperature",
            "platform": "somnus",
            "area_id": "bedroom",
        },
        {
            "entity_id": "sensor.somnus_sleep_pad_target_temperature",
            "platform": "somnus",
            "area_id": "bedroom",
        },
        {
            "entity_id": "binary_sensor.somnus_sleep_pad_water_low",
            "platform": "somnus",
            "area_id": "bedroom",
        },
        {
            "entity_id": "binary_sensor.somnus_sleep_pad_fault",
            "platform": "somnus",
            "area_id": "bedroom",
        },
    ]


def _somnus_dual_states() -> list[dict[str, Any]]:
    return [
        {
            "entity_id": "climate.somnus_sleep_pad_side_a",
            "state": "heat_cool",
            "attributes": {"friendly_name": "Somnus Sleep Pad Side A", "temperature": 18.5},
        },
        {
            "entity_id": "climate.somnus_sleep_pad_side_b",
            "state": "off",
            "attributes": {"friendly_name": "Somnus Sleep Pad Side B", "temperature": 21.0},
        },
        {
            "entity_id": "sensor.somnus_sleep_pad_side_a_temperature",
            "state": "18.8",
            "attributes": {"device_class": "temperature", "unit_of_measurement": "°C"},
        },
        {
            "entity_id": "sensor.somnus_sleep_pad_side_b_temperature",
            "state": "20.1",
            "attributes": {"device_class": "temperature", "unit_of_measurement": "°C"},
        },
        {
            "entity_id": "binary_sensor.somnus_sleep_pad_side_a_water_low",
            "state": "off",
            "attributes": {"device_class": "problem"},
        },
        {
            "entity_id": "binary_sensor.somnus_sleep_pad_side_b_water_low",
            "state": "off",
            "attributes": {"device_class": "problem"},
        },
        {
            "entity_id": "binary_sensor.somnus_sleep_pad_fault",
            "state": "off",
            "attributes": {"device_class": "problem"},
        },
    ]


def _somnus_dual_registry() -> list[dict[str, Any]]:
    return [
        {"entity_id": s["entity_id"], "platform": "somnus", "area_id": "bedroom"}
        for s in _somnus_dual_states()
    ]


def _bare_home() -> HomeInventory:
    return build_home_inventory(
        config=BASE_CONFIG,
        states=_somnus_single_states(),
        services=[{"domain": "notify", "services": {"persistent_notification": {}}}],
        entity_registry=_somnus_single_registry(),
        area_registry=[{"area_id": "bedroom", "name": "Bedroom"}],
        config_entries=[{"entry_id": "e1", "domain": "somnus", "title": "Somnus Sleep Pad"}],
    )


def _typical_home() -> HomeInventory:
    states = [
        *_somnus_single_states(),
        {"entity_id": "person.sam", "state": "home", "attributes": {"friendly_name": "Sam"}},
        {
            "entity_id": "light.bedside_lamp",
            "state": "off",
            "attributes": {"friendly_name": "Bedside Lamp", "brightness": 120},
        },
        {
            "entity_id": "sensor.bedroom_temp",
            "state": "21.8",
            "attributes": {
                "friendly_name": "Bedroom Temperature",
                "device_class": "temperature",
                "unit_of_measurement": "°C",
            },
        },
        {
            "entity_id": "weather.home",
            "state": "clear-night",
            "attributes": {"friendly_name": "Home Weather", "temperature": 22.0},
        },
    ]
    registry = [
        *_somnus_single_registry(),
        {"entity_id": "light.bedside_lamp", "platform": "hue", "area_id": "bedroom"},
        {"entity_id": "sensor.bedroom_temp", "platform": "esphome", "area_id": "bedroom"},
    ]
    services = [
        {
            "domain": "notify",
            "services": {
                "persistent_notification": {},
                "mobile_app_sam_phone": {"name": "Sam Phone"},
            },
        }
    ]
    return build_home_inventory(
        config=BASE_CONFIG,
        states=states,
        services=services,
        entity_registry=registry,
        area_registry=[{"area_id": "bedroom", "name": "Bedroom"}],
        config_entries=[{"entry_id": "e1", "domain": "somnus", "title": "Somnus Sleep Pad"}],
    )


def _gadget_heavy_home() -> HomeInventory:
    states = [
        *_somnus_dual_states(),
        {"entity_id": "person.alex", "state": "home", "attributes": {"friendly_name": "Alex"}},
        {"entity_id": "person.morgan", "state": "home", "attributes": {"friendly_name": "Morgan"}},
        {
            "entity_id": "binary_sensor.bedroom_occupancy",
            "state": "on",
            "attributes": {"device_class": "occupancy", "friendly_name": "Bedroom Occupancy"},
        },
        {
            "entity_id": "light.bedroom_ceiling",
            "state": "on",
            "attributes": {
                "friendly_name": "Bedroom Ceiling",
                "brightness": 180,
                "color_temp_kelvin": 2700,
            },
        },
        {
            "entity_id": "cover.bedroom_shades",
            "state": "closed",
            "attributes": {"device_class": "shade", "friendly_name": "Bedroom Shades"},
        },
        {
            "entity_id": "sensor.bedroom_temp",
            "state": "21.4",
            "attributes": {"device_class": "temperature", "unit_of_measurement": "°C"},
        },
        {
            "entity_id": "sensor.bedroom_humidity",
            "state": "48",
            "attributes": {"device_class": "humidity", "unit_of_measurement": "%"},
        },
        {
            "entity_id": "sensor.bedroom_co2",
            "state": "820",
            "attributes": {"device_class": "carbon_dioxide", "unit_of_measurement": "ppm"},
        },
        {
            "entity_id": "climate.hallway_thermostat",
            "state": "heat",
            "attributes": {"friendly_name": "Hallway Thermostat", "temperature": 20.0},
        },
        {
            "entity_id": "sensor.phone_next_alarm",
            "state": "2026-12-10T06:45:00+00:00",
            "attributes": {"device_class": "timestamp", "friendly_name": "Phone Next Alarm"},
        },
        {
            "entity_id": "input_button.bedside_boost",
            "state": "unknown",
            "attributes": {"friendly_name": "Bedside Cooling Boost"},
        },
        {
            "entity_id": "weather.home",
            "state": "sunny",
            "attributes": {"temperature": 26.5},
        },
        {
            "entity_id": "calendar.work_schedule",
            "state": "off",
            "attributes": {"friendly_name": "Work Schedule"},
        },
        {
            "entity_id": "fan.bedroom_purifier",
            "state": "on",
            "attributes": {"friendly_name": "Bedroom Purifier"},
        },
        {
            "entity_id": "humidifier.bedroom_humidifier",
            "state": "off",
            "attributes": {"friendly_name": "Bedroom Humidifier"},
        },
    ]
    registry = [
        *_somnus_dual_registry(),
        {"entity_id": "binary_sensor.bedroom_occupancy", "platform": "mqtt", "area_id": "bedroom"},
        {"entity_id": "light.bedroom_ceiling", "platform": "hue", "area_id": "bedroom"},
        {"entity_id": "cover.bedroom_shades", "platform": "lutron", "area_id": "bedroom"},
        {"entity_id": "sensor.bedroom_temp", "platform": "mqtt", "device_id": "dev_env"},
        {"entity_id": "sensor.bedroom_humidity", "platform": "mqtt", "device_id": "dev_env"},
        {"entity_id": "sensor.bedroom_co2", "platform": "mqtt", "device_id": "dev_env"},
        {"entity_id": "climate.hallway_thermostat", "platform": "ecobee", "area_id": "hallway"},
    ]
    devices = [{"id": "dev_env", "area_id": "bedroom"}]
    areas = [
        {"area_id": "bedroom", "name": "Master Bedroom"},
        {"area_id": "hallway", "name": "Hallway"},
    ]
    services = [
        {
            "domain": "notify",
            "services": {
                "persistent_notification": {},
                "mobile_app_alex_phone": {"name": "Alex Phone"},
            },
        }
    ]
    return build_home_inventory(
        config=BASE_CONFIG,
        states=states,
        services=services,
        entity_registry=registry,
        device_registry=devices,
        area_registry=areas,
        config_entries=[{"entry_id": "e1", "domain": "somnus", "title": "Somnus Sleep Pad"}],
    )


def _by_id(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["id"]: entry for entry in report["catalogue"]}


def test_bare_home_matches_only_pad_only_automations() -> None:
    catalogue, _ = load_catalogue()
    report = build_survey_report(_bare_home(), catalogue)
    by_id = _by_id(report)

    assert report["somnus"]["configured"] is True
    assert report["somnus"]["zone_mode_inferred"] == "single"

    assert by_id["bedtime_precool"]["status"] == "ready"
    assert by_id["warm_wakeup"]["status"] == "ready"
    assert by_id["night_temperature_curve"]["status"] == "ready"

    # Somnus pad must NOT match as a room temperature sensor or home thermostat.
    assert by_id["room_aware_offset"]["status"] == "not_possible"
    assert by_id["heat_person_not_house"]["status"] == "not_possible"
    assert by_id["problem_notify"]["status"] == "not_possible"
    assert by_id["away_off"]["status"] == "not_possible"
    assert by_id["two_sleepers_profiles"]["status"] == "not_possible"
    assert report["summary"]["ready"] == 3


def test_typical_home_distinguishes_ready_partly_and_not_possible() -> None:
    catalogue, _ = load_catalogue()
    report = build_survey_report(_typical_home(), catalogue)
    by_id = _by_id(report)

    for entry_id in (
        "bedtime_precool",
        "warm_wakeup",
        "away_off",
        "problem_notify",
        "night_temperature_curve",
        "room_aware_offset",
        "goodnight_room_routine",
        "hot_night_forecast_precool",
    ):
        assert by_id[entry_id]["status"] == "ready", f"Expected {entry_id} to be ready"

    assert by_id["problem_notify"]["matched_required"]["notify_target"] == [
        "notify.mobile_app_sam_phone"
    ]
    # Has bedroom light, missing occupancy -> partly
    assert by_id["bed_exit_nightlight"]["status"] == "partly"
    assert any(m["slot"] == "bedroom_presence" for m in by_id["bed_exit_nightlight"]["missing"])

    # Has bedroom light without color_temp_kelvin -> near_match -> partly
    assert by_id["lights_warm_bed_cools"]["status"] == "partly"
    assert "tunable_light" in by_id["lights_warm_bed_cools"]["near_matches"]

    # Has notify target, missing CO2 -> partly
    assert by_id["bedroom_co2_prebed_alert"]["status"] == "partly"

    # Missing completely -> not_possible
    assert by_id["thermal_sunrise_alarm"]["status"] == "not_possible"
    assert by_id["calendar_shift_wakeup"]["status"] == "not_possible"
    assert by_id["heat_person_not_house"]["status"] == "not_possible"


def test_gadget_heavy_home_matches_all_v0_1_and_blocks_v0_2() -> None:
    catalogue, _ = load_catalogue()
    report = build_survey_report(_gadget_heavy_home(), catalogue)
    by_id = _by_id(report)

    assert report["somnus"]["zone_mode_inferred"] == "dual"
    for entry in report["catalogue"]:
        if entry["needs_v0_2"]:
            assert entry["status"] == "not_possible"
        else:
            assert entry["status"] == "ready", f"{entry['id']} missing: {entry['missing']}"

    # Verify device-level area inheritance worked for sensor.bedroom_temp
    assert by_id["room_aware_offset"]["matched_required"]["room_temperature"] == [
        "sensor.bedroom_temp"
    ]
    # Verify thermostat excludes Somnus climates
    assert by_id["heat_person_not_house"]["matched_required"]["home_thermostat"] == [
        "climate.hallway_thermostat"
    ]
    # Verify button in state "unknown" still matched
    assert by_id["too_hot_button"]["matched_required"]["bedside_button"] == [
        "input_button.bedside_boost"
    ]


def test_unavailable_entities_are_excluded_from_capability_matching() -> None:
    catalogue, _ = load_catalogue()
    states = [
        *_somnus_single_states(),
        {
            "entity_id": "calendar.work_schedule",
            "state": "unavailable",
            "attributes": {"friendly_name": "Work Schedule"},
        },
    ]
    inv = build_home_inventory(
        config=BASE_CONFIG,
        states=states,
        entity_registry=_somnus_single_registry(),
    )
    report = build_survey_report(inv, catalogue)
    by_id = _by_id(report)
    assert by_id["calendar_shift_wakeup"]["status"] == "not_possible"

    available = build_home_inventory(
        config=BASE_CONFIG,
        states=[
            *_somnus_single_states(),
            {
                "entity_id": "calendar.work_schedule",
                "state": "off",
                "attributes": {"friendly_name": "Work Schedule"},
            },
        ],
        entity_registry=_somnus_single_registry(),
    )
    assert _by_id(build_survey_report(available, catalogue))["calendar_shift_wakeup"]["status"] == (
        "ready"
    )


def test_rest_only_area_heuristic_and_somnus_fallback() -> None:
    catalogue, _ = load_catalogue()
    states = [
        *_somnus_single_states(),
        {
            "entity_id": "sensor.master_bedroom_temperature",
            "state": "22.0",
            "attributes": {
                "friendly_name": "Master Bedroom Temperature",
                "device_class": "temperature",
                "unit_of_measurement": "°C",
            },
        },
        {
            "entity_id": "sensor.kitchen_temperature",
            "state": "23.0",
            "attributes": {
                "friendly_name": "Kitchen Temperature",
                "device_class": "temperature",
                "unit_of_measurement": "°C",
            },
        },
    ]
    inv = build_home_inventory(
        config=BASE_CONFIG,
        states=states,
        registry_source="rest_only",
        warnings=["Fell back to REST-only"],
    )
    report = build_survey_report(inv, catalogue)
    by_id = _by_id(report)
    assert report["home_assistant"]["registry_source"] == "rest_only"
    assert by_id["room_aware_offset"]["status"] == "ready"
    assert by_id["room_aware_offset"]["matched_required"]["room_temperature"] == [
        "sensor.master_bedroom_temperature"
    ]


def _suite_states() -> list[dict[str, Any]]:
    """A bedroom whose area is not called bedroom, in a Fahrenheit home."""
    return [
        {
            "entity_id": "sensor.suite_temperature",
            "state": "70.0",
            "attributes": {
                "friendly_name": "Suite Temperature",
                "device_class": "temperature",
                "unit_of_measurement": "°F",
            },
        },
        {
            "entity_id": "input_button.doorbell_chime_test",
            "state": "unknown",
            "attributes": {"friendly_name": "Doorbell Chime Test"},
        },
    ]


def _suite_registry() -> list[dict[str, Any]]:
    return [{"entity_id": "sensor.suite_temperature", "platform": "template", "area_id": "suite"}]


FAHRENHEIT_CONFIG: dict[str, Any] = {
    "version": "2026.12.3",
    "unit_system": {"temperature": "°F"},
}


def test_fahrenheit_home_allows_warm_wakeup_and_still_blocks_celsius_only_entries() -> None:
    catalogue, _ = load_catalogue()
    inv = build_home_inventory(
        config=FAHRENHEIT_CONFIG,
        states=_somnus_single_states(),
        entity_registry=_somnus_single_registry(),
    )
    report = build_survey_report(inv, catalogue)
    by_id = _by_id(report)
    assert report["home_assistant"]["temperature_unit"] == "°F"
    assert any("Fahrenheit" in note and "54 to 108" in note for note in report["notes"])
    assert by_id["warm_wakeup"]["status"] == "ready"
    assert by_id["bedtime_precool"]["status"] == "ready"

    # A catalogue entry explicitly marked celsius_only is still blocked in Fahrenheit homes.
    celsius_only_catalogue = {
        "entries": [
            {
                **next(e for e in catalogue["entries"] if e["id"] == "warm_wakeup"),
                "id": "custom_celsius_only",
                "celsius_only": True,
            }
        ]
    }
    blocked = build_survey_report(inv, celsius_only_catalogue)
    assert _by_id(blocked)["custom_celsius_only"]["status"] == "not_possible"
    assert _by_id(blocked)["custom_celsius_only"]["missing"][0]["slot"] == "unit_system"

    metric = build_survey_report(
        build_home_inventory(
            config=BASE_CONFIG,
            states=_somnus_single_states(),
            entity_registry=_somnus_single_registry(),
        ),
        celsius_only_catalogue,
    )
    assert _by_id(metric)["custom_celsius_only"]["status"] == "ready"
    assert not any("Fahrenheit" in note for note in metric["notes"])


def test_bedroom_area_option_matches_an_area_with_another_name() -> None:
    catalogue, _ = load_catalogue()
    inv = build_home_inventory(
        config=FAHRENHEIT_CONFIG,
        states=[*_somnus_single_states(), *_suite_states()],
        entity_registry=[*_somnus_single_registry(), *_suite_registry()],
        # Home Assistant onboarding leaves a default, empty "Bedroom" area behind.
        area_registry=[
            {"area_id": "suite", "name": "Primary Suite"},
            {"area_id": "unused_bedroom", "name": "Bedroom"},
        ],
    )
    before = build_survey_report(inv, catalogue)
    assert _by_id(before)["room_aware_offset"]["status"] == "partly"
    assert before["home_assistant"]["areas"] == ["Bedroom", "Primary Suite"]
    assert any("--bedroom-area" in note for note in before["notes"])

    after = build_survey_report(inv, catalogue, bedroom_areas=("Primary Suite",))
    assert _by_id(after)["room_aware_offset"]["status"] == "ready"
    assert _by_id(after)["room_aware_offset"]["matched_required"]["room_temperature"] == [
        "sensor.suite_temperature"
    ]
    assert "primary suite" in after["home_assistant"]["bedroom_area_keywords"]
    assert not any("--bedroom-area" in note for note in after["notes"])
    # The catalogue mapping handed in is not changed by the extra area names.
    assert "primary suite" not in str(catalogue)


def test_unrelated_button_does_not_make_the_too_hot_button_ready() -> None:
    catalogue, _ = load_catalogue()
    inv = build_home_inventory(
        config=BASE_CONFIG,
        states=[*_somnus_single_states(), *_suite_states()],
        entity_registry=_somnus_single_registry(),
    )
    report = build_survey_report(inv, catalogue)
    assert _by_id(report)["too_hot_button"]["status"] == "not_possible"


def test_single_zone_pad_makes_dual_zone_entries_not_possible() -> None:
    catalogue, _ = load_catalogue()
    people = [
        {"entity_id": f"person.{name}", "state": "home", "attributes": {"friendly_name": name}}
        for name in ("alex", "sam")
    ]
    single = build_home_inventory(
        config=BASE_CONFIG,
        states=[*_somnus_single_states(), *people],
        entity_registry=_somnus_single_registry(),
    )
    report = build_survey_report(single, catalogue)
    assert _by_id(report)["two_sleepers_profiles"]["status"] == "not_possible"

    dual = build_home_inventory(
        config=BASE_CONFIG,
        states=[*_somnus_dual_states(), *people],
        entity_registry=_somnus_dual_registry(),
    )
    dual_report = build_survey_report(dual, catalogue)
    assert _by_id(dual_report)["two_sleepers_profiles"]["status"] == "ready"
    assert any("dual zone" in note for note in dual_report["notes"])


def test_discovery_flows_are_listed_only_for_somnus_and_none_when_unread() -> None:
    catalogue, _ = load_catalogue()
    flows = [
        {
            "flow_id": "f1",
            "handler": "somnus",
            "step_id": "discovery_confirm",
            "context": {"source": "dhcp"},
        },
        {"flow_id": "f2", "handler": "hue", "step_id": "link", "context": {"source": "zeroconf"}},
    ]
    inv = build_home_inventory(config=BASE_CONFIG, states=[], flows_in_progress=flows)
    report = build_survey_report(inv, catalogue)
    assert report["somnus"]["discovery_flows"] == [
        {"flow_id": "f1", "step_id": "discovery_confirm", "source": "dhcp"}
    ]
    unread = build_survey_report(build_home_inventory(config=BASE_CONFIG, states=[]), catalogue)
    assert unread["somnus"]["discovery_flows"] is None


def test_untracked_matched_person_entities_trigger_a_presence_warning() -> None:
    catalogue, _ = load_catalogue()
    # Two people in state "unknown" (like freshly onboarded Home Assistant people with no tracker).
    unknown_people = [
        {
            "entity_id": "person.demo_owner",
            "state": "unknown",
            "attributes": {"friendly_name": "Demo Owner", "device_trackers": []},
        },
        {
            "entity_id": "person.demo_partner",
            "state": "unknown",
            "attributes": {"friendly_name": "Demo Partner", "device_trackers": []},
        },
    ]
    report = build_survey_report(
        build_home_inventory(
            config=BASE_CONFIG,
            states=[*_somnus_dual_states(), *unknown_people],
            entity_registry=_somnus_dual_registry(),
        ),
        catalogue,
    )
    presence_notes = [n for n in report["notes"] if "presence" in n.lower()]
    assert len(presence_notes) == 1
    assert "person.demo_owner" in presence_notes[0]
    assert "person.demo_partner" in presence_notes[0]
    assert "unknown" in presence_notes[0]

    # Mixed home: tracked home/not_home and named-zone person with tracker do not warn;
    # a person with a non-home/not_home state and no tracker does warn.
    mixed_people = [
        {"entity_id": "person.alex", "state": "home", "attributes": {"friendly_name": "Alex"}},
        {"entity_id": "person.sam", "state": "not_home", "attributes": {"friendly_name": "Sam"}},
        {
            "entity_id": "person.pat",
            "state": "Work",
            "attributes": {
                "friendly_name": "Pat",
                "source": "device_tracker.pat_phone",
                "device_trackers": ["device_tracker.pat_phone"],
            },
        },
        {
            "entity_id": "person.guest",
            "state": "never_tracked",
            "attributes": {"friendly_name": "Guest"},
        },
    ]
    mixed_report = build_survey_report(
        build_home_inventory(
            config=BASE_CONFIG,
            states=[*_somnus_single_states(), *mixed_people],
            entity_registry=_somnus_single_registry(),
        ),
        catalogue,
    )
    mixed_notes = [n for n in mixed_report["notes"] if "presence" in n.lower()]
    assert len(mixed_notes) == 1
    assert "person.guest" in mixed_notes[0]
    for tracked in ("person.alex", "person.sam", "person.pat"):
        assert tracked not in mixed_notes[0]

    # All tracked people -> no presence warning.
    tracked_only = build_survey_report(
        build_home_inventory(
            config=BASE_CONFIG,
            states=[*_somnus_single_states(), *mixed_people[:3]],
            entity_registry=_somnus_single_registry(),
        ),
        catalogue,
    )
    assert not any("presence" in n.lower() for n in tracked_only["notes"])

    # Unmatched person entity (catalogue has no person slots) -> no presence warning.
    no_person_catalogue = {
        "entries": [entry for entry in catalogue["entries"] if entry["id"] == "problem_notify"]
    }
    unmatched_report = build_survey_report(
        build_home_inventory(
            config=BASE_CONFIG,
            states=[*_somnus_single_states(), unknown_people[0]],
            entity_registry=_somnus_single_registry(),
        ),
        no_person_catalogue,
    )
    assert not any("presence" in n.lower() for n in unmatched_report["notes"])


def test_build_home_inventory_ignores_non_dict_registry_and_flow_records() -> None:
    inv = build_home_inventory(
        config=BASE_CONFIG,
        states=[
            {
                "entity_id": "sensor.room_temp",
                "state": "21.0",
                "attributes": {"device_class": "temperature", "unit_of_measurement": "°C"},
            },
            # Duplicate entity_id should be ignored on second appearance.
            {
                "entity_id": "sensor.room_temp",
                "state": "99.0",
                "attributes": {},
            },
        ],
        area_registry=["bad-area", {"name": "Missing Id"}, {"area_id": "a1", "name": "Bedroom"}],  # type: ignore[list-item]
        device_registry=["bad-dev", {"id": "d1"}, {"id": "d2", "area_id": "a1"}],  # type: ignore[list-item]
        entity_registry=[
            "bad-ent",  # type: ignore[list-item]
            {"platform": "mqtt"},
            {"entity_id": "sensor.room_temp", "platform": "mqtt", "device_id": "d2"},
        ],
        config_entries=["bad-entry", {"entry_id": "e1", "domain": "somnus"}],  # type: ignore[list-item]
        flows_in_progress=["bad-flow", {"flow_id": "f1", "handler": "somnus"}],  # type: ignore[list-item]
    )
    assert inv.areas == ("Bedroom",)
    assert len(inv.entities) == 1
    assert inv.entities[0].state == "21.0"
    assert inv.entities[0].area_name == "Bedroom"
    assert inv.config_entries == ({"entry_id": "e1", "domain": "somnus"},)
    assert inv.flows_in_progress == ({"flow_id": "f1", "handler": "somnus"},)


def test_extract_somnus_summary_handles_unrecognized_domains_and_sensors() -> None:
    states = [
        {
            "entity_id": "switch.somnus_sleep_pad_power",
            "state": "on",
            "attributes": {},
        },
        {
            "entity_id": "sensor.somnus_sleep_pad_wifi_rssi",
            "state": "-55",
            "attributes": {"device_class": "signal_strength"},
        },
        {
            "entity_id": "binary_sensor.somnus_sleep_pad_connected",
            "state": "on",
            "attributes": {"device_class": "connectivity"},
        },
        {
            "entity_id": "binary_sensor.somnus_sleep_pad_water_low_fault",
            "state": "off",
            "attributes": {"device_class": "problem"},
        },
    ]
    registry = [
        {"entity_id": s["entity_id"], "platform": "somnus", "area_id": "bedroom"} for s in states
    ]
    inv = build_home_inventory(config=BASE_CONFIG, states=states, entity_registry=registry)
    summary = extract_somnus_summary(inv)
    assert summary.configured is True
    assert summary.zone_mode_inferred == "none"
    assert summary.climate == ()
    assert summary.temperature == ()
    assert summary.water_low == ("binary_sensor.somnus_sleep_pad_water_low_fault",)
    assert summary.fault == ("binary_sensor.somnus_sleep_pad_water_low_fault",)
    assert "switch.somnus_sleep_pad_power" in summary.all_entity_ids
    assert "sensor.somnus_sleep_pad_wifi_rssi" in summary.all_entity_ids


def test_match_requirement_filters_exclusions_units_and_formats_area_gap() -> None:
    inv = build_home_inventory(
        config=BASE_CONFIG,
        states=[
            {
                "entity_id": "sensor.hall_co2",
                "state": "700",
                "attributes": {
                    "friendly_name": "Hall CO2",
                    "device_class": "carbon_dioxide",
                    "unit_of_measurement": "ppm",
                },
            },
            {
                "entity_id": "sensor.bedroom_co2_excluded",
                "state": "650",
                "attributes": {
                    "friendly_name": "Bedroom CO2 Excluded",
                    "device_class": "carbon_dioxide",
                    "unit_of_measurement": "ppm",
                },
            },
            {
                "entity_id": "sensor.bedroom_co2_wrong_unit",
                "state": "650",
                "attributes": {
                    "friendly_name": "Bedroom CO2 Wrong Unit",
                    "device_class": "carbon_dioxide",
                    "unit_of_measurement": "ppb",
                },
            },
        ],
        entity_registry=[
            {"entity_id": "sensor.hall_co2", "platform": "mqtt", "area_id": "hall"},
            {"entity_id": "sensor.bedroom_co2_excluded", "platform": "mqtt", "area_id": "bed"},
            {"entity_id": "sensor.bedroom_co2_wrong_unit", "platform": "mqtt", "area_id": "bed"},
        ],
        area_registry=[
            {"area_id": "hall", "name": "Hallway"},
            {"area_id": "bed", "name": "Bedroom"},
        ],
    )
    req = {
        "slot": "co2",
        "domain": "sensor",
        "device_class": "carbon_dioxide",
        "unit": "PPM",
        "area_keywords": ["bedroom", "master"],
        "exclude_entity_ids": ["SENSOR.BEDROOM_CO2_EXCLUDED"],
    }
    matched, near = _match_requirement(req, inv.entities, frozenset())
    assert matched == []
    assert near == [
        {
            "entity_id": "sensor.hall_co2",
            "reason": "in area 'Hallway', expected one of ['bedroom', 'master']",
        }
    ]


def test_target_temperature_sensor_is_not_taken_for_the_water_temperature() -> None:
    """Only the water temperature sensor fills the pad's temperature role."""
    summary = extract_somnus_summary(_bare_home())
    assert summary.temperature == ("sensor.somnus_sleep_pad_temperature",)
    assert "sensor.somnus_sleep_pad_target_temperature" in summary.all_entity_ids
