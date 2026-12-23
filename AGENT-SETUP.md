# Agent Setup Guide for Somnus Sleep Pad (Home Assistant)

Hand this file to any AI coding agent (Claude Code, Codex, Gemini CLI, Cursor, or similar) to install the Somnus Sleep Pad Home Assistant integration, add your pad, survey your home read-only, suggest automations fitted to your existing devices, create only what you approve, and provide exact undo steps.

> **Rules for the agent:**
> 1. **Never ask the owner to paste a Home Assistant token into chat.** Ask them to export `HA_URL` and `HA_TOKEN` in their shell environment instead. Never echo, log, print, or save `HA_TOKEN` into any file, command output, or report. That rules out `env`, `printenv`, `set -x`, `curl -v`, and writing the token into a script or config file.
> 2. **Read first; change nothing until the owner agrees.** Do not copy files, restart Home Assistant, add config entries, or create automations without explicit confirmation at each write step.
> 3. **Create new automations disabled by default.** Every automation you create must start in state `off` (`initial_state: false`, verified after creation) until the owner reviews and enables it.
> 4. **Always report what you changed and how to undo every single change.**
> 5. **Talk only to `HA_URL`.** Do not scan the network, and do not send any request to the pad or to any other host. Home Assistant talks to the pad.

---

## Step 1: Confirm URL, environment token, and read-only connectivity

1. Ask the owner to confirm:
   - Their Home Assistant URL (for example `http://homeassistant.local:8123` or `http://homeassistant.local:8123`).
   - That they created a **Long-Lived Access Token** in Home Assistant (**Profile -> Security -> Long-Lived Access Tokens**) and exported both variables in the shell where the agent runs:

```bash
export HA_URL="http://homeassistant.local:8123"
export HA_TOKEN="<set locally in shell; never paste into chat>"
```

2. Verify that `HA_URL` and `HA_TOKEN` are set in the environment without printing `HA_TOKEN`:

```bash
test -n "$HA_URL" && test -n "$HA_TOKEN" && echo "Environment variables are set"
```

3. Run a read-only check of Home Assistant version and loaded components via REST `GET /api/config`:

```bash
curl -sS -H "Authorization: Bearer $HA_TOKEN" "$HA_URL/api/config" | python3 -c '
import json, sys
cfg = json.load(sys.stdin)
print("Version:", cfg.get("version"))
print("Unit system:", cfg.get("unit_system", {}).get("temperature"))
print("Somnus loaded:", "somnus" in cfg.get("components", []))
'
```

4. **Version gate:** Confirm the Home Assistant version is **2026.11.0 or newer**. If it is older, stop and tell the owner before making any changes.

---

## Step 2: Install the Somnus integration (only with owner consent)

Check whether `somnus` is already listed in `components` above or present in the Home Assistant config directory (`<HA_CONFIG>/custom_components/somnus`). If it is already installed, skip to Step 3.

`somnus` appears in `components` only once a pad has been added, so `Somnus loaded: False` right after installing and restarting is normal. The proof that the files are installed is that starting the config flow in Step 3 returns a form. If it returns `Invalid handler specified`, the files are not in `<HA_CONFIG>/custom_components/somnus` or Home Assistant has not restarted since they were copied.

Otherwise, ask the owner which installation path they want to use:

### Path A: Marketplace
1. Ask the owner to open **Settings > Marketplace**, choose **Add from link**, paste `https://github.com/johnmarktaylor91/ha-somnus`, then open **Somnus Sleep Pad** and install it. An owner who already uses HACS can add the same link there as a custom repository of type **Integration**.
2. Ask the owner to restart Home Assistant when ready.

### Path B: Manual copy from this repository
1. Confirm the path to the owner's Home Assistant config directory (`<HA_CONFIG>`, containing `configuration.yaml`).
2. With the owner's approval, copy the integration folder:
   - Copy `custom_components/somnus` from this repository to `<HA_CONFIG>/custom_components/somnus`.
   - Optionally copy `blueprints/automation/somnus` to `<HA_CONFIG>/blueprints/automation/somnus` if the owner plans to use the bundled blueprints.
3. **Restart only with explicit owner consent.** Ask the owner before restarting Home Assistant (either via UI **Settings -> System -> Restart** or via REST):

```bash
curl -sS -X POST -H "Authorization: Bearer $HA_TOKEN" "$HA_URL/api/services/homeassistant/restart"
```

4. Wait for Home Assistant to shut down and come back online. The restart call returns before Home Assistant stops, so a poll in the first few seconds can still say `RUNNING`. Wait until one poll of `GET /api/config` fails (or 15 seconds pass), then poll until it returns `200 OK` with `"state": "RUNNING"` before proceeding.

---

## Step 3: Add the Somnus Sleep Pad

