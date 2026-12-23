# Changelog

## 0.2.0

**Requires Home Assistant 2026.11.0 or newer.**

### Changed

- The thermostat uses the temperature fields that Home Assistant introduced in 2026.11. The old ones stop working in 2027.11.
- The pad's network address is recorded in the way that Home Assistant now expects. The old way stops working in 2027.12.
- In Fahrenheit, the thermostat goes from 54 to 108 °F in whole degrees, like the Somnus app. Automations that set less than 54 °F or more than 108 °F are now refused. Celsius is unchanged.
- In dual-zone mode the two sides are called Side A and Side B, like the Somnus app, instead of Zone 1 and Zone 2. Entity IDs from an earlier version stay the same.

### Added

- A notice in Repairs when the pad has not answered for an hour. It clears by itself.
- A target temperature sensor for each side, for history graphs and long-term statistics.
- Pads that join the network as `mpy-esp32s3` are found automatically.
- Installation from the Home Assistant Marketplace.

### Fixed

- The setup kit's cooling boost automation uses the pad's own lower limit, so it also works in Fahrenheit.

## 0.1.0

First version.
