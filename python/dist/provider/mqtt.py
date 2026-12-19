import sys
import random

if sys.implementation.name == "micropython":
	import uasyncio as asyncio
else:
	import asyncio
	import json
	import os
	import time
	import urllib.error
	import urllib.request
	import paho.mqtt.client as mqtt_client

# Home Assistant Supervisor endpoint returning the MQTT broker provided by an add-on (e.g. Mosquitto broker)
_SUPERVISOR_MQTT_SERVICE_URL = "http://supervisor/services/mqtt"
# topic prefix Home Assistant listens on for MQTT discovery
_HA_DISCOVERY_PREFIX = "homeassistant"
# interval to announce the sensors again, in case the broker lost the retained announcements
_HA_DISCOVERY_INTERVAL_S = 3600
# interval to look up the broker of Home Assistant again while it provides none (e.g. because the
# Mosquitto broker add-on started after this add-on) or while publishing to it fails (e.g. because it changed)
_BROKER_RETRY_INTERVAL_S = 60
# file in the persistent storage of the add-on remembering the broker Home Assistant provided last
_BROKER_MEMORY_FILE = "/data/mqtt_broker.json"
# maximum time to publish a reading, including connecting to the broker
_PUBLISH_TIMEOUT_S = 10
# while publishing keeps failing, log the failure only once per interval
_PUBLISH_FAILURE_LOG_INTERVAL_S = 60

# broker connection settings resolved by setup(); None if MQTT can not be used (yet)
_BROKER = None
# where _BROKER comes from: "configured", "Home Assistant" or "remembered" (the broker Home Assistant provided last)
_BROKER_SOURCE = None
# time.monotonic() from which on the broker of Home Assistant is to be looked up again; None if not
_BROKER_LOOKUP_AT = None
# copy of the remembered broker, in case the file can not be written
_BROKER_MEMORY = None
# time.monotonic() of the last published Home Assistant discovery config; None if not published yet
_DISCOVERY_PUBLISHED_AT = None
# True while a reading is being published: readings arriving meanwhile are skipped
_BUSY = False
# time.monotonic() of the last logged publishing failure; None if the last reading was published
_PUBLISH_FAILURE_LOGGED_AT = None

# meter values announced to Home Assistant: (field, name, unit, device class, state class)
_HA_SENSORS = [
	("activePowerPlus", "Power import", "W", "power", "measurement"),
	("activePowerMinus", "Power export", "W", "power", "measurement"),
	("activeEnergyPlus", "Energy import", "Wh", "energy", "total_increasing"),
	("activeEnergyMinus", "Energy export", "Wh", "energy", "total_increasing"),
	("reactiveEnergyPlus", "Reactive energy import", "varh", None, "total_increasing"),
	("reactiveEnergyMinus", "Reactive energy export", "varh", None, "total_increasing"),
	("voltageL1", "Voltage L1", "V", "voltage", "measurement"),
	("voltageL2", "Voltage L2", "V", "voltage", "measurement"),
	("voltageL3", "Voltage L3", "V", "voltage", "measurement"),
	("currentL1", "Current L1", "A", "current", "measurement"),
	("currentL2", "Current L2", "A", "current", "measurement"),
	("currentL3", "Current L3", "A", "current", "measurement"),
	# the scale of the power factor differs between meter profiles -> published without unit/device class
	("powerFactor", "Power factor", None, None, "measurement"),
]

# meter profile -> (manufacturer, model) shown in Home Assistant
_HA_DEVICE_MODELS = {
	"KAIFA_MA309M_NETZNOE": ("Kaifa", "MA309M"),
	"SAGEMCOM_T210D": ("Sagemcom", "T210-D"),
}


def _supervisor_error(e):
	# the reason the Supervisor gives in its error response, e.g. "Service not enabled"
	try:
		message = json.loads(e.read().decode("utf-8")).get("message")
	except Exception:
		message = None
	return (message or str(e.reason)) + " (HTTP " + str(e.code) + ")"


def _supervisor_mqtt_service(token, quiet):
	# Returns the MQTT broker Home Assistant provides, or None if it provides none (yet).
	# quiet: do not log why there is none (used when looking up the broker again)
	request = urllib.request.Request(_SUPERVISOR_MQTT_SERVICE_URL, headers={"Authorization": "Bearer " + token})
	reason = None
	# no add-on has registered a broker with Home Assistant (the Supervisor answers "Service not enabled").
	# The Mosquitto broker add-on registers its broker when it starts, and removes the registration when its broker stops
	not_registered = True
	try:
		with urllib.request.urlopen(request, timeout=10) as response:
			result = json.load(response)
		data = result.get("data", result) if isinstance(result, dict) else None
		if isinstance(data, dict) and data.get("host"):
			return data
	except urllib.error.HTTPError as e:
		reason = _supervisor_error(e)
		not_registered = e.code == 400
	except Exception as e:
		reason = str(e)
		not_registered = False
	if not quiet:
		print("MQTT: Home Assistant provides no MQTT broker" + (": " + reason if reason else ""))
		if not_registered:
			print("MQTT: is the Mosquitto broker add-on installed and started? If it is, restart it: it registers its broker with Home Assistant when it starts")
	return None


