# Somnus Sleep Pad for Home Assistant

[![Validate](https://github.com/johnmarktaylor91/ha-somnus/actions/workflows/validate.yml/badge.svg)](https://github.com/johnmarktaylor91/ha-somnus/actions/workflows/validate.yml)

Control a Somnus Lab Sleep Pad from Home Assistant over your own network, using the pad's Local API. Commands go straight from Home Assistant to the pad, with no cloud service and no Somnus account sign-in.

This is a community integration. It is not made by, affiliated with or endorsed by Somnus Lab.

## What it does

- Adds the pad to Home Assistant as a thermostat (one per side in dual-zone mode): on, off and a target water temperature from 12.0 °C to 42.3 °C. In Fahrenheit it uses whole degrees from 54 °F to 108 °F, like the Somnus app.
- Records the water temperature and the target temperature, so you can graph one against the other.
- Warns you when the water is low, the pad reports a fault, or the pad has not answered for an hour.
- Works with pads set to **single zone** or **dual zone** in the Somnus app.
- Finds the pad on your network by itself, or takes its IP address.
- Comes with four automation blueprints, and a [setup kit](#setup-with-an-ai-coding-agent) that lets an AI coding agent install it and suggest automations for the devices you already own.

It needs Home Assistant **2026.11.0** or newer. It has been run on one real pad in single-zone mode; dual-zone mode has been tested only against a simulated pad.

## Security

The pad's Local API has **no password and no encryption**. Once it is on, any device on your home network can read the pad and change its temperature. Keep the pad on a network you trust, and never forward its port to the internet.

## Before you start

1. Connect the pad to the same network as Home Assistant.
2. Turn on the Local API:
   1. Update the Somnus app and the pad's firmware.
   2. In the app, open the device's settings and tap the three-dot menu in the top-right corner.
   3. Go to **Advanced Settings**, choose **Local API (Beta)** and turn on **Enable Local API**.
   4. Note the IP address and port shown on that page. The port is normally `8080`.
3. Note whether the app has the pad set to single zone or dual zone.
4. In your router, give the pad a fixed IP address (a DHCP reservation).

## Installation

### Marketplace

[![Open in the Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=johnmarktaylor91&repository=ha-somnus&category=integration)

The Marketplace is part of Home Assistant. Use the button above, or add the link by hand:

1. Go to **Settings > Marketplace** and choose **Add from link**.
2. Paste `https://github.com/johnmarktaylor91/ha-somnus` and add it.
3. Open **Somnus Sleep Pad** and install it.
4. Restart Home Assistant.

The Marketplace then tells you when a new version is out.

### HACS

If you already use HACS, add the same link there instead: open the three-dot menu, choose **Custom repositories**, enter the link with the type **Integration**, then download **Somnus Sleep Pad** and restart Home Assistant.

### Manual

1. Download this repository ([ZIP](https://github.com/johnmarktaylor91/ha-somnus/archive/refs/heads/main.zip)).
2. Copy its `custom_components/somnus` folder to `custom_components/somnus` in your Home Assistant configuration folder.
3. Restart Home Assistant.

## Setup

### If Home Assistant finds the pad

Open **Settings > Devices & services**. If a Somnus card is waiting there, select it, confirm the port if asked, and choose the zone mode that matches the Somnus app.

Some pads join the network under the name `mpy-esp32s3` instead of a Somnus name. Home Assistant offers a device with that name only if it answers as a pad on port `8080`, so turn on the Local API first. If you use another port, add the pad by hand as described below.

### If it does not

1. Go to **Settings > Devices & services > Add integration**.
2. Search for **Somnus Lab**.
3. Enter:
   - **IP address**: the pad's IPv4 or IPv6 address, for example `192.0.2.50`. The Somnus app shows it on the Local API page.
   - **Port**: the port from the same page (default `8080`).
   - **Zone mode**: single zone (default) or dual zone, matching the Somnus app.

### Changing it later

- **Reconfigure**, in the integration's menu, changes the IP address or port. The new address is tested before it is saved.
- **Configure** switches between single zone and dual zone. Going from dual to single removes the Side B entities; switching back brings them back with the same unique IDs.

## Zone modes

The Somnus local HTTP API does not report whether the pad is configured for single-zone or dual-zone operation in the Somnus app. Choose the mode that matches the app:

- **Single zone** (default): Creates 5 entities. All writes target `side0` only; the integration never sends `side1` writes. The `Water low` diagnostic binary sensor reports on if either side reports low water.
- **Dual zone**: Creates 9 entities (independent climate, temperature sensor, target temperature sensor, and water-low binary sensor for Side A and Side B, plus the device fault sensor). Side A is `side0` in the pad's API and Side B is `side1`.

## Entities

The entity IDs listed below are those created on a **fresh install** with the default device name `Somnus Sleep Pad`. Because single-zone mode and dual-zone Side A share the same unique IDs, switching modes later via **Configure** updates display names while keeping existing Side A entity IDs (for example, an install that started in single mode keeps `climate.somnus_sleep_pad` for Side A after switching to dual mode, and one that started in dual mode keeps `climate.somnus_sleep_pad_side_a` in single mode).

Version 0.1.0 called the two sides Zone 1 and Zone 2. After an update they are shown as Side A and Side B, and their entity IDs stay as they were, so your automations keep working.

### Single-zone mode (5 entities)

| Platform | Entity | Fresh-install Entity ID | Unique ID | Details |
|---|---|---|---|---|
| `climate` | Somnus Sleep Pad | `climate.somnus_sleep_pad` | `{entry_id}_side0_climate` | Modes `off`, `heat_cool`; target 12.0-42.3 °C in 0.5 °C steps, or 54-108 °F in 1 °F steps |
| `sensor` | Temperature | `sensor.somnus_sleep_pad_temperature` | `{entry_id}_side0_temperature` | Current water temperature (`measurement`, 1 decimal) |
| `sensor` | Target temperature | `sensor.somnus_sleep_pad_target_temperature` | `{entry_id}_side0_target_temperature` | Target water temperature (`measurement`, 1 decimal) |
| `binary_sensor` | Water low | `binary_sensor.somnus_sleep_pad_water_low` | `{entry_id}_side0_water_low` | `problem` diagnostic; on if either side reports low water |
| `binary_sensor` | Fault | `binary_sensor.somnus_sleep_pad_fault` | `{entry_id}_fault` | `problem` diagnostic; on when pad reports `error: true` |

### Dual-zone mode (9 entities)

| Platform | Entity | Fresh-install Entity ID | Unique ID | Details |
|---|---|---|---|---|
| `climate` | Side A / Side B | `climate.somnus_sleep_pad_side_a`, `climate.somnus_sleep_pad_side_b` | `{entry_id}_side0_climate`, `{entry_id}_side1_climate` | Independent power and target temperature per side |
| `sensor` | Side A temperature / Side B temperature | `sensor.somnus_sleep_pad_side_a_temperature`, `sensor.somnus_sleep_pad_side_b_temperature` | `{entry_id}_side0_temperature`, `{entry_id}_side1_temperature` | Current water temperature per side |
| `sensor` | Side A target temperature / Side B target temperature | `sensor.somnus_sleep_pad_side_a_target_temperature`, `sensor.somnus_sleep_pad_side_b_target_temperature` | `{entry_id}_side0_target_temperature`, `{entry_id}_side1_target_temperature` | Target water temperature per side |
| `binary_sensor` | Side A water low / Side B water low | `binary_sensor.somnus_sleep_pad_side_a_water_low`, `binary_sensor.somnus_sleep_pad_side_b_water_low` | `{entry_id}_side0_water_low`, `{entry_id}_side1_water_low` | `problem` diagnostic per side |
| `binary_sensor` | Fault | `binary_sensor.somnus_sleep_pad_fault` | `{entry_id}_fault` | `problem` diagnostic for the device |

## Data updates and Repairs

- The integration polls `GET /api/state` every **30 seconds**.
- Climate commands (`climate.set_temperature`, `climate.set_hvac_mode`, `climate.turn_on`, `climate.turn_off`) update entity state immediately from the POST response without an extra GET.
- All requests to a pad are serialized so the device never receives overlapping HTTP requests.
- **Repairs issues**: If low water is reported on 2 consecutive polls, a warning Repairs issue (`water_low`) is raised; if `error` is true on 2 consecutive polls, an error Repairs issue (`device_fault`) is raised. If the pad gives no usable reply for **60 minutes**, a warning Repairs issue (`unreachable`) is raised, also when the pad was already offline as Home Assistant started. All three clear automatically once the condition clears, and are removed if the integration is unloaded.

## Automation blueprints and examples

The Marketplace, HACS and the manual installation copy only the integration, so import the blueprints you want:

| Blueprint | What it does | |
|---|---|---|
| Bedtime Precool | Sets a target temperature and turns the pad on at bedtime | [Import](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https://github.com/johnmarktaylor91/ha-somnus/blob/main/blueprints/automation/somnus/bedtime_precool.yaml) |
| Warm Wake-up Ramp | Warms the pad in steps before your wake time | [Import](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https://github.com/johnmarktaylor91/ha-somnus/blob/main/blueprints/automation/somnus/warm_wakeup.yaml) |
| Turn Off When Away | Turns the pad off when a person leaves home or a zone empties | [Import](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https://github.com/johnmarktaylor91/ha-somnus/blob/main/blueprints/automation/somnus/away_off.yaml) |
| Problem Notification | Notifies you when the water is low or the pad reports a fault | [Import](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https://github.com/johnmarktaylor91/ha-somnus/blob/main/blueprints/automation/somnus/problem_notify.yaml) |

You can also use the pad in your own automations with the standard `climate` actions. This one cools the pad at 10 PM. It is written for a home that uses Celsius; in a Fahrenheit home, change `18.5` to `65`.

```yaml
automation:
  - alias: "Precool sleep pad at 22:00"
    triggers:
      - trigger: time
        at: "22:00:00"
    actions:
      - action: climate.set_temperature
        target:
          entity_id: climate.somnus_sleep_pad
        data:
          # Celsius installation (use 65 on a Fahrenheit installation)
          temperature: 18.5
      - action: climate.turn_on
        target:
          entity_id: climate.somnus_sleep_pad
```

Home Assistant exposes the pad's `climate` entities to Assist by default, so you can also control them by voice, or from a local language model or MCP client connected to Home Assistant.

## Setup with an AI coding agent

If you use an AI coding agent (such as Claude Code, Codex, Gemini CLI or Cursor), it can do the setup with you:

- [`AGENT-SETUP.md`](AGENT-SETUP.md) has the steps it follows. It asks before every change, creates automations switched off, and ends with a list of how to undo everything.
- [`agent/somnus_survey.py`](agent/somnus_survey.py) reads your home without changing anything and matches your devices against the automation ideas in [`agent/catalogue.yaml`](agent/catalogue.yaml).

In a shell, set `HA_URL` to your Home Assistant address and `HA_TOKEN` to a Home Assistant Long-Lived Access Token. Then paste this prompt into your agent from a copy of this repository:

> Read `AGENT-SETUP.md` in this repository and follow it step by step to set up my Somnus Sleep Pad in Home Assistant. Use `HA_URL` and `HA_TOKEN` from my shell environment (never ask me to paste the token into chat and never print it). Read first and ask before making any change or restarting Home Assistant. After adding the pad, run `python3 agent/somnus_survey.py` read-only, show me a short menu of automations matched to my actual devices, create only the ones I pick (disabled until I turn them on), and end with exact undo steps for everything created.

## Known limitations

- **Beta Local API**: Somnus labels the Local API a beta feature, so a firmware update could change it.
- **No authentication or encryption**: See [Security](#security).
- **Zone mode not reported by API**: The local API does not report whether single-zone or dual-zone mode is selected in the Somnus app, so you must keep the integration's zone mode in sync with the app manually.
- **IP address changes**: An unpaused single pad moving to a free address is followed automatically by DHCP discovery. Whenever an address conflict pauses an entry, DHCP never moves or resumes it automatically; you confirm the new address in **Repairs** (one tap when Home Assistant saw the pad at the new address) or via **Reconfigure**, or remove a retired pad from its Repairs card or with the entry's **Delete** action. Configuring a DHCP reservation per pad in your router avoids address changes and pauses altogether.
- **Two or more pads need fixed IP addresses**: The pad's Local API does not report a serial number or MAC address, so the integration cannot tell which pad answers at an address. Without a fixed IP address (a DHCP reservation in your router) for each pad, one pad's thermostat actions and automations could reach the other pad if two pads trade addresses. Home Assistant's DHCP watcher compares a pad's MAC address with the last DHCP record for that MAC: a pad that used X, then Y, then X is followed, while Home Assistant can leave a same-address return unreported when the pad's DHCP details have not changed, so a pad that comes back to an address without Home Assistant seeing any change cannot be told apart. Whenever DHCP shows another pad at an entry's address, or a known pad at an address another entry is bound to, the integration pauses control (no polls, no writes, outstanding writes cancelled) for every entry involved, keeps it paused across restarts, and raises a fixable Repairs issue. Only you can bind, move, resume, or remove a paused entry: in Repairs you can choose the IP address where the pad was last seen (one tap, while that observation is still current), enter an IP address, or remove the entry if the pad is gone. **Reconfigure** from the entry menu also lets you confirm or change an IP address; to remove a retired pad, use its Repairs card or the entry's **Delete** action (see [Removal](#removal)). If a future API version adds a stable device identifier, the integration will be able to verify the pad on every poll.
- **No device identity in API**: The HTTP API does not expose a serial number or MAC address. Manual entries have no unique ID until DHCP discovery matches the pad's IP address; device and entity IDs remain stable because they are anchored to the config entry ID.
- **No occupancy or biometrics**: The local HTTP API exposes temperature, power, water level, and fault state only.
- **Warm Wake-up Ramp enable window**: Enabling or reloading the `warm_wakeup.yaml` automation less than one minute before the ramp starts skips that morning's ramp, because Home Assistant evaluates its DST-safe template trigger on minute boundaries.
- **No custom actions in v0.1**: Control uses standard Home Assistant `climate` actions only.

## Troubleshooting

- **Cannot connect during setup**: Verify the Local HTTP API is enabled in the Somnus app, confirm the IP address and port, and verify Home Assistant can reach the pad's VLAN/subnet.
- **"Not a working Somnus Sleep Pad" error**: Another HTTP service is answering on that IP address and port, or the endpoint returned an unexpected status or payload.
- **Temperature shows `unknown`**: The pad reports `current_t: null` until its first sensor reading after boot; the value will populate automatically on a subsequent poll.
- **Diagnostics**: Download diagnostics from the device page (**Download diagnostics**). IP addresses and MAC unique IDs are automatically redacted before sharing in bug reports.

## Removal

1. Go to **Settings > Devices & services > Somnus Lab**.
2. Open the three-dot menu on the pad's entry and select **Delete**. This does not affect other pads.
3. Uninstall **Somnus Sleep Pad** in the Marketplace or HACS, or delete the `custom_components/somnus` folder, and restart Home Assistant.

To add the pad again later, use **Add integration** and enter its IP address.

## Development

The async Python client for the Local API is in [`custom_components/somnus/somnus_local`](custom_components/somnus/somnus_local), and ships with the integration. [`somnus_fake`](somnus_fake) is a simulated pad for tests and demos: run `python -m somnus_fake --help`. The tests need Python 3.14, run against the simulated pad and never contact a real one:

```bash
pip install pytest-cov pytest-homeassistant-custom-component==0.13.375 aiohttp
pytest
```

German and Swedish translations are machine-translated; corrections are welcome.

## License

Apache-2.0. See [LICENSE](LICENSE).