Before starting the config flow, ask the owner to confirm:
1. **Local API is enabled** in the Somnus mobile app (default port `8080`, plain HTTP on the local network, no auth).
2. **Zone mode in the Somnus app:** ask explicitly whether the pad is set to **`single`** (Single zone) or **`dual`** (Dual zone). The Local API does not report zone mode; sending Side B writes in single-zone mode is undefined, so never guess.

### Option 1: Check for an existing DHCP discovery flow first

Home Assistant discovers the pad automatically on the same subnet via DHCP (by its hostname, which starts with `SomnusLabSleepPad`). Flows in progress cannot be listed over REST (`GET /api/config/config_entries/flow` answers `405 Method Not Allowed`), so use the read-only survey, which asks over WebSocket:

```bash
python3 agent/somnus_survey.py --compact | python3 -c '
import json, sys
print(json.dumps(json.load(sys.stdin)["somnus"]["discovery_flows"], indent=2))
'
```

- `[]` means no discovery is waiting: go to Option 2.
- `null` means the survey could not ask (WebSocket unavailable): ask the owner whether **Settings -> Devices & services** shows a discovered Somnus pad, and otherwise go to Option 2.
- An item (typically `"step_id": "discovery_confirm"`) is a discovered pad. Use its `flow_id` below.

For a discovered pad:
- Read its form with `GET $HA_URL/api/config/config_entries/flow/<flow_id>` and inspect `data_schema` (it always asks for `zone_mode`, and also asks for `port` if the probe on port `8080` did not answer).
- Confirm the discovered IP address, port, and `zone_mode` with the owner.
- Submit the flow:

```bash
curl -sS -X POST \
  -H "Authorization: Bearer $HA_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"zone_mode": "single"}' \
  "$HA_URL/api/config/config_entries/flow/<flow_id>"
```

(Include `"port": 8080` if `data_schema` requests it, and use `"dual"` if the owner chose dual zone.)

### Option 2: Manual config flow

If no DHCP discovery flow is offered, ask the owner for the pad's IP address, and its port if not `8080`. The integration does not accept host names; a DHCP reservation in the router keeps the address fixed. Then:

1. Start a new config flow for `somnus`:

```bash
curl -sS -X POST \
  -H "Authorization: Bearer $HA_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"handler": "somnus", "show_advanced_options": false}' \
  "$HA_URL/api/config/config_entries/flow"
```

   Read `flow_id` from the response in the same command that starts the flow (for example pipe it to `python3 -c 'import json,sys; r=json.load(sys.stdin); print(r.get("flow_id"), r.get("type"), r.get("step_id"))'`). Each POST to this URL starts another flow, and a lost `flow_id` cannot be looked up again. A flow you will not finish is removed with `DELETE $HA_URL/api/config/config_entries/flow/<flow_id>`.

2. Submit `host`, `port`, and `zone_mode` to that `flow_id`:

```bash
curl -sS -X POST \
  -H "Authorization: Bearer $HA_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"host": "<pad-ip>", "port": 8080, "zone_mode": "single"}' \
  "$HA_URL/api/config/config_entries/flow/<flow_id>"
```

3. Check the response:
   - `"type": "create_entry"` -> success; record the returned `result.entry_id` for the final report and undo instructions.
   - `"errors": {"base": "cannot_connect"}` -> verify Local API is enabled, IP/port match, and HA can reach the pad's VLAN.
   - `"errors": {"base": "not_somnus"}` -> another HTTP service is answering on that host and port.
   - `"errors": {"host": "invalid_ip"}` -> the value is not an IP address; ask the owner for the numeric address (for example `192.0.2.50`).
   - `"type": "abort", "reason": "already_configured"` -> the pad is already added.

4. Verify entities appeared via `GET /api/states`:
   - **Single zone (5 entities):** `climate.somnus_sleep_pad`, `sensor.somnus_sleep_pad_temperature`, `sensor.somnus_sleep_pad_target_temperature`, `binary_sensor.somnus_sleep_pad_water_low`, `binary_sensor.somnus_sleep_pad_fault`.
   - **Dual zone (9 entities):** `climate.somnus_sleep_pad_side_a`, `climate.somnus_sleep_pad_side_b`, `sensor.somnus_sleep_pad_side_a_temperature`, `sensor.somnus_sleep_pad_side_b_temperature`, `sensor.somnus_sleep_pad_side_a_target_temperature`, `sensor.somnus_sleep_pad_side_b_target_temperature`, `binary_sensor.somnus_sleep_pad_side_a_water_low`, `binary_sensor.somnus_sleep_pad_side_b_water_low`, `binary_sensor.somnus_sleep_pad_fault`.

---

## Step 4: Survey the home read-only