def _remembered_broker():
	try:
		with open(_BROKER_MEMORY_FILE) as f:
			broker = json.load(f)
		if isinstance(broker, dict) and broker.get("host"):
			return broker
	except Exception:
		pass
	return _BROKER_MEMORY


def _remember_broker(service):
	# Remembers the broker Home Assistant provides, to use it while Home Assistant provides none:
	# e.g. when the Mosquitto broker add-on keeps running but did not register its broker again
	global _BROKER_MEMORY
	broker = {key: service.get(key) for key in ("host", "port", "username", "password", "ssl")}
	if broker == _remembered_broker():
		return
	_BROKER_MEMORY = broker
	try:
		# only readable by the add-on, as it contains the password for the broker
		temp_file = _BROKER_MEMORY_FILE + ".tmp"
		with os.fdopen(os.open(temp_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
			json.dump(broker, f)
		os.replace(temp_file, _BROKER_MEMORY_FILE)
	except Exception as e:
		print("MQTT: can not remember the broker of Home Assistant:", e)


def setup(config, quiet=False):
	# Resolves the MQTT broker to publish to. Returns False if MQTT can not be used (yet).
	# While Home Assistant provides no broker, the broker it provided last is used (if any),
	# and Send() looks up the broker of Home Assistant again from time to time.
	# quiet: do not log why there is no broker (used when looking it up again)
	global _BROKER, _BROKER_SOURCE, _BROKER_LOOKUP_AT
	previous = (_BROKER, _BROKER_SOURCE)
	_BROKER = None
	_BROKER_SOURCE = None
	_BROKER_LOOKUP_AT = None
	if sys.implementation.name == "micropython":
		return False

	host = config.MBUSPICO_MQTT_BROKER_ADDRESS.strip()
	port = config.MBUSPICO_MQTT_BROKER_PORT
	user = config.MBUSPICO_MQTT_AUTH_USER
	password = config.MBUSPICO_MQTT_AUTH_PWD
	source = "configured"

	# no broker configured: use the broker of Home Assistant.
	# Only when running as add-on: the Supervisor passes SUPERVISOR_TOKEN to every add-on it runs
	token = os.getenv("SUPERVISOR_TOKEN")
	if not host and token:
		service = _supervisor_mqtt_service(token, quiet)
		if service:
			source = "Home Assistant"
			_remember_broker(service)
		else:
			# the broker add-on may not be started yet, or may not have registered its broker (again)
			_BROKER_LOOKUP_AT = time.monotonic() + _BROKER_RETRY_INTERVAL_S
			service = _remembered_broker()
			if not service:
				if not quiet:
					print("MQTT: looking for the broker of Home Assistant again every " + str(_BROKER_RETRY_INTERVAL_S) + " s")
				return False
			source = "remembered"
		host = str(service["host"])
		port = int(service.get("port") or 1883)
		user = service.get("username") or ""
		password = service.get("password") or ""
		if service.get("ssl") and not quiet:
			print("MQTT: the broker of Home Assistant requires SSL, which is not supported")

	if not host:
		print("MQTT: no broker address configured -> MQTT disabled")
		return False

	_BROKER = {
		"hostname": host,
		"port": port,
		"auth": {'username':user, 'password':password} if len(user) > 0 else None,
	}
	_BROKER_SOURCE = source
	# when looking up the broker again, only log a change
	if (_BROKER, _BROKER_SOURCE) != previous:
		if source == "remembered":
			print("MQTT: using the broker Home Assistant provided last: " + host + ":" + str(port)
				+ " (looking for the broker of Home Assistant again every " + str(_BROKER_RETRY_INTERVAL_S) + " s)")
		else:
			print("MQTT: using " + source + " broker " + host + ":" + str(port))
	return True


def _ha_id(text):
	# Home Assistant ids and MQTT topic levels: only use [a-zA-Z0-9_-]
	return "".join([c if (c.isalnum() or c in "_-") else "_" for c in text])


def _ha_discovery_messages(meterdata, prefix, config):
	# The ids are based on the topic prefix, not on the meter number: not every meter sends its number,
	# and the prefix identifies this MBusPico on the broker anyway, as its values are published below it.
	topic_id = _ha_id(prefix.strip("/")).lower()
	node_id = "mbuspico" if topic_id in ("", "mbuspico") else "mbuspico_" + topic_id
	manufacturer, model = _HA_DEVICE_MODELS.get(config.MBUSPICO_DEVICE.upper(), (None, config.MBUSPICO_DEVICE))
	device = {
		"identifiers": [node_id],
		"name": "MBusPico",
		"model": model,
	}
	if manufacturer:
		device["manufacturer"] = manufacturer
	if meterdata.meterNumber:
		device["serial_number"] = meterdata.meterNumber
	origin = {"name": "MBusPico", "support_url": "https://github.com/raven-worx/MBusPico"}

	msgs = []
	for field, name, unit, device_class, state_class in _HA_SENSORS:
		payload = {
			"name": name,
			"unique_id": node_id + "_" + field.lower(),
			"state_topic": prefix + field,
			"state_class": state_class,
			"device": device,
			"origin": origin,
		}
		if unit:
			payload["unit_of_measurement"] = unit
		if device_class:
			payload["device_class"] = device_class
		topic = _HA_DISCOVERY_PREFIX + "/sensor/" + node_id + "/" + field.lower() + "/config"
		msgs.append({'topic':topic, 'payload':json.dumps(payload), 'qos':0, 'retain':True})
	return msgs


async def _retry_setup(config):
	# Looks up the broker of Home Assistant again when due: it can become available after this add-on
	# started (e.g. the Mosquitto broker add-on starts later), and it can change (e.g. a reinstalled
	# Mosquitto broker add-on uses a new password)
	if _BROKER_LOOKUP_AT is None or time.monotonic() < _BROKER_LOOKUP_AT:
		return
	# in a worker thread, in case the Supervisor answers slowly
	await asyncio.get_running_loop().run_in_executor(None, setup, config, True)


def _look_up_broker_again():
	# publishing to the broker of Home Assistant failed: it may have changed, so look it up again
	global _BROKER_LOOKUP_AT
	if _BROKER_SOURCE in ("Home Assistant", "remembered") and _BROKER_LOOKUP_AT is None:
		_BROKER_LOOKUP_AT = time.monotonic() + _BROKER_RETRY_INTERVAL_S


def _new_client(client_id):
	# paho-mqtt 2 needs the version of the callback API, older versions do not know it
	if hasattr(mqtt_client, "CallbackAPIVersion"):
		return mqtt_client.Client(mqtt_client.CallbackAPIVersion.VERSION1, client_id=client_id, reconnect_on_failure=False)
	return mqtt_client.Client(client_id=client_id, reconnect_on_failure=False)


def _publish(msgs, client_id, broker):
	# Publishes the messages within _PUBLISH_TIMEOUT_S, raises an exception otherwise.
	# Unlike paho's publish.multiple(), it gives up when the broker does not answer or drops the connection,
	# instead of trying to reconnect until the broker works again.
	deadline = time.monotonic() + _PUBLISH_TIMEOUT_S
	client = _new_client(client_id)
	if broker["auth"]:
		client.username_pw_set(broker["auth"]["username"], broker["auth"]["password"])
	connack = []
	client.on_connect = lambda client, userdata, flags, rc: connack.append(rc)

	def wait_until(done, step):
		while not done():
			if time.monotonic() >= deadline:
				raise TimeoutError("the broker did not answer within " + str(_PUBLISH_TIMEOUT_S) + " s (" + step + ")")
			rc = client.loop(timeout=0.1)
			if rc != mqtt_client.MQTT_ERR_SUCCESS and not done():
				raise ConnectionError("connection to the broker lost (" + mqtt_client.error_string(rc) + ")")

	client.connect(broker["hostname"], broker["port"], keepalive=60)
	try:
		wait_until(lambda: len(connack) > 0, "connecting")
		if connack[0] != 0:
			raise ConnectionError("the broker refused the connection: " + mqtt_client.connack_string(connack[0]))
		infos = [client.publish(m['topic'], m['payload'], qos=m['qos'], retain=m['retain']) for m in msgs]
		wait_until(lambda: all(info.is_published() for info in infos), "publishing")
	finally:
		try:
			client.disconnect()
		except Exception:
			pass
		sock = client.socket()
		if sock is not None:
			sock.close()


def _log_publish_failure(e):
	# while publishing keeps failing, log it only once per interval
	global _PUBLISH_FAILURE_LOGGED_AT
	now = time.monotonic()
	if _PUBLISH_FAILURE_LOGGED_AT is None or now - _PUBLISH_FAILURE_LOGGED_AT >= _PUBLISH_FAILURE_LOG_INTERVAL_S:
		print("MQTT: publishing meter data failed:", e)
		_PUBLISH_FAILURE_LOGGED_AT = now


async def Send(meterdata, config):
	global _BUSY
	if sys.implementation.name == "micropython":
		return
	if _BUSY:
		# the previous reading is still being published (e.g. the broker answers slowly): skip this one
		return
	_BUSY = True
	try:
		await _send(meterdata, config)
	finally:
		_BUSY = False


async def _send(meterdata, config):
	global _DISCOVERY_PUBLISHED_AT, _PUBLISH_FAILURE_LOGGED_AT
	await _retry_setup(config)
	if _BROKER is None:
		return

	cid = "MBusPico-" + str(random.getrandbits(24))
	
	prefix = config.MBUSPICO_MQTT_TOPIC_PREFIX.strip()
	if len(prefix) > 0:
		prefix += "/"
	
	msgs = [
		{'topic':prefix+"activePowerPlus", 'payload':str(meterdata.activePowerPlus), 'qos':0, 'retain':False},
		{'topic':prefix+"activePowerMinus", 'payload':str(meterdata.activePowerMinus), 'qos':0, 'retain':False},
		{'topic':prefix+"activeEnergyPlus", 'payload':str(meterdata.activeEnergyPlus), 'qos':0, 'retain':False},
		{'topic':prefix+"activeEnergyMinus", 'payload':str(meterdata.activeEnergyMinus), 'qos':0, 'retain':False},
		{'topic':prefix+"reactiveEnergyPlus", 'payload':str(meterdata.reactiveEnergyPlus), 'qos':0, 'retain':False},
		{'topic':prefix+"reactiveEnergyMinus", 'payload':str(meterdata.reactiveEnergyMinus), 'qos':0, 'retain':False},
		{'topic':prefix+"voltageL1", 'payload':str(meterdata.voltageL1), 'qos':0, 'retain':False},
		{'topic':prefix+"voltageL2", 'payload':str(meterdata.voltageL2), 'qos':0, 'retain':False},
		{'topic':prefix+"voltageL3", 'payload':str(meterdata.voltageL3), 'qos':0, 'retain':False},
		{'topic':prefix+"currentL1", 'payload':str(meterdata.currentL1), 'qos':0, 'retain':False},
		{'topic':prefix+"currentL2", 'payload':str(meterdata.currentL2), 'qos':0, 'retain':False},
		{'topic':prefix+"currentL3", 'payload':str(meterdata.currentL3), 'qos':0, 'retain':False},
		{'topic':prefix+"powerFactor", 'payload':str(meterdata.powerFactor), 'qos':0, 'retain':False},
		{'topic':prefix+"timestamp", 'payload':meterdata.timestamp, 'qos':0, 'retain':False},
		{'topic':prefix+"lxTimestamp", 'payload':str(meterdata.lxTimestamp), 'qos':0, 'retain':False},
		{'topic':prefix+"meterNumber", 'payload':meterdata.meterNumber, 'qos':0, 'retain':False},
		# all meter values as one JSON object (same format as via HTTP and UDP)
		{'topic':prefix+"data", 'payload':meterdata.to_json(), 'qos':0, 'retain':False}
	]
	
	# announce the sensors to Home Assistant (retained, so Home Assistant gets them after a restart too).
	# Repeated from time to time, in case the broker lost them; Home Assistant ignores unchanged announcements.
	now = time.monotonic()
	announce = config.MBUSPICO_HA_MQTT_DISCOVERY and (_DISCOVERY_PUBLISHED_AT is None or now - _DISCOVERY_PUBLISHED_AT >= _HA_DISCOVERY_INTERVAL_S)
	if announce:
		msgs = _ha_discovery_messages(meterdata, prefix, config) + msgs

	try:
		# publish in a worker thread: MBusPico keeps reading the meter and serving HTTP and UDP meanwhile
		await asyncio.get_running_loop().run_in_executor(None, _publish, msgs, cid, _BROKER)
	except Exception as e:
		_log_publish_failure(e)
		_look_up_broker_again()
		return
	if _PUBLISH_FAILURE_LOGGED_AT is not None:
		print("MQTT: publishing meter data works again")
		_PUBLISH_FAILURE_LOGGED_AT = None

	if announce:
		if _DISCOVERY_PUBLISHED_AT is None:
			print("MQTT: published Home Assistant discovery")
		_DISCOVERY_PUBLISHED_AT = now

