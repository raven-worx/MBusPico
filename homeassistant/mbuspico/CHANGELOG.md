# Changelog

## 3.5

- Fixed: an MQTT broker that did not answer stopped MBusPico completely (no meter readings, no HTTP and UDP) until the broker answered again. Publishing now gives up after 10 s
- When Home Assistant provides no MQTT broker, the log shows the reason (e.g. `Service not enabled`) and what to do
- The add-on remembers the MQTT broker Home Assistant provided last, and uses it while Home Assistant provides none (e.g. when the Mosquitto broker add-on did not register its broker again after its broker restarted)
- The add-on looks up the broker of Home Assistant again when publishing to it fails, e.g. because the reinstalled Mosquitto broker add-on uses a new password
- Every log line starts with the date and time. While publishing fails, the failure is logged once a minute, and it is logged when publishing works again

## 3.4

- All meter values are also published as one JSON object to the MQTT topic `<MQTT topic prefix>/data` (e.g. `MBusPico/data`), in the same format as via HTTP
- The JSON data (MQTT, HTTP and UDP) now includes the reactive energy (`reactiveEnergyPlus`, `reactiveEnergyMinus`)
- Fixed: with the Kaifa MA309M profile the meter number contained one byte too many, which could make the JSON data invalid

## 3.3

- Fixed: MQTT stayed disabled until the add-on was restarted when Home Assistant provided no MQTT broker at startup (e.g. the Mosquitto broker add-on started later). The add-on now looks for the broker again every minute and starts publishing as soon as it is available.

## 3.2

- Fixed: no Home Assistant sensors were created when the meter does not send its meter number (e.g. some Sagemcom T210-D meters)
- The sensors are announced again every hour, so they come back if the MQTT broker lost them

**Note:** the sensor IDs changed. If you already got MBusPico sensors with 3.1, a second MBusPico device appears; delete the old one in Home Assistant (Settings → Devices & services → MQTT) and use the new sensors in your Energy dashboard.

## 3.1

- First release as Home Assistant add-on
- Meter values are announced to Home Assistant via MQTT discovery
- Uses the MQTT broker of Home Assistant (Mosquitto broker add-on) when no broker is configured