Run the bundled, standard-library-only survey script (requires no `pip install` and makes zero write calls):

```bash
python3 agent/somnus_survey.py
```

What the script reads (and the exact APIs to use if inspecting manually):
- **REST GET endpoints:**
  - `GET /api/config` (Home Assistant version and unit system)
  - `GET /api/states` (all entity states and attributes)
  - `GET /api/services` (available notification services)
  - `GET /api/config/config_entries/entry` (fallback config entries list)
- **WebSocket `/api/websocket` (read-only registry queries; falls back to REST-only with a warning if unavailable):**
  - `{"id": 1, "type": "config/entity_registry/list"}`
  - `{"id": 2, "type": "config/device_registry/list"}`
  - `{"id": 3, "type": "config/area_registry/list"}`
  - `{"id": 4, "type": "config_entries/get"}`

  - `{"id": 5, "type": "config_entries/flow/progress"}`

The script matches the home mechanically against `agent/catalogue.yaml` (automatically using `agent/catalogue.json` if PyYAML is not installed) and outputs JSON classifying every entry as `ready`, `partly`, or `not_possible`.

Read these parts of the report before building the menu:
- **`notes`:** things this home needs you to do first. Act on every note.
- **`home_assistant.temperature_unit`:** the unit Home Assistant uses for every temperature you send. The catalogue is written in Celsius (see Step 6).
- **`home_assistant.areas` and `bedroom_area_keywords`:** room-based entries look for an area whose name contains `bedroom`, `master` or `sleep`. If the pad's room has another name, ask the owner which area it is and run the survey again with that name:

```bash
python3 agent/somnus_survey.py --bedroom-area "Primary Suite"
```

- **`somnus.zone_mode_inferred`:** on a dual zone pad every Somnus placeholder stands for one zone, so ask the owner which zone each automation is for.

---

## Step 5: Present a short, tailored menu

Present a concise menu derived strictly from the survey report:
1. **Ready now (`status: "ready"`):** Group the best 4 to 8 fits first (plain essentials plus 2 or 3 showpieces matched to this home). For each item, show:
   - Entry number and title
   - Plain one-sentence description of what it does
   - Exact matched entity IDs from the owner's home
2. **Close / partly ready (`status: "partly"`):** Briefly note 2 to 4 items that are one sensor or area assignment away, naming what is missing.
3. **Future v0.2 items (`needs_v0_2: true`):** Mention only as optional preview notes; do not offer to create them on v0.1.
4. **The rest:** Say how many other `ready` items you left out and offer to list them, so the owner knows the menu is a selection.

Offer for creation only entries whose status is `ready`. Never offer a `not_possible` entry. Where a slot matched several entities, or matched loosely (any notification target, any button), name the candidates and let the owner choose. If the owner names a device the survey did not match, confirm its entity ID with them and use it. If `notes` warns that a matched `person` entity has state `unknown` or has never been `home` or `not_home`, tell the owner before offering presence items (such as away-off or two-sleeper profiles) that those automations will not act until a device tracker is linked to that person.

Ask the owner:
- Which items (if any) they want created.
- Any personal preferences needed for the picked items (bedtime, wake time, target temperatures in their unit system, quiet hours, or preferred notification target).
- On a dual zone pad, which zone (or both) each picked item is for.

If a picked item needs more automations than the owner would expect (for example one alert automation per sensor), say how many you will create before creating them.

Do not create anything until the owner replies with their selection.

---

## Step 6: Create only the picked automations (disabled by default)

