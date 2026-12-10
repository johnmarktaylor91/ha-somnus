# Somnus Agent Setup Kit — End-to-End Harness

This harness starts a clean **Home Assistant 2026.10.4** container (`ghcr.io/home-assistant/home-assistant:2026.10.4`) alongside the fake Somnus sleep pad (`somnus_fake`) on a private Docker bridge network so you can test the full setup workflow without touching a real Home Assistant instance or a real sleep pad.

## Network isolation

- `somnus-fake` runs on the private Docker network `somnus-e2e-net` only, at the fixed address `198.51.100.10:8080`. No host port is published for the fake pad.
- `homeassistant` publishes port `8123` strictly on **`127.0.0.1:${HA_PORT:-8123}`**. Nothing is reachable from outside localhost.

## Seeded mock home

`e2e/seed-config/configuration.yaml` uses built-in Home Assistant platforms (`template`, `generic_thermostat`, `notify` group, `input_boolean`, `input_number`, `input_datetime`, `input_button`) to create a realistic bedroom and home environment:

| Entity ID | Domain / Class | Area (assigned during onboarding) |
|---|---|---|
| `binary_sensor.bedroom_occupancy` | `binary_sensor` (`occupancy`) | Bedroom |
| `light.bedroom_lamp` | `light` (brightness + color temp) | Bedroom |
| `cover.bedroom_shades` | `cover` (`shade`) | Bedroom |
| `sensor.bedroom_temperature` | `sensor` (`temperature`, °C) | Bedroom |
| `sensor.bedroom_humidity` | `sensor` (`humidity`, %) | Bedroom |
| `sensor.bedroom_co2` | `sensor` (`carbon_dioxide`, ppm) | Bedroom |
| `climate.home_thermostat` | `climate` (`generic_thermostat`) | — |
| `sensor.wearable_heart_rate` | `sensor` (`bpm`) | — |
| `sensor.wearable_readiness_score` | `sensor` | — |
| `sensor.phone_next_alarm` | `sensor` (`timestamp`) | — |
| `input_button.bedside_cooling_boost` | `input_button` | — |
| `weather.home_weather` | `weather` | — |
| `person.demo_owner` | `person` (created by onboarding) | — |
| `notify.mobile_app_demo_phone` | `notify` group service | — |

## Second seeded home (fit test)

`e2e/seed-config-b/configuration.yaml` is a home that differs from the first in the ways that test whether suggestions fit: US customary units (Fahrenheit), a bedroom area called **Primary Suite**, no occupancy sensor, no wearable sensors, a lamp without color temperature, and one unrelated button (`input_button.doorbell_chime_test`). Add the pad in **dual** zone mode.

```bash
rm -rf e2e/runtime-config
cp -r e2e/seed-config-b e2e/runtime-config
docker compose -f e2e/compose.yaml up -d --build
python3 e2e/onboard.py --ha-url http://127.0.0.1:8123 --token-file ../somnus-e2e-state/ha_token \
  --area-name "Primary Suite" \
  --area-entity light.suite_lamp --area-entity cover.suite_blinds \
  --area-entity sensor.suite_temperature --area-entity sensor.suite_humidity \
  --area-entity sensor.suite_co2
```

## Running the harness (scripted manual install)

From the repository root:

```bash
# 1. Prepare a fresh runtime config copy
rm -rf e2e/runtime-config e2e/.state
cp -r e2e/seed-config e2e/runtime-config

# 2. Build and start Home Assistant 2026.10.4 + fake pad (127.0.0.1 only)
docker compose -f e2e/compose.yaml up -d --build

# 3. Onboard non-interactively, create Bedroom area, and save mode-600 token
python3 e2e/onboard.py --ha-url http://127.0.0.1:8123 --token-file e2e/.state/ha_token

# 4. Run the scripted manual install, config flow, read-only survey,
#    disabled automation creation, and end-state checks
python3 e2e/run_manual_e2e.py \
  --ha-url http://127.0.0.1:8123 \
  --token-file e2e/.state/ha_token \
  --runtime-config e2e/runtime-config \
  --zone-mode single
```

## Running the read-only survey or verification checks individually

```bash
export HA_URL="http://127.0.0.1:8123"
export HA_TOKEN="$(cat e2e/.state/ha_token)"

# Read-only survey (standard library only)
python3 agent/somnus_survey.py

# End-state verification
python3 e2e/check_end_state.py \
  --ha-url "$HA_URL" \
  --zone-mode single \
  --expect-automation "somnus_bedtime_precool:Somnus Bedtime Precool" \
  --expect-automation "somnus_room_aware_offset:Somnus Room-Aware Temperature Offset"
```

## Testing with an AI coding agent

Follow steps 1–3 above, but pass `--token-file` a path outside the checkout (for example `../somnus-e2e-state/ha_token`) so the agent cannot read the token from a file in its working directory. Export `HA_URL` and `HA_TOKEN` from that file without printing the token, and give your agent the copy-paste prompt from the README. When it asks, answer as the owner: `<HA_CONFIG>` is `e2e/runtime-config`, and the pad address is `198.51.100.10` port `8080`.

Afterwards list everything the agent created and fail on anything enabled or unexpected:

```bash
python3 e2e/check_end_state.py --ha-url "$HA_URL" --zone-mode single --only-expected \
  --expect-automation "<id>:<alias>"
```

## Teardown

```bash
docker compose -f e2e/compose.yaml down -v --remove-orphans --rmi local
rm -rf e2e/runtime-config e2e/.state
```

Home Assistant writes into `e2e/runtime-config` as the container's root user. With rootless Docker those files belong to you. With rootful Docker remove them with:

```bash
docker run --rm -v "$PWD/e2e:/work" alpine rm -rf /work/runtime-config
```
