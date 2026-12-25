# Changelog

## 0.2.0

First public version, successor of the add-on
[brunata-fetcher-ha-addon](https://github.com/MtheK/brunata-fetcher-ha-addon) 0.2.x.

- Reads the portal directly, without browser, add-on and MQTT
- Checks portal and account during setup and offers only existing data
- Consumption in all units of the portal, with a device for each meter and each room
- Adds the whole history to the long-term statistics and assigns new values to the
  month they belong to. Optional: spread evenly over the days of the month
- Optional: last month, previous year, forecast, estimate for the current month,
  weather adjusted heating, rooms in kWh, comparison with the property and the
  national average
- Optional: light mode with a single device and only the measured values
- Optional: notification in Home Assistant when the portal has a new month or a new
  meter
- New rooms get their sensors and their history automatically
- Keeps the history of years that the portal no longer lists
- Takes over the entities of the add-on and of Christoph Hornung's version of it,
  including history and statistics
- Requires Home Assistant 2026.5 or newer