For each automation the owner approves:
1. Pick a clean unique automation ID (for example `somnus_bedtime_precool`).
2. Build the JSON payload from `agent/catalogue.yaml`:
   - **Bundled blueprint entry:** Make sure the blueprint file exists under `<HA_CONFIG>/blueprints/automation/somnus/`, then send a `use_blueprint` config payload with `initial_state: false` and the matched entity IDs in `input`.
   - **Template entry:** Render `automation_template` by replacing each kit placeholder with the matched entity ID, then set the owner's confirmed temperatures and times. Keep `"initial_state": false`.
   - **Kit placeholders** are replaced as plain text before sending: `{{ <slot> }}` where `<slot>` is a slot name from that entry's `requires` or `optional` list (`{{ <slot>_0 }}` and `{{ <slot>_1 }}` are the first and second match of a slot that needs two), and `{{ somnus_climate }}`, `{{ somnus_temperature }}`, `{{ somnus_water_low }}`, `{{ somnus_fault }}`, `{{ somnus_climate_side_a }}`, `{{ somnus_climate_side_b }}` from `matched_somnus` in the survey. Everything else inside `{{ }}` or `{% %}` (for example `{{ prev_temp }}` or `{{ states(...) }}`) is Home Assistant template code and must stay exactly as written. Remove any line that uses an optional slot the home does not have.
   - **Dual zone:** `matched_somnus` lists both zones for each role. Use the zone the owner chose. For both zones, list both entity IDs as targets where the action allows it, or create one automation per zone, and put the zone in the alias.
   - **Notifications:** a match such as `notify.mobile_app_phone` that comes from `/api/services` is an action: call it as `action: notify.mobile_app_phone`. A `notify.*` entity that appears in `/api/states` is used with `action: notify.send_message` and `target: {entity_id: ...}`.
   - **One sensor per alert automation:** the `problem_notify` blueprint watches one binary sensor. Create one automation per sensor the owner wants covered (water low for each zone, and fault), and tell the owner the count first.
   - **Units:** every temperature, threshold, clamp, offset, and default `blueprint_inputs` temperature in `agent/catalogue.yaml` is written in Celsius. The bundled blueprints (`bedtime_precool.yaml` and `warm_wakeup.yaml`) are Fahrenheit-safe: they take `target_temperature` in Home Assistant's configured unit (`home_assistant.temperature_unit`) and clamp to the climate entity's `min_temp` and `max_temp`. Home Assistant passes temperatures to `climate.set_temperature` in `home_assistant.temperature_unit`. In a Fahrenheit home convert each absolute value with `F = C * 9/5 + 32` and each difference with `F = C * 9/5` (the pad accepts 54 to 108 °F, so replace a converted lower limit of 53.6 with 54 and an upper limit of 108.1 with 108), including blueprint inputs and numbers inside templates, and quote values to the owner in °F. If an entry is marked `celsius_only`, the survey reports it `not_possible` in a Fahrenheit home; do not create it there.
3. Create the automation via REST `POST /api/config/automation/config/<id>`:

```bash
curl -sS -X POST \
  -H "Authorization: Bearer $HA_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "id": "somnus_bedtime_precool",
    "alias": "Somnus Bedtime Precool",
    "description": "Created by agent setup kit; disabled until enabled by owner.",
    "initial_state": false,
    "use_blueprint": {
      "path": "somnus/bedtime_precool.yaml",
      "input": {
        "climate_entity": "climate.somnus_sleep_pad",
        "bedtime": "22:00:00",
        "target_temperature": 18.5
      }
    }
  }' \
  "$HA_URL/api/config/automation/config/somnus_bedtime_precool"
```

4. Verify the new automation exists in `GET /api/states` and is **disabled** (`state == "off"`). Find it by `attributes.id`, which equals the `<id>` you posted; its `entity_id` is derived from the alias and can differ from the id. If Home Assistant loaded it as `"on"`, immediately disable it using that `entity_id`:

```bash
curl -sS -X POST \
  -H "Authorization: Bearer $HA_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"entity_id": "automation.somnus_bedtime_precool"}' \
  "$HA_URL/api/services/automation/turn_off"
```

---

## Step 7: Report what was created and exact undo steps

Finish with a clear summary listing:
- **Integration installed:** install path used and files copied (if any).
- **Config entry created:** `entry_id`, pad host/port, and `zone_mode`.
- **Somnus entities discovered:** exact entity IDs.
- **Automations created:** each automation's `id`, `alias`, `entity_id`, matched entities, and confirmation that its state is `off` (disabled). Explain how to enable each one in **Settings -> Automations & scenes** once reviewed.
- **Exact undo commands:**
  - Delete any created automation:
    ```bash
    curl -sS -X DELETE -H "Authorization: Bearer $HA_TOKEN" "$HA_URL/api/config/automation/config/<id>"
    ```
    (or delete it in **Settings -> Automations & scenes**).
  - Remove the Somnus Sleep Pad config entry:
    ```bash
    curl -sS -X DELETE -H "Authorization: Bearer $HA_TOKEN" "$HA_URL/api/config/config_entries/entry/<entry_id>"
    ```
    (or **Settings -> Devices & services -> Somnus Lab -> Delete**).
  - Remove the integration files: delete `<HA_CONFIG>/custom_components/somnus` (and any copied files under `<HA_CONFIG>/blueprints/automation/somnus`), or uninstall it in the Marketplace or HACS, then restart Home Assistant.

---

## Short Copy-Paste Prompt

Owners can paste this prompt into any coding agent from a checkout of this repository:

> Read `AGENT-SETUP.md` in this repository and follow it step by step to set up my Somnus Sleep Pad in Home Assistant. Use `HA_URL` and `HA_TOKEN` from my shell environment (never ask me to paste the token into chat and never print it). Read first and ask before making any change or restarting Home Assistant. After adding the pad, run `python3 agent/somnus_survey.py` read-only, show me a short menu of automations matched to my actual devices, create only the ones I pick (disabled until I turn them on), and end with exact undo steps for everything created.
