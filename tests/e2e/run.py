"""End-to-end failover test with two Home Assistants, two Matter servers, a broker and a simulated Matter light.

Runs on a developer machine and drives everything on a throwaway Docker host over SSH (default `cachy`, which needs passwordless sudo):

    uv run --no-project --with aiohttp --with aiomqtt tests/e2e/run.py [--fast] [--esphome] [--homekit]

The containers come from compose.yml. This script reaches them through SSH port forwards, and the standby's notifications come back through a reverse forward to a stub here. Everything it creates on the host is removed at the end, also after a failure or Ctrl-C; images stay.

--fast installs the integration with shortened timing constants. --esphome adds three ESPHome devices on ESPHome's host platform, two of which must not be shared. --homekit adds two simulated HomeKit accessories, a thermostat and a bridge. --screenshots DIR also operates the standby's page in a phone-sized Chromium (add `--with playwright`). --logs DIR keeps the container logs.
"""

import argparse
import asyncio
import base64
import contextlib
import io
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiohttp
import aiomqtt
from aiohttp import web

ROOT = Path(__file__).resolve().parents[2]
INTEGRATION = ROOT / "custom_components" / "lifeboat"
PREFIX = "lifeboat-e2e"
ANSI = re.compile(r"\x1b\[[0-9;]*m")
# Relative to the login directory on the test host.
WORK = PREFIX

PRIMARY_PORT, STANDBY_PORT, MATTER_PRIMARY_PORT, MATTER_STANDBY_PORT, MQTT_PORT = 8123, 8124, 5580, 5581, 1883
LIGHT_PORT, NOTIFY_PORT = 5540, 8199
# Not 6054, where Home Assistant listens for devices that connect by themselves.
ESPHOME_PORTS = {"switch": 6053, "serial": 6056, "open": 6055}
# As in accessories.py. The names are those they have on the network, which end with a part of the accessory's ID.
ACCESSORY_PORTS = (51826, 51827)
SETUP_CODES = {"E2E thermostat 000001": "163-29-457", "E2E bridge 000002": "728-41-936"}

ESPHOME_DEVICE = """\
esphome:
  name: e2e-{kind}
  friendly_name: E2E {kind}

host:
  mac_address: "02:00:00:00:e2:{number:02d}"

logger:
  level: DEBUG

api:
  port: {port}
  # A device nobody has connected to for 15 minutes restarts, which on the host platform ends the program, and a full run gets there later than that.
  reboot_timeout: 0s
{encryption}
switch:
  - platform: template
    name: Relay
    optimistic: true
    on_turn_on:
      - logger.log: "relay is now ON"
    on_turn_off:
      - logger.log: "relay is now OFF"
"""
ENCRYPTION = """\
  encryption:
    key: "{key}"
"""
# Any port would do: it only has to be there for the device to offer it.
SERIAL_PROXY = """
uart:
  id: port
  port: /dev/null
  baud_rate: 115200

serial_proxy:
  - uart_id: port
    name: port one
    port_type: ttl
"""

# What --fast replaces in the installed const.py, in seconds. The grace periods still have to outlast a restart of Home Assistant.
FAST = {
    "HEARTBEAT_INTERVAL": 5,
    "DOWN_AFTER": 30,
    "GRACE_AFTER_GOODBYE": 150,
    "STARTUP_GRACE": 90,
    "LINK_BROKEN_AFTER": 240,
    "EVALUATE_INTERVAL": 5,
    "RECONNECT_MAX": 10,
    "CHANGE_DELAY": 5,
    "RETRY_AFTER": 60,
    "MISSING_RETRY": 10,
    "NOTIFY_RETRY": 10,
    "SAFETY_CLEAR_AFTER": 10,
    # For the tests behind the coverage sensor: the daily one, the later retries of a failed one, and the wait until a loss is reported.
    "RUN_INTERVAL": 60,
    "TEST_FAILED_RETRY": 90,
    "LOSS_REPORTED_AFTER": 150,
    "ALERT_REPORTED_AFTER": 90,
}

CONFIGURATION = """\
default_config:

homeassistant:
  name: {name}

http:
  server_host: 127.0.0.1
  server_port: {port}

logger:
  default: warning
  logs:
    custom_components.lifeboat: debug
    # Logs each message received, which is how a goodbye can be told to have arrived.
    homeassistant.components.websocket_api.http.connection: debug
"""

NOTIFY = """
notify:
  - platform: rest
    name: e2e
    method: POST_JSON
    resource: http://127.0.0.1:{port}/notify
    title_param_name: title
    data_template:
      # As text, because each value here is a template of its own.
      data: "{{{{ data | to_json }}}}"
"""

# What the test calls things on the primary; the standby has to end up with the same.
LIGHT = {"entity_id": "light.porch_lamp", "name": "Porch lamp", "area": "Porch"}
LOCK = {"entity_id": "lock.side_entrance", "name": "Side door", "area": "Hallway"}
BUTTON = {"entity_id": "button.feed_the_cat", "name": "Cat feeder", "area": "Kitchen"}
LEAK = {"entity_id": "binary_sensor.sink_water", "name": "Sink water", "area": "Kitchen"}
RELAY = {"entity_id": "switch.garage_relay", "name": "Garage relay", "area": "Garage"}
SERIAL = {"entity_id": "switch.cellar_serial", "name": "Cellar serial", "area": "Cellar"}
KEYLESS = {"entity_id": "switch.attic_fan", "name": "Attic fan", "area": "Attic"}
HEATING = {"entity_id": "climate.hall_heating", "name": "Hall thermostat", "area": "Hallway"}
BACK_DOOR = {"entity_id": "lock.back_entrance", "name": "Back door", "area": "Hallway"}
CELLAR = {"entity_id": "binary_sensor.cellar_floor", "name": "Cellar floor", "area": "Cellar"}
# What stands for the door and the cellar in the coverage. Nobody gives it another name.
BRIDGE = {"name": "E2E bridge"}
# By name, how the coverage sensor on the primary has to say each was tested.
EVIDENCE = {LIGHT["name"]: "live", LOCK["name"]: "mirrored", BUTTON["name"]: "mirrored", LEAK["name"]: "mirrored", RELAY["name"]: "live", HEATING["name"]: "live", BRIDGE["name"]: "live"}
NO_ANSWER = "The standby got no answer from the device"
REPLACED = "The standby was replaced: confirm it in Repairs"
REFUSED = {
    SERIAL["name"]: "Serial adapter: a second connection could take it away from this server",
    KEYLESS["name"]: "Give the device an encryption key in ESPHome: without one, the standby could set its own and lock this server out",
}

MQTT_DEVICES = {
    "lock": {
        "name": None,
        "command_topic": "e2e/lock/set",
        "state_topic": "e2e/lock/state",
        "payload_lock": "LOCK",
        "payload_unlock": "UNLOCK",
        "state_locked": "LOCKED",
        "state_unlocked": "UNLOCKED",
    },
    "button": {"name": None, "command_topic": "e2e/button/set", "payload_press": "PRESS"},
    "binary_sensor": {"name": None, "state_topic": "e2e/leak/state", "device_class": "moisture"},
}

# What every alert has in its data, and what those about a danger have in addition.
OPENS_PAGE = {"url": "/lifeboat", "clickAction": "/lifeboat"}
URGENT = {**OPENS_PAGE, "priority": "high", "channel": "Lifeboat safety", "importance": "high", "push": {"interruption-level": "time-sensitive"}}
WET, DRY = f"Water detected: {LEAK['name']}", f"No more water: {LEAK['name']}"
CELLAR_WET, CELLAR_DRY = f"Water detected: {CELLAR['name']}", f"No more water: {CELLAR['name']}"


class Abort(Exception):
    """A step failed that everything after it depends on."""


failures: list[str] = []
started = time.monotonic()


def log(text: str) -> None:
    # A Ctrl-C also ends a `tee` on the other side of the pipe, and a lost line must not cost the cleanup.
    with contextlib.suppress(OSError):
        print(f"{datetime.now():%H:%M:%S} +{time.monotonic() - started:6.0f}s  {text}", flush=True)


def check(condition: object, what: str, detail: object = "") -> bool:
    """Note whether something holds, and go on either way."""
    log(f"{'PASS' if condition else 'FAIL'}  {what}" + ("" if condition or detail == "" else f": {detail}"))
    if not condition:
        failures.append(what)
    return bool(condition)


def require(condition: object, what: str, detail: object = "") -> None:
    if not check(condition, what, detail):
        raise Abort(what)


async def until(probe, limit: float, interval: float = 2):
    """The first true result of the probe within the limit, else None. An error counts as not yet."""
    end = time.monotonic() + limit
    while True:
        with contextlib.suppress(aiohttp.ClientError, OSError, KeyError, StopIteration, RuntimeError):
            if result := await probe():
                return result
        if time.monotonic() > end:
            return None
        await asyncio.sleep(interval)


# The test host.


class Host:
    def __init__(self, name: str) -> None:
        self.name = name

    def run(self, command: str, *, data: bytes | None = None, ok: bool = True, timeout: float = 900, shielded: bool = False) -> str:
        done = subprocess.run(["ssh", "-o", "BatchMode=yes", self.name, command], input=data, capture_output=True, timeout=timeout, start_new_session=shielded)
        if ok and done.returncode:
            raise Abort(f"`{command}` on {self.name} failed: {done.stderr.decode(errors='replace')[-2000:]}")
        return done.stdout.decode(errors="replace")

    async def arun(self, command: str, **kwargs) -> str:
        return await asyncio.to_thread(self.run, command, **kwargs)

    def script(self, script: str, **kwargs) -> str:
        """Run a POSIX shell script, whatever the login shell on the host is."""
        return self.run("sh -s", data=script.encode(), **kwargs)

    def leftovers(self) -> list[str]:
        """The containers, volumes, networks and directory of a run that exist on the host."""
        # Fails, and does not find nothing, if Docker cannot be asked.
        return self.script(
            f"""containers=$(docker ps -a --format '{{{{.Names}}}}') || exit 1
volumes=$(docker volume ls -q) || exit 1
networks=$(docker network ls --format '{{{{.Name}}}}') || exit 1
printf '%s\\n' "$containers" "$volumes" "$networks" | grep '^{PREFIX}'
ls -d {WORK} 2>/dev/null
true""",
            shielded=True,
        ).split()

    def preflight(self, more_ports: tuple[int, ...] = ()) -> None:
        """Fail before anything is created if the host is not free."""
        if left := self.leftovers():
            raise Abort(f"{self.name} already has {', '.join(left)}: another run is going on, or one was killed. Remove them, or start with --clean.")
        listening = self.run("ss -Htuln")
        wanted = (PRIMARY_PORT, STANDBY_PORT, MATTER_PRIMARY_PORT, MATTER_STANDBY_PORT, MQTT_PORT, LIGHT_PORT, NOTIFY_PORT, *more_ports)
        taken = sorted({port for port in wanted for line in listening.splitlines() if line.split()[4].endswith(f":{port}")})
        if taken:
            raise Abort(f"Ports {', '.join(map(str, taken))} are already in use on {self.name}")

    def claim(self) -> None:
        """Create the work directory. Of two runs started together only one can, and only that one may clean up."""
        self.run(f"mkdir -m 700 {WORK}", shielded=True)

    async def compose_up(self) -> None:
        # Interrupting this script does not stop the command on the host, so it leaves its process group for clean() to kill, and removes it when done, since the number can then be given to something else. The order matters: clean() writes `stop` and then reads the group, so a start that it misses sees `stop`.
        await self.arun(f"cd {WORK} && setsid -w sh -c 'echo $$ > up.pid && [ ! -e stop ] && docker compose up -d; status=$?; rm -f up.pid; exit $status'", timeout=1800)

    def clean(self) -> list[str]:
        """Remove everything a run creates, and return what is still there. A second Ctrl-C does not reach these commands."""
        self.script(
            f"""if [ -d {WORK} ]; then
    touch {WORK}/stop
    if [ -s {WORK}/up.pid ]; then
        group=$(cat {WORK}/up.pid)
        kill -TERM -$group 2>/dev/null
        for _ in $(seq 100); do kill -0 -$group 2>/dev/null || break; sleep 0.1; done
        kill -KILL -$group 2>/dev/null
    fi
fi
if [ -f {WORK}/compose.yml ]; then (cd {WORK} && docker compose down -v -t 20 --remove-orphans); fi
# In case the compose file never arrived or compose failed.
docker ps -aq --filter name=^{PREFIX} | xargs -r docker rm -f -v
docker volume ls -q --filter name=^{PREFIX} | xargs -r docker volume rm
docker network ls -q --filter name=^{PREFIX} | xargs -r docker network rm
sudo rm -rf {WORK}""",
            ok=False,
            shielded=True,
        )
        return self.leftovers()

    def upload(self, directory: Path) -> None:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            archive.add(directory, arcname=".")
        self.run(f"tar -xz -C {WORK}", data=buffer.getvalue())

    async def logs(self, service: str, since: str | None = None) -> str:
        option = f"--since {shlex.quote(since)} " if since else ""
        return await self.arun(f"docker logs {option}{PREFIX}-{service} 2>&1")

    async def now(self) -> str:
        return (await self.arun("date -u +%Y-%m-%dT%H:%M:%SZ")).strip()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Tunnel:
    """Local ports for the loopback services on the host, and the host's way back to the notification stub."""

    def __init__(self, host: Host, stub_port: int) -> None:
        self.ports = {port: free_port() for port in (PRIMARY_PORT, STANDBY_PORT, MATTER_PRIMARY_PORT, MATTER_STANDBY_PORT, MQTT_PORT)}
        forwards = [f"-L127.0.0.1:{local}:127.0.0.1:{remote}" for remote, local in self.ports.items()]
        forwards.append(f"-R127.0.0.1:{NOTIFY_PORT}:127.0.0.1:{stub_port}")
        options = ["-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15", "-o", "ControlMaster=no", "-o", "ControlPath=none"]
        self.process = subprocess.Popen(["ssh", "-N", *options, *forwards, host.name], stderr=subprocess.DEVNULL, start_new_session=True)

    def url(self, port: int) -> str:
        return f"http://127.0.0.1:{self.ports[port]}"

    def close(self) -> None:
        self.process.terminate()
        self.process.wait(10)


# The notification stub.


class Notifications:
    def __init__(self) -> None:
        self.received: list[dict] = []

    async def start(self) -> int:
        app = web.Application()
        app.router.add_post("/notify", self._post)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        port = free_port()
        await web.TCPSite(self.runner, "127.0.0.1", port).start()
        return port

    async def _post(self, request: web.Request) -> web.Response:
        body = await request.json()
        entry = {
            "time": time.monotonic(),
            "at": f"{datetime.now():%H:%M:%S}",
            "utc": datetime.now(UTC).isoformat(),
            "title": body.pop("title", None),
            "message": body.pop("message", None),
            "data": json.loads(body["data"]),
        }
        self.received.append(entry)
        log(f"NOTIFICATION {entry['title']!r}: {entry['message']!r} {entry['data']}")
        return web.Response()

    def titles(self, since: int = 0) -> list[str]:
        return [entry["title"] for entry in self.received[since:]]

    def find(self, title: str, since: int = 0) -> dict | None:
        return next((entry for entry in self.received[since:] if entry["title"] == title), None)


# The MQTT devices.


class Devices:
    """A lock, a button and a leak sensor that exist only in MQTT discovery."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.commands: list[tuple[str, str]] = []
        self.leak = "OFF"
        self._ready = asyncio.Event()
        self.task: asyncio.Task | None = None

    async def start(self) -> None:
        self.task = asyncio.create_task(self._run())
        await asyncio.wait_for(self._ready.wait(), 60)

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task

    async def _run(self) -> None:
        while True:
            try:
                async with aiomqtt.Client("127.0.0.1", self.port) as client:
                    await client.subscribe("e2e/+/set")
                    for domain, config in MQTT_DEVICES.items():
                        identifier = f"e2e_{domain}"
                        payload = {**config, "unique_id": identifier, "device": {"identifiers": [identifier], "name": f"E2E {domain}"}}
                        await client.publish(f"homeassistant/{domain}/{identifier}/config", json.dumps(payload), qos=1, retain=True)
                    if not self.commands:
                        await client.publish("e2e/lock/state", "LOCKED", qos=1, retain=True)
                    await client.publish("e2e/leak/state", self.leak, qos=1, retain=True)
                    self._ready.set()
                    async for message in client.messages:
                        topic, payload = str(message.topic), message.payload.decode()
                        self.commands.append((topic, payload))
                        log(f"MQTT command {topic} {payload}")
                        if topic == "e2e/lock/set":
                            if state := {"LOCK": "LOCKED", "UNLOCK": "UNLOCKED"}.get(payload):
                                await client.publish("e2e/lock/state", state, qos=1, retain=True)
                            else:
                                check(False, "the lock is sent only LOCK or UNLOCK", payload)
            except aiomqtt.MqttError:
                await asyncio.sleep(2)

    async def turn_leak(self, state: str) -> None:
        """Make the leak sensor wet, which is ON, or dry."""
        self.leak = state
        async with aiomqtt.Client("127.0.0.1", self.port) as client:
            await client.publish("e2e/leak/state", state, qos=1, retain=True)

    def presses(self) -> int:
        return self.commands.count(("e2e/button/set", "PRESS"))


# Home Assistant.


class HomeAssistant:
    def __init__(self, session: aiohttp.ClientSession, label: str, url: str) -> None:
        self.session, self.label, self.url = session, label, url
        self.username, self.password = "e2e", secrets.token_urlsafe(24)
        self.token = ""

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    async def onboard(self) -> None:
        async def reachable():
            async with self.session.get(f"{self.url}/api/onboarding") as response:
                return response.status == 200

        require(await until(reachable, 600, 5), f"{self.label}: Home Assistant starts")
        client_id = f"{self.url}/"
        user = {"client_id": client_id, "name": "e2e", "username": self.username, "password": self.password, "language": "en"}
        async with self.session.post(f"{self.url}/api/onboarding/users", json=user) as response:
            code = (await response.json())["auth_code"]
        async with self.session.post(f"{self.url}/auth/token", data={"grant_type": "authorization_code", "code": code, "client_id": client_id}) as response:
            self.token = (await response.json())["access_token"]
        for step, body in (("core_config", {}), ("analytics", {}), ("integration", {"client_id": client_id, "redirect_uri": client_id})):
            async with self.session.post(f"{self.url}/api/onboarding/{step}", headers=self._headers, json=body) as response:
                response.raise_for_status()
        # Only now: the last onboarding step refuses a long-lived token.
        self.token = await self.ws("auth/long_lived_access_token", client_name="e2e", lifespan=7)
        # The http settings in YAML are only on trial, and Home Assistant would restart without them after 5 minutes.
        await self.ws("http/config/promote")

    async def ws(self, command: str, /, timeout: float = 60, **fields):
        """One WebSocket command on a connection of its own, so that restarts do not matter."""
        async with self.session.ws_connect(f"{self.url}/api/websocket", max_msg_size=0) as socket_:
            await socket_.receive_json()
            await socket_.send_json({"type": "auth", "access_token": self.token})
            if (await socket_.receive_json())["type"] != "auth_ok":
                raise RuntimeError(f"{self.label}: not authenticated")
            await socket_.send_json({"id": 1, "type": command, **fields})
            async with asyncio.timeout(timeout):
                while (message := await socket_.receive_json()).get("id") != 1 or message["type"] != "result":
                    pass
        if not message["success"]:
            raise RuntimeError(f"{self.label}: {command}: {message['error']}")
        return message["result"]

    async def flow(self, handler: str, *steps: dict) -> dict:
        """Run a config flow, giving one input to each step."""
        url = f"{self.url}/api/config/config_entries/flow"
        async with self.session.post(url, headers=self._headers, json={"handler": handler}) as response:
            result = await response.json()
        # From 2027.1 on, MQTT first asks how to connect.
        if handler == "mqtt" and result["type"] == "menu":
            steps = ({"next_step_id": "broker"}, *steps)
        for data in steps:
            async with self.session.post(f"{url}/{result['flow_id']}", headers=self._headers, json=data) as response:
                result = await response.json()
        require(result.get("type") == "create_entry", f"{self.label}: {handler} is set up", {key: result.get(key) for key in ("type", "step_id", "errors", "reason", "message")})
        return result

    async def offers(self, handler: str, name: str) -> bool:
        """Whether the dialog that adds an integration lists this among what it has found on the network."""
        url = f"{self.url}/api/config/config_entries/flow"
        async with self.session.post(url, headers=self._headers, json={"handler": handler}) as response:
            result = await response.json()
        if result["type"] != "form":
            return False
        async with self.session.delete(f"{url}/{result['flow_id']}", headers=self._headers) as response:
            response.raise_for_status()
        return name in json.dumps(result["data_schema"])

    async def state(self, entity_id: str) -> dict | None:
        async with self.session.get(f"{self.url}/api/states/{entity_id}", headers=self._headers) as response:
            return await response.json() if response.status == 200 else None

    async def state_is(self, entity_id: str, wanted: str, limit: float = 30) -> bool:
        async def probe():
            return (state := await self.state(entity_id)) and state["state"] == wanted

        return bool(await until(probe, limit, 1))

    async def call(self, action: str, entity_id: str, **fields) -> None:
        domain, service = action.split(".")
        async with self.session.post(f"{self.url}/api/services/{domain}/{service}", headers=self._headers, json={"entity_id": entity_id, **fields}) as response:
            if response.status != 200:
                log(f"{self.label}: {action} {entity_id} answered {response.status}: {await response.text()}")

    async def issue(self, issue_id: str) -> dict | None:
        """A repair issue of Lifeboat's, if it is there."""
        issues = (await self.ws("repairs/list_issues"))["issues"]
        return next((found for found in issues if (found["domain"], found["issue_id"]) == ("lifeboat", issue_id)), None)

    async def confirm(self, issue_id: str) -> None:
        """Answer the question in a repair issue of Lifeboat's with yes."""
        url = f"{self.url}/api/repairs/issues/fix"
        async with self.session.post(url, headers=self._headers, json={"handler": "lifeboat", "issue_id": issue_id}) as response:
            result = await response.json()
        async with self.session.post(f"{url}/{result['flow_id']}", headers=self._headers, json={}) as response:
            result = await response.json()
        require(result.get("type") == "create_entry", f"{self.label}: {issue_id} is confirmed", {key: result.get(key) for key in ("type", "step_id", "errors", "reason", "message")})

    async def registries(self) -> tuple[list, dict, dict]:
        entities = await self.ws("config/entity_registry/list")
        devices = {device["id"]: device for device in await self.ws("config/device_registry/list")}
        areas = {area["area_id"]: area["name"] for area in await self.ws("config/area_registry/list")}
        return entities, devices, areas

    async def described(self, platform: str, domain: str) -> dict | None:
        """How this instance names the one entity of that platform and domain, and its device."""
        entities, devices, areas = await self.registries()
        found = [entry for entry in entities if entry["platform"] == platform and entry["entity_id"].startswith(f"{domain}.")]
        if len(found) != 1:
            return None
        entry = found[0]
        device = devices[entry["device_id"]]
        return {"entity_id": entry["entity_id"], "name": device["name_by_user"] or device["name"], "area": areas.get(entry["area_id"] or device["area_id"]), "device_id": device["id"]}

    async def page(self) -> str:
        return json.dumps(await self.ws("lovelace/config", url_path="lifeboat"))

    async def add_label(self, device_id: str, labels: list[str]) -> None:
        await self.ws("config/device_registry/update", device_id=device_id, labels=labels)


async def name_on_primary(primary: HomeAssistant, platform: str, domain: str, wanted: dict, current: str = "") -> str:
    """Give a device of that platform and domain a name, an area and an entity ID of the user's own. current tells several apart."""

    async def find():
        entities, _, _ = await primary.registries()
        return next((entry for entry in entities if entry["platform"] == platform and entry["entity_id"].startswith(f"{domain}.{current}")), None)

    entry = await until(find, 90)
    require(entry, f"primary has the {platform} {domain}")
    areas = {area["name"]: area["area_id"] for area in await primary.ws("config/area_registry/list")}
    area_id = areas.get(wanted["area"]) or (await primary.ws("config/area_registry/create", name=wanted["area"]))["area_id"]
    await primary.ws("config/device_registry/update", device_id=entry["device_id"], name_by_user=wanted["name"], area_id=area_id)
    await primary.ws("config/entity_registry/update", entity_id=entry["entity_id"], new_entity_id=wanted["entity_id"])
    return entry["device_id"]


async def mirrored(standby: HomeAssistant, platform: str, domain: str, wanted: dict, limit: float) -> bool:
    last = None

    async def probe():
        nonlocal last
        last = await standby.described(platform, domain)
        return last and all(last[key] == value for key, value in wanted.items())

    found = await until(probe, limit, 3)
    return check(found, f"standby has {wanted['entity_id']} with the primary's ID, name and area within {limit:.0f} s", last)


async def fabrics(primary: HomeAssistant, device_id: str) -> list[str]:
    diagnostics = await primary.ws("matter/node_diagnostics", device_id=device_id)
    return sorted(fabric["fabric_label"] or "" for fabric in diagnostics["active_fabrics"])


async def coverage(primary: HomeAssistant, devices: list[dict], limit: float, when: str, refused: tuple[dict, ...] = ()) -> None:
    """Require the sensor on the primary to count exactly these devices: the first covered, each by its own kind of evidence, the refused not covered, with the reason."""
    wanted = {device["name"]: EVIDENCE[device["name"]] for device in devices}
    reasons = {device["name"]: REFUSED[device["name"]] for device in refused}
    last = None

    async def probe():
        nonlocal last
        if (last := await primary.state("sensor.lifeboat_coverage")) is None:
            return False
        attributes = last["attributes"]
        found = {device["name"]: device["evidence"] for device in attributes["devices"] if device["covered"]}
        others = {device["name"]: device["reason"] for device in attributes["devices"] if not device["covered"]}
        return (last["state"], attributes["total"], found, others) == (str(len(wanted)), len(wanted) + len(reasons), wanted, reasons)

    what = f"coverage {when}: {len(wanted)} of {len(wanted) + len(reasons)}, {wanted}" + (f", refused {reasons}" if reasons else "")
    require(await until(probe, max(limit, 1), 3), what, last)


async def lose_the_light(host: Host, primary: HomeAssistant, standby: HomeAssistant, light_id: str) -> None:
    """The light stops answering while both servers run. Only a test that really asks the device can notice."""
    entry: dict = {}

    async def light_entry():
        if (state := await primary.state("sensor.lifeboat_coverage")) is None:
            return None
        entry.update(next(device for device in state["attributes"]["devices"] if device["name"] == LIGHT["name"]), count=state["state"], total=state["attributes"]["total"])
        return entry

    async def lost():
        return (found := await light_entry()) is not None and not found["covered"]

    async def reported():
        return f"coverage_lost_{light_id}" in [issue["issue_id"] for issue in (await primary.ws("repairs/list_issues"))["issues"]]

    since = await host.now()
    # Paused, and not stopped: it says no goodbye, so the Matter server goes on thinking that all is well.
    await host.arun(f"docker pause {PREFIX}-light")
    paused = time.monotonic()
    try:
        found = await until(lost, 240, 2)
        here = await standby.state(LIGHT["entity_id"])
        require(found, "the sensor drops the light that no longer answers", entry)
        log(f"      after {time.monotonic() - paused:.0f} s: {entry['reason']!r}; the standby's own light entity reads {here['state']!r}")
        # Any other reason could come from what the standby remembers, with the read itself still answered from a cache.
        require(entry["reason"] == NO_ANSWER, "because the standby's read got no answer", entry["reason"])
        check(here["state"] != "unavailable", "while the standby's light entity does not yet show anything wrong", here["state"])
        check((entry["count"], entry["total"], entry["evidence"]) == ("3", 4, "live"), "coverage reads 3 of 4, from a live test", entry)
        sent = ANSI.sub("", await host.logs("ha-standby", since))
        check(re.search(rf'Sending .*"ok":false,"evidence":"live","reason":"{NO_ANSWER}"', sent), "the standby's own test of the light failed for that reason")
        check(await until(reported, 240, 5), "and the loss is reported as a repair issue")
    finally:
        await host.arun(f"docker unpause {PREFIX}-light")
    back = time.monotonic()
    await coverage(primary, [LIGHT, LOCK, BUTTON, LEAK], 300, "with the light back")
    log(f"      after {time.monotonic() - back:.0f} s")

    async def cleared():
        return not await reported()

    check(await until(cleared, 30), "and the repair issue is gone")


# ESPHome.


async def esphome_devices(host: Host, primary: HomeAssistant, standby: HomeAssistant, notifications: Notifications, key: str, page) -> None:
    """A device the standby connects to with an entry of its own, and two it must leave alone."""

    async def entries(instance: HomeAssistant) -> list[dict]:
        return await instance.ws("config_entries/get", domain="esphome")

    async def running(kind: str):
        return "setup() finished successfully" in await host.logs(f"esphome-{kind}")

    async def device_says(state: str) -> int:
        return (await host.logs("esphome-switch")).count(f"relay is now {state}")

    async def operate(instance: HomeAssistant, wanted: str) -> None:
        before = await device_says(wanted.upper())
        await instance.call(f"switch.turn_{wanted}", RELAY["entity_id"])

        async def reached():
            return await device_says(wanted.upper()) > before

        check(await until(reached, 30), f"{instance.label} turns the relay {wanted}, says the device's log")

    log("--- ESPHome: adding the devices to the primary")
    ids = {}
    for kind, port in ESPHOME_PORTS.items():
        require(await until(lambda kind=kind: running(kind), 900, 5), f"the ESPHome {kind} device is compiled and running")
        steps = [{"host": "127.0.0.1", "port": port}] + ([] if kind == "open" else [{"noise_psk": key}])
        await primary.flow("esphome", *steps)
    for kind, wanted in (("switch", RELAY), ("serial", SERIAL), ("open", KEYLESS)):
        ids[kind] = await name_on_primary(primary, "esphome", "switch", wanted, current=f"e2e_{kind}")
    (mine,) = [entry for entry in await entries(primary) if entry["title"] == "E2E switch"]
    check(await entries(standby) == [], "the standby has no ESPHome entry yet", await entries(standby))

    log("--- ESPHome: labeling all three")
    for device_id in ids.values():
        await primary.add_label(device_id, ["critical"])
    require(await mirrored(standby, "esphome", "switch", RELAY, 180), "the relay reached the standby")
    await coverage(primary, [LOCK, BUTTON, LEAK, RELAY], 180, "with the ESPHome devices labeled", refused=(SERIAL, KEYLESS))
    found = await entries(standby)
    check([(entry["title"], entry["state"]) for entry in found] == [("E2E switch", "loaded")], "the standby has its own entry for the relay, and none for the others", found)

    async def shown():
        return RELAY["entity_id"] in await standby.page()

    check(await until(shown, 60), "the standby's page lists the relay")
    if page:
        await page.shot("esphome")

    for instance, other, wanted in ((standby, primary, "on"), (primary, standby, "off")):
        await operate(instance, wanted)
        check(await other.state_is(RELAY["entity_id"], wanted), f"{other.label} sees the relay {wanted}")

    log("--- ESPHome: killing the primary")
    count = len(notifications.received)
    await host.arun(f"docker kill {PREFIX}-ha-primary")

    async def told(title: str):
        return title in notifications.titles(count)

    check(await until(lambda: told("Home is down"), 400), "the 'down' alert arrives", notifications.titles(count))
    await operate(standby, "on")
    await operate(standby, "off")
    await host.arun(f"docker start {PREFIX}-ha-primary")
    check(await until(lambda: told("Home is back"), 400), "and the 'back' message", notifications.titles(count))
    check(await primary.state_is(RELAY["entity_id"], "off", 180), "primary has the relay again")

    log("--- ESPHome: taking the labels off")
    for device_id in ids.values():
        await primary.add_label(device_id, [])

    async def released():
        entities, _, _ = await standby.registries()
        return await entries(standby) == [] and not any(entry["platform"] == "esphome" for entry in entities)

    check(await until(released, 300, 5), "the standby's entry and entities are gone", await entries(standby))
    await coverage(primary, [LOCK, BUTTON, LEAK], 180, "after unlabeling the ESPHome devices")
    # A new connection, which the device only accepts with the key it had.
    async with primary.session.post(f"{primary.url}/api/config/config_entries/entry/{mine['entry_id']}/reload", headers=primary._headers) as response:
        check(response.status == 200, "the primary reloads its own entry", response.status)

    async def connected():
        state = await primary.state(RELAY["entity_id"])
        return state and state["state"] in ("on", "off")

    check(await until(connected, 90), "and connects with the same key")
    await operate(primary, "on")
    await operate(primary, "off")

    for service in ("ha-primary", "ha-standby", "esphome-switch", "esphome-serial"):
        check(key not in await host.logs(service), f"the key is not in the log of {service}")


# HomeKit.

# What the primary logs, once for each, when it cannot remove the standby's key because the accessory is off.
OFF_WHEN_RELEASED = tuple(f"{device['name']}: This server is not connected to the accessory" for device in (HEATING, BRIDGE))


async def homekit_accessories(args: argparse.Namespace, host: Host, primary: HomeAssistant, standby: HomeAssistant, notifications: Notifications, page) -> None:
    """Accessories to which the primary adds a key of the standby's: a thermostat, and a bridge with a lock and a leak sensor."""
    retry_after = FAST["RETRY_AFTER"] if args.fast else 600
    alone, shared = "1 admin", "1 admin, 1 regular"

    async def entries(instance: HomeAssistant) -> list[tuple[str, str, str]]:
        return sorted((entry["title"], entry["source"], entry["state"]) for entry in await instance.ws("config_entries/get", domain="homekit_controller"))

    async def controllers() -> tuple[list[str], list[str]]:
        """Who the controllers of the thermostat and of the bridge were, from the start until now."""
        logs = await host.logs("accessories")
        return re.findall(r"E2E thermostat: controllers: (.+)", logs), re.findall(r"E2E bridge: controllers: (.+)", logs)

    async def controllers_become(wanted: str, limit: float, what: str) -> bool:
        async def probe():
            return all(known and known[-1] == wanted for known in await controllers())

        return check(await until(probe, limit), f"{what}: {wanted}", await controllers())

    async def controllers_since(before: list[int]) -> list[list[str]]:
        """Who they have been since there were that many lines about each accessory."""
        return [known[length:] for known, length in zip(await controllers(), before, strict=True)]

    async def identity() -> dict[str, str]:
        """What accessories know the standby by, with the private key, which must not be anywhere else."""
        return json.loads(await host.arun(f"sudo cat {WORK}/standby/.storage/lifeboat.homekit"))["data"]

    async def sees(instance: HomeAssistant, temperature: float, state: str, limit: float = 30) -> None:
        found = None

        async def probe():
            nonlocal found
            heating, door = await instance.state(HEATING["entity_id"]), await instance.state(BACK_DOOR["entity_id"])
            found = heating and heating["attributes"].get("temperature"), door and door["state"]
            return found == (temperature, state)

        check(await until(probe, limit, 1), f"{instance.label} sees the thermostat at {temperature} and the door {state}", found)

    async def operate(instance: HomeAssistant, temperature: float, state: str, *others: HomeAssistant) -> None:
        """Operate both accessories from one server. They have to say so themselves, and the others have to see it."""
        wanted = [f"E2E thermostat: target temperature is now {temperature}", f"E2E side door: lock is now {state.replace('lock', 'secur')}"]
        logs = await host.logs("accessories")
        before = [logs.count(text) for text in wanted]
        await instance.call("climate.set_temperature", HEATING["entity_id"], temperature=temperature)
        await instance.call(f"lock.{state.removesuffix('ed')}", BACK_DOOR["entity_id"])
        after = before

        async def reached():
            nonlocal after
            logs = await host.logs("accessories")
            after = [logs.count(text) for text in wanted]
            return all(now > then for now, then in zip(after, before, strict=True))

        check(await until(reached, 30), f"{instance.label} sets the thermostat to {temperature} and has the door {state}, say the accessories", (before, after))
        for server in (instance, *others):
            await sees(server, temperature, state)

    async def label(labels: list[str]) -> None:
        for device_id in (heating_id, door_id):
            await primary.add_label(device_id, labels)

    async def label_cellar(labels: list[str]) -> None:
        await primary.ws("config/entity_registry/update", entity_id=CELLAR["entity_id"], labels=labels)

    log("--- HomeKit: pairing the accessories with the primary")

    async def running():
        return all(await controllers())

    require(await until(running, 300, 5), "the accessories are running")
    check(await controllers() == (["none"], ["none"]), "nobody is paired with them", await controllers())
    for name, code in SETUP_CODES.items():
        require(await until(lambda name=name: primary.offers("homekit_controller", name), 120, 3), f"primary finds {name} on the network")
        await primary.flow("homekit_controller", {"device": name}, {"pairing_code": code})
    await controllers_become(alone, 30, "each accessory has the primary as its controller")
    heating_id = await name_on_primary(primary, "homekit_controller", "climate", HEATING)
    door_id = await name_on_primary(primary, "homekit_controller", "lock", BACK_DOOR)
    await name_on_primary(primary, "homekit_controller", "binary_sensor", CELLAR)
    await operate(primary, 20.5, "unlocked")
    check(await entries(standby) == [], "the standby has no HomeKit entry yet", await entries(standby))

    log("--- HomeKit: labeling the thermostat and the door")
    labeled = time.monotonic()
    await label(["critical"])
    require(await mirrored(standby, "homekit_controller", "climate", HEATING, 180), "the thermostat reached the standby")
    require(await mirrored(standby, "homekit_controller", "lock", BACK_DOOR, 60), "and so did the door")
    log(f"      after {time.monotonic() - labeled:.0f} s")
    await controllers_become(shared, 10, "each accessory has the standby as a second one, which cannot manage the others")
    ours = [("E2E bridge", "lifeboat", "loaded"), ("E2E thermostat", "lifeboat", "loaded")]
    check(await entries(standby) == ours, "the standby has an entry of Lifeboat's for each", await entries(standby))
    await coverage(primary, [LOCK, BUTTON, LEAK, HEATING, BRIDGE], 180, "with the thermostat and the door labeled")

    async def shown() -> list[str]:
        content = await standby.page()
        return [device["entity_id"] for device in (HEATING, BACK_DOOR, CELLAR) if device["entity_id"] in content]

    check(await shown() == [HEATING["entity_id"], BACK_DOOR["entity_id"]], "the standby's page lists both, but not the leak sensor behind the same bridge", await shown())
    await operate(standby, 21.5, "locked", primary)
    await operate(primary, 18.5, "unlocked", standby)

    log("--- HomeKit: labeling the leak sensor alone")
    await label_cellar(["critical"])

    async def all_shown():
        return len(await shown()) == 3

    check(await until(all_shown, 90), "the standby's page lists the leak sensor too", await shown())
    require(await mirrored(standby, "homekit_controller", "binary_sensor", CELLAR, 10), "with the primary's name for it")
    await coverage(primary, [LOCK, BUTTON, LEAK, HEATING, BRIDGE], 180, "with the leak sensor labeled")
    if page:
        await page.shot("homekit")

    async def saved():
        stored = json.loads(await host.arun(f"sudo cat {WORK}/primary/.storage/core.entity_registry"))
        return any(entry["entity_id"] == CELLAR["entity_id"] and entry["labels"] for entry in stored["data"]["entities"])

    # Home Assistant saves a label only 10 s later. Killed before that, it would come back without it.
    require(await until(saved, 60), "the primary has saved the label")

    log("--- HomeKit: killing the primary")
    count = len(notifications.received)
    await host.arun(f"docker kill {PREFIX}-ha-primary")

    async def told(title: str):
        return title in notifications.titles(count)

    check(await until(lambda: told("Home is down"), 400), "the 'down' alert arrives", notifications.titles(count))
    await operate(standby, 22.5, "locked")
    await operate(standby, 19.5, "unlocked")
    await host.arun(f"touch {WORK}/accessories/leak")
    check(await until(lambda: told(CELLAR_WET), 30), "water in the cellar arrives as an alert", notifications.titles(count))
    if wet := notifications.find(CELLAR_WET, count):
        check(wet["message"] == f"{CELLAR['area']}. Noticed by the standby while Home is down.", "with the area and who noticed it", wet["message"])
        check(wet["data"] == URGENT, "and the data that make a phone wake up for it", wet["data"])
    await host.arun(f"rm {WORK}/accessories/leak")
    check(await until(lambda: told(CELLAR_DRY), 120), "and so does its end", notifications.titles(count))
    await host.arun(f"docker start {PREFIX}-ha-primary")
    check(await until(lambda: told("Home is back"), 400), "and the 'back' message", notifications.titles(count))
    await sees(primary, 19.5, "unlocked", 180)
    await operate(primary, 20.5, "locked", standby)
    await coverage(primary, [LOCK, BUTTON, LEAK, HEATING, BRIDGE], 180, "with the primary back")
    check(await until(all_shown, 30), "and the standby's page still lists all three", await shown())

    log("--- HomeKit: the accessories lose the standby's key")
    before = [len(known) for known in await controllers()]
    dropped = time.monotonic()
    await host.arun(f"touch {WORK}/accessories/drop")

    async def forgotten():
        return await controllers_since(before) == [[alone]] * 2

    require(await until(forgotten, 15, 1), "both accessories have forgotten the standby", await controllers_since(before))
    found: list[dict] = []

    async def look() -> bool:
        """Note what the coverage sensor says of the two."""
        state = await primary.state("sensor.lifeboat_coverage")
        found[:] = [device for device in state["attributes"]["devices"] if device["name"] in (HEATING["name"], BRIDGE["name"])] if state else []
        return len(found) == 2

    async def judged(covered: bool, since: datetime) -> bool:
        """Whether a live test after that time has found both to be covered, or neither."""
        return await look() and all((device["covered"], device["evidence"]) == (covered, "live") and datetime.fromisoformat(device["tested"]) >= since for device in found)

    if args.fast:
        since = datetime.fromisoformat(await host.now())
        # Until then, each run of the primary tries to add the key again, in vain.
        require(await until(lambda: judged(False, since), FAST["RUN_INTERVAL"] + 30), "the sensor drops both", found)
        log(f"      after {time.monotonic() - dropped:.0f} s")
        check([device["reason"] for device in found] == [NO_ANSWER] * 2, "because the standby's read got no answer", found)
        check(await controllers_since(before) == [[alone]] * 2, "and the accessories still do not know the standby", await controllers_since(before))
        await sees(standby, 20.5, "locked", 0)
        log("      so its entities do not show anything wrong")
    else:
        log("Not run without --fast, as the next test of a covered device is a day away: that the coverage notices")
    await host.arun(f"rm {WORK}/accessories/drop")
    allowed = time.monotonic()
    since = datetime.fromisoformat(await host.now())
    if not args.fast:
        # Any change makes the primary go through everything that it shares.
        await primary.ws("config/area_registry/create", name="Garden")

    async def added_again():
        return await controllers_since(before) == [[alone, shared]] * 2

    # Without --fast, the change is what counts, and that takes less than a minute.
    require(await until(added_again, 90), "once they accept controllers again, the primary has added the key again", await controllers_since(before))
    log(f"      after {time.monotonic() - allowed:.0f} s")
    if args.fast:
        check(await until(lambda: judged(True, since), max(1, allowed + retry_after + 30 - time.monotonic())), "and the sensor has both back", found)
        log(f"      after {time.monotonic() - allowed:.0f} s")
    await operate(standby, 21.5, "unlocked", primary)

    log("--- HomeKit: replacing the standby")
    identities = [await identity()]
    before = [len(known) for known in await controllers()]
    (entry,) = await standby.ws("config_entries/get", domain="lifeboat")
    async with standby.session.delete(f"{standby.url}/api/config/config_entries/entry/{entry['entry_id']}", headers=standby._headers) as response:
        require(response.status == 200, "Lifeboat is removed from the standby, and with it what the accessories know it by", response.status)
    await standby.flow("lifeboat", {"next_step_id": "standby"}, {"notify_actions": ["notify.e2e"], "away_hint": AWAY_HINT})
    added = time.monotonic()
    require(await until(lambda: primary.issue("standby_replaced"), 180), "the primary asks whether the standby was replaced")
    log(f"      after {time.monotonic() - added:.0f} s")
    asked = await primary.issue("standby_replaced")
    check(asked["translation_placeholders"] == {"devices": f"{BRIDGE['name']}, {HEATING['name']}"}, "and names both accessories", asked)

    async def in_question():
        return await look() and all((device["covered"], device["reason"]) == (False, REPLACED) for device in found)

    check(await until(in_question, 30), "the sensor has neither until that is answered", found)
    # A primary that did not wait for the answer would add the new key in the run that asks.
    await asyncio.sleep(15)
    check(await controllers_since(before) == [[], []], "and the new standby has not been given access", await controllers_since(before))
    check(await entries(standby) == ours, "while what Lifeboat had set up there is still there", await entries(standby))
    identities.append(await identity())
    check(all(identities[0][key] != identities[1][key] for key in ("controller_id", "public_key", "private_key")), "it has an ID and keys of its own")
    since = datetime.fromisoformat(await host.now())
    confirmed = time.monotonic()
    await primary.confirm("standby_replaced")
    require(await until(added_again, 120), "each accessory has lost the key of the previous standby and got the new one", await controllers_since(before))
    check(await until(lambda: judged(True, since), 120), "and the sensor has both back", found)
    log(f"      after {time.monotonic() - confirmed:.0f} s")
    check(await primary.issue("standby_replaced") is None, "the question is gone")
    check(await until(all_shown, 30), "the standby's page lists all three again", await shown())
    await operate(standby, 19.5, "locked", primary)
    await operate(primary, 21.5, "unlocked", standby)

    log("--- HomeKit: taking the labels off while the accessories are off")
    since = await host.now()
    await host.arun(f"docker stop {PREFIX}-accessories")
    await label([])
    await label_cellar([])

    async def let_go():
        entities, _, _ = await standby.registries()
        return await entries(standby) == [] and not any(entry["platform"] == "homekit_controller" for entry in entities)

    check(await until(let_go, 180, 5), "the standby's entries and entities are gone all the same", await entries(standby))

    async def put_off():
        logs = await host.logs("ha-primary", since)
        return all(warning in logs for warning in OFF_WHEN_RELEASED)

    check(await until(put_off, 60), "and the primary says that it cannot reach the accessories to remove the keys")
    await coverage(primary, [LOCK, BUTTON, LEAK], 180, "after unlabeling the accessories")
    since = await host.now()
    await host.arun(f"docker start {PREFIX}-accessories")
    back = time.monotonic()
    # It may try once right before it has a connection again.
    await controllers_become(alone, 2 * retry_after + 30, "the accessories are back, and the primary has removed the keys")
    log(f"      after {time.monotonic() - back:.0f} s")
    await operate(primary, 22.5, "locked")
    await operate(primary, 20.5, "unlocked")
    check("without being paired first" not in await host.logs("accessories", since), "the standby has not tried to connect again")
    check(await entries(standby) == [], "and still has no HomeKit entry", await entries(standby))
    # That is how Home Assistant ends when Lifeboat keeps it from contacting the accessory. It is not Lifeboat's error, so complaints() does not have it.
    deletions = [record.splitlines() for record in split_records(await host.logs("ha-standby")) if "Error calling entry remove callback" in record]
    ends = [lines[-1].split(":")[0] for lines in deletions]
    check(ends == ["aiohomekit.exceptions.TransportNotSupportedError"] * 2, "Home Assistant deleted both entries without contacting the accessories", [(lines[0], lines[-1][:300]) for lines in deletions])

    here, there = await host.logs("ha-primary"), await host.logs("ha-standby")
    # Otherwise the next check would prove nothing.
    check(all(stored["public_key"] in there for stored in identities), "the log of ha-standby has both public keys")
    for service, logs in (("ha-primary", here), ("ha-standby", there)):
        check(not any(stored["private_key"] in logs for stored in identities), f"neither private key is in the log of {service}")


async def clock_offset(host: Host) -> timedelta:
    """How far the host's clock is ahead of this one."""
    before = datetime.now(UTC)
    there = datetime.fromtimestamp(float(await host.arun("date +%s.%N")), UTC)
    return there - (before + (datetime.now(UTC) - before) / 2)


def last_heartbeat(logs: str, before: datetime) -> datetime | None:
    """When the standby received the last heartbeat before then, by its log."""
    received = re.findall(r"(?m)^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+\+00:00) .*Received .*'type': 'lifeboat/heartbeat'", ANSI.sub("", logs))
    return next((at for stamp in reversed(received) if (at := datetime.fromisoformat(stamp)) < before), None)


def split_records(logs: str) -> list[str]:
    """The records in a log of Home Assistant, each with its traceback."""
    return re.split(r"(?m)^(?=\d{4}-\d\d-\d\d )", ANSI.sub("", logs))


def complaints(logs: str, brought_about: tuple[str, ...] = ()) -> list[str]:
    """The log records in which Lifeboat warns, or in whose traceback it appears. Each of the warnings that the test has brought about is let through once."""
    found = [record for record in split_records(logs) if re.search(r"(WARNING|ERROR) .*\[custom_components\.lifeboat|custom_components/lifeboat", record) and not _expected(record)]
    for warning in brought_about:
        if (record := next((record for record in found if _is_warning(record, warning)), None)) is not None:
            found.remove(record)
    return [record[:600] for record in found]


def _is_warning(record: str, text: str) -> bool:
    """Whether a log record is a warning of Lifeboat's that says just this."""
    return bool(re.fullmatch(rf"\S+ \S+ WARNING \(\w+\) \[custom_components\.lifeboat\.\w+\] {re.escape(text)}\s*", record))


def _expected(record: str) -> bool:
    """Whether this is the traceback Home Assistant adds, at debug level, to the one action the test makes fail. That of any other failed action is in such a record only, so nothing else is let through."""
    return bool(re.match(r".* DEBUG .*\[homeassistant\.components\.websocket_api\.", record)) and f"test_alert_failed: {MISSING_ACTION}" in record


# What complaints() has to find: an action that fails without the test having asked for it, as Home Assistant logs it.
UNEXPECTED = """2026-01-01 00:00:00.000+00:00 DEBUG (MainThread) [homeassistant.components.websocket_api.http.connection] [1]
Traceback (most recent call last):
  File "/config/custom_components/lifeboat/keeper.py", line 1, in send_test_alert
custom_components.lifeboat.link.StandbyError: test_alert_failed: notify.e2e: no answer in time
"""


# The alerts, as the user of the primary sees them.

MISSING_ACTION = "notify.no_such_phone"
AWAY_HINT = "Away from home? Turn on the VPN first."


async def set_notify_actions(standby: HomeAssistant, actions: list[str]) -> None:
    """Choose the standby's notify actions the way its options dialog does."""
    (entry,) = await standby.ws("config_entries/get", domain="lifeboat")
    url = f"{standby.url}/api/config/config_entries/options/flow"
    async with standby.session.post(url, headers=standby._headers, json={"handler": entry["entry_id"]}) as response:
        flow = await response.json()
    async with standby.session.post(f"{url}/{flow['flow_id']}", headers=standby._headers, json={"notify_actions": actions, "away_hint": AWAY_HINT}) as response:
        result = await response.json()
    require(result.get("type") == "create_entry", f"standby: notify actions are {actions}", result)


async def send_test_alert(primary: HomeAssistant, notifications: Notifications, fails_with: str = "") -> None:
    """Send one from the primary, and require that the phone gets exactly one message that says it is a test."""
    count = len(notifications.received)
    error = ""
    try:
        await primary.ws("call_service", timeout=120, domain="lifeboat", service="send_test_alert")
    except RuntimeError as err:
        error = str(err)
    if fails_with:
        check(fails_with in error, f"the test alert action fails and names {fails_with}", error or "it succeeded")
    else:
        check(error == "", "the test alert action succeeds", error)
    await asyncio.sleep(10)
    received = notifications.received[count:]
    check([entry["title"] for entry in received] == ["Lifeboat test alert"], "the phone gets the test alert exactly once", notifications.titles(count))
    if received:
        check(received[0]["message"].startswith("This is only a test.") and received[0]["message"].endswith(AWAY_HINT), "and it says that it is only a test", received[0]["message"])
        check(received[0]["data"] == OPENS_PAGE, "and opens /lifeboat", received[0]["data"])


async def alerts(args: argparse.Namespace, primary: HomeAssistant, standby: HomeAssistant, notifications: Notifications) -> None:
    """A test alert, a notify action that does not exist, and the repair issue that follows from one."""
    log("--- Sending a test alert")
    await send_test_alert(primary, notifications)

    async def issue() -> dict | None:
        return await primary.issue("alert_not_ready")

    # The missing one first: a standby that gave up at the first failure would leave the phone without its message.
    await set_notify_actions(standby, [MISSING_ACTION, "notify.e2e"])
    chosen = time.monotonic()
    await send_test_alert(primary, notifications, fails_with=MISSING_ACTION)
    if args.fast:
        limit = FAST["ALERT_REPORTED_AFTER"]
        check(await issue() is None, "the problem is not reported before it has lasted")
        found = await until(issue, limit + 60)
        lasted = time.monotonic() - chosen
        check(found and MISSING_ACTION in found["translation_placeholders"]["problems"], "the primary raises alert_not_ready, naming the action", found)
        check(lasted >= limit - 5, f"only after the problem has lasted {limit} s", f"after {lasted:.0f} s")
        log(f"      after {lasted:.0f} s")
    else:
        log("Not run without --fast, as it takes 15 minutes with the primary up throughout: the alert_not_ready repair issue")
    await set_notify_actions(standby, ["notify.e2e"])
    if args.fast:

        async def gone():
            return await issue() is None

        check(await until(gone, 20, 1), "the issue goes away with the first report without the problem")


async def pair_again_as_new(host: Host, primary: HomeAssistant, standby: HomeAssistant, light_id: str) -> None:
    """A primary that has lost its records must find the standby's pairing on the real Matter servers, not make a second one."""
    log("--- Adding Lifeboat to the primary anew")
    since = await host.now()
    (entry,) = await primary.ws("config_entries/get", domain="lifeboat")
    async with primary.session.delete(f"{primary.url}/api/config/config_entries/entry/{entry['entry_id']}", headers=primary._headers) as response:
        require(response.status == 200, "primary: Lifeboat is removed", response.status)
    await primary.flow(
        "lifeboat",
        {"next_step_id": "primary"},
        {"url": f"http://127.0.0.1:{STANDBY_PORT}", "token": standby.token, "label": "critical", "address": f"http://127.0.0.1:{PRIMARY_PORT}", "router_host": ""},
    )
    await coverage(primary, [LIGHT, LOCK, BUTTON, LEAK], 180, "with the records made anew")
    sent = ANSI.sub("", await host.logs("ha-standby", since))
    check("'type': 'lifeboat/find_matter'" in sent and "'type': 'lifeboat/adopt_matter'" not in sent, "the standby was asked for the light, not paired with it again")
    check(await fabrics(primary, light_id) == ["Home", "Lifeboat"], "the light has the one pairing of the standby", await fabrics(primary, light_id))
    check(await standby.state_is("binary_sensor.lifeboat_primary", "on", 60), "standby hears the primary again")


# The rig.


def stage(directory: Path, host: Host, fast: bool, key: str | None, homekit: bool) -> None:
    """Everything the host needs: compose file, configurations and the integration."""
    shutil.copy(Path(__file__).with_name("compose.yml"), directory)
    interface = re.search(r" dev (\S+)", host.run("ip route show default"))[1]
    profiles = [name for name, wanted in (("esphome", key), ("homekit", homekit)) if wanted]
    (directory / ".env").write_text(f"MATTER_IFACE={interface}\n" + (f"COMPOSE_PROFILES={','.join(profiles)}\n" if profiles else ""))
    if homekit:
        (directory / "accessories").mkdir()
        shutil.copy(Path(__file__).with_name("accessories.py"), directory / "accessories")
    if key:
        for number, (kind, port) in enumerate(ESPHOME_PORTS.items(), 1):
            device = directory / "esphome" / kind
            device.mkdir(parents=True)
            text = ESPHOME_DEVICE.format(kind=kind, number=number, port=port, encryption="" if kind == "open" else ENCRYPTION.format(key=key))
            (device / "device.yaml").write_text(text + (SERIAL_PROXY if kind == "serial" else ""))
    (directory / "mosquitto.conf").write_text(f"listener {MQTT_PORT} 127.0.0.1\nallow_anonymous true\n")
    (directory / "mosquitto.conf").chmod(0o644)
    for folder, name, port in (("primary", "Home", PRIMARY_PORT), ("standby", "Lifeboat", STANDBY_PORT)):
        config = directory / folder
        installed = config / "custom_components" / "lifeboat"
        shutil.copytree(INTEGRATION, installed, ignore=shutil.ignore_patterns("__pycache__"))
        text = CONFIGURATION.format(name=name, port=port)
        if folder == "standby":
            text += NOTIFY.format(port=NOTIFY_PORT)
        (config / "configuration.yaml").write_text(text)
        if fast:
            constants = (installed / "const.py").read_text()
            for constant, value in FAST.items():
                constants, count = re.subn(rf"^{constant}: Final = \d+", f"{constant}: Final = {value}", constants, flags=re.M)
                require(count == 1, f"const.py has {constant}")
            (installed / "const.py").write_text(constants)


async def scenario(args: argparse.Namespace, host: Host, tunnel: Tunnel, devices: Devices, notifications: Notifications, session: aiohttp.ClientSession, key: str | None) -> None:
    timing = FAST if args.fast else {}
    down_after = timing.get("DOWN_AFTER", 180)
    primary = HomeAssistant(session, "primary", tunnel.url(PRIMARY_PORT))
    standby = HomeAssistant(session, "standby", tunnel.url(STANDBY_PORT))
    page = None
    if args.screenshots:
        page = Page(standby, args.screenshots)

    log("Starting the containers")
    await host.compose_up()
    await devices.start()

    for port in (MATTER_PRIMARY_PORT, MATTER_STANDBY_PORT):

        async def matter_up(port=port):
            async with session.ws_connect(f"ws://127.0.0.1:{tunnel.ports[port]}/ws", max_msg_size=0) as socket_:
                return await socket_.receive_json()

        require(await until(matter_up, 120), f"Matter server on {port} answers")
    listening = [line.split()[3] for line in (await host.arun("ss -Htln")).splitlines() if line.split()[3].rsplit(":", 1)[1] in (str(MATTER_PRIMARY_PORT), str(MATTER_STANDBY_PORT))]
    check(listening and all(address.startswith(("127.0.0.1:", "[::1]:")) for address in listening), "Matter servers listen on loopback only", listening)

    for instance, matter_port in ((primary, MATTER_PRIMARY_PORT), (standby, MATTER_STANDBY_PORT)):
        await instance.onboard()
        await instance.flow("matter", {"url": f"ws://127.0.0.1:{matter_port}/ws"})
        await instance.flow("mqtt", {"broker": "127.0.0.1", "port": MQTT_PORT, "other_settings": {"set_client_cert": False, "set_ca_cert": "off"}})

    await standby.flow("lifeboat", {"next_step_id": "standby"}, {"notify_actions": ["notify.e2e"], "away_hint": AWAY_HINT})
    await primary.flow(
        "lifeboat",
        {"next_step_id": "primary"},
        {"url": f"http://127.0.0.1:{STANDBY_PORT}", "token": standby.token, "label": "critical", "address": f"http://127.0.0.1:{PRIMARY_PORT}", "router_host": ""},
    )
    require(await standby.state_is("binary_sensor.lifeboat_primary", "on", 90), "standby hears the primary's heartbeat")

    async def light_announced():
        return re.search(r"manual pairing code: (\d{11})", ANSI.sub("", await host.logs("light")))

    found = await until(light_announced, 600, 5)
    require(found, "simulated light is running")
    await primary.ws("matter/commission", timeout=300, code=found[1], network_only=True)
    light_id = await name_on_primary(primary, "matter", "light", LIGHT)
    lock_id = await name_on_primary(primary, "mqtt", "lock", LOCK)
    button_id = await name_on_primary(primary, "mqtt", "button", BUTTON)
    leak_id = await name_on_primary(primary, "mqtt", "binary_sensor", LEAK)
    check(await fabrics(primary, light_id) == ["Home"], "light is paired with the primary alone", await fabrics(primary, light_id))
    if page:
        await page.shot("empty")

    log("--- Labeling the light")
    labeled = time.monotonic()
    await primary.add_label(light_id, ["critical"])
    require(await mirrored(standby, "matter", "light", LIGHT, 180), "light reached the standby")
    log(f"      after {time.monotonic() - labeled:.0f} s")
    check(await fabrics(primary, light_id) == ["Home", "Lifeboat"], "light carries the standby's pairing", await fabrics(primary, light_id))
    asked = ANSI.sub("", await host.logs("ha-standby"))
    found, paired = asked.find("'type': 'lifeboat/find_matter'"), asked.find("'type': 'lifeboat/adopt_matter'")
    check(0 <= found < paired, "the standby was asked for the light before it was paired", (found, paired))
    await coverage(primary, [LIGHT], 180 - (time.monotonic() - labeled), "within 3 minutes of labeling")

    async def switch_light(wanted: str, watch_primary: bool) -> None:
        before = len(re.findall(f"OnOff is now {wanted.upper()}", await host.logs("light")))
        await standby.call(f"light.turn_{wanted}", LIGHT["entity_id"])

        async def reached():
            return len(re.findall(f"OnOff is now {wanted.upper()}", await host.logs("light"))) > before

        check(await until(reached, 30), f"standby turns the light {wanted}")
        check(await standby.state_is(LIGHT["entity_id"], wanted), f"standby shows the light {wanted}")
        if watch_primary:
            check(await primary.state_is(LIGHT["entity_id"], wanted), f"primary sees the light {wanted}")

    await switch_light("on", watch_primary=True)
    await switch_light("off", watch_primary=True)

    log("--- Labeling the lock, the button and the leak sensor")
    for device_id in (lock_id, button_id, leak_id):
        await primary.add_label(device_id, ["critical"])
    await mirrored(standby, "mqtt", "lock", LOCK, 120)
    await mirrored(standby, "mqtt", "button", BUTTON, 120)
    await mirrored(standby, "mqtt", "binary_sensor", LEAK, 120)

    async def page_lists_all():
        content = await standby.page()
        return all(item["entity_id"] in content for item in (LIGHT, LOCK, BUTTON, LEAK))

    check(await until(page_lists_all, 60), "the standby's page lists the light, the lock, the button and the leak sensor")
    await coverage(primary, [LIGHT, LOCK, BUTTON, LEAK], 180, "with all four labeled")

    async def switch_lock(action: str, wanted: str, watch_primary: bool) -> None:
        await standby.call(f"lock.{action}", LOCK["entity_id"])
        check(await standby.state_is(LOCK["entity_id"], wanted), f"standby {action}s the MQTT lock")
        if watch_primary:
            check(await primary.state_is(LOCK["entity_id"], wanted), f"primary sees the lock {wanted}")

    await switch_lock("unlock", "unlocked", watch_primary=True)
    await switch_lock("lock", "locked", watch_primary=True)
    presses = devices.presses()
    await standby.call("button.press", BUTTON["entity_id"])

    async def pressed():
        return devices.presses() > presses

    check(await until(pressed, 20), "standby presses the MQTT button")
    if page:
        await page.operate(devices, primary)

    log("--- Restarting the standby while the primary says nothing")
    # A paused Home Assistant still has its port open, so this holds back the heartbeats for as long as it takes to look.
    await host.arun(f"docker pause {PREFIX}-ha-primary")
    try:
        await host.arun(f"docker restart {PREFIX}-ha-standby", timeout=600)
        require(await until(lambda: standby.state("binary_sensor.lifeboat_primary"), 300), "the restarted standby has its sensor")
        check(await standby.state_is("binary_sensor.lifeboat_primary", "unknown", 5), "it does not call the primary connected before hearing from it")
        check('"color": "green"' not in await standby.page(), "and the page has no green tile")
        if page:
            await page.shot("restarted")
            check(await page.tile("Home").filter(has_text="Unknown").count() == 1, "the tile reads Unknown")
    finally:
        await host.arun(f"docker unpause {PREFIX}-ha-primary")
    check(await standby.state_is("binary_sensor.lifeboat_primary", "on", 120), "the next heartbeat makes it connected")

    async def green():
        return '"color": "green"' in await standby.page()

    check(await until(green, 30), "and the tile green")
    if page:
        await page.shows("hui-tile-card", "Connected", "the open page follows")

    if args.fast:
        log("--- Losing the light while both servers run")
        await lose_the_light(host, primary, standby, light_id)
        await switch_light("on", watch_primary=True)
        await switch_light("off", watch_primary=True)
    else:
        log("Not run without --fast, as the next test of a covered device is a day away: a lost device")

    check(notifications.received == [], "nothing was notified during setup", notifications.titles())
    await alerts(args, primary, standby, notifications)
    # Right before the kill: it must neither replace nor delay the real alert.
    await send_test_alert(primary, notifications)

    log("--- Killing the primary")
    count = len(notifications.received)
    ahead = await clock_offset(host)
    killed_at = datetime.now(UTC) + ahead
    await host.arun(f"docker kill {PREFIX}-ha-primary")

    async def alerted(title: str, since: int):
        return title in notifications.titles(since)

    log("--- Water at the leak sensor")
    await devices.turn_leak("ON")
    check(await standby.state_is(LEAK["entity_id"], "on", 10), "the standby sees it")
    check(notifications.titles(count) == [], "but says nothing before it takes the primary to be down", notifications.titles(count))

    check(await until(lambda: alerted("Home is down", count), 300), "one 'down' alert arrives within 5 minutes", notifications.titles(count))
    if down := notifications.find("Home is down", count):
        # By the host's clock, which the standby's log is written by.
        alerted_at = datetime.fromisoformat(down["utc"]) + ahead
        heartbeat = last_heartbeat(await host.logs("ha-standby"), before=alerted_at)
        require(heartbeat, "the standby's log has the heartbeats it received")
        silence, since_kill = (alerted_at - heartbeat).total_seconds(), (alerted_at - killed_at).total_seconds()
        log(f"      {silence:.1f} s after the last heartbeat, {since_kill:.1f} s after the kill")
        # The standby looks every EVALUATE_INTERVAL and gives each probe 5 s. The margins are for those and for the two clocks.
        earliest, latest = down_after - 2, down_after + timing.get("EVALUATE_INTERVAL", 15) + 7
        check(earliest <= silence <= latest, f"it comes {earliest} to {latest} s after the last heartbeat, as without the test alert", f"{silence:.1f} s")
        early = down_after - timing.get("HEARTBEAT_INTERVAL", 30) - 5
        check(since_kill >= early, f"and not before {early} s after the kill", f"{since_kill:.1f} s")
        check(down["data"] == OPENS_PAGE, "the alert opens /lifeboat", down["data"])
    check(await until(lambda: alerted(WET, count), 15), "the alert about the water arrives on top of it", notifications.titles(count))
    if wet := notifications.find(WET, count):
        check(wet["message"] == f"{LEAK['area']}. Noticed by the standby while Home is down.", "with the area and who noticed it", wet["message"])
        check(wet["data"] == URGENT, "and the data that make a phone wake up for it", wet["data"])
    check(await standby.state_is("binary_sensor.lifeboat_primary", "off", 10), "standby shows the primary as down")
    await switch_light("on", watch_primary=False)
    await switch_light("off", watch_primary=False)
    await switch_lock("unlock", "unlocked", watch_primary=False)
    await switch_lock("lock", "locked", watch_primary=False)
    if page:
        since = re.search(r"since (\d\d:\d\d)", down["message"] if down else "")
        outage = f"Home has been down since {since[1] if since else '??'}. These controls still work without it."
        await page.shows("ha-alert", outage, "the open page turns to the alert by itself, with the time of the notification")
        await page.shot("down")
        await page.check_widths()
        await page.wide("down")
        await page.operate_while_down()
        log("--- Restarting the standby during the outage")
        await host.arun(f"docker restart {PREFIX}-ha-standby", timeout=600)
        require(await standby.state_is("binary_sensor.lifeboat_primary", "off", 300), "the restarted standby still has the primary down")
        await page.open()
        await page.shows("ha-alert", outage, "and the page still gives the start of the outage")
    check(notifications.titles(count).count(WET) == 1, "still wet, still one alert about it", notifications.titles(count))
    await devices.turn_leak("OFF")
    # Longer than SAFETY_CLEAR_AFTER, with and without --fast.
    await asyncio.sleep(max(30, down_after / 2))
    # The first two go out at the same moment, so either can arrive first.
    first, then = notifications.titles(count)[:2], notifications.titles(count)[2:]
    check((sorted(first), then) == (["Home is down", WET], [DRY]), "one alert that the primary is down, one about the water, and one that it is gone", notifications.titles(count))

    log("--- Starting the primary again")
    count = len(notifications.received)
    restarted = time.monotonic()
    await host.arun(f"docker start {PREFIX}-ha-primary")
    check(await until(lambda: alerted("Home is back", count), 400), "a 'back' message arrives", notifications.titles(count))
    took = time.monotonic() - restarted
    check(took <= 90, "within 90 s of the start of the primary", f"after {took:.0f} s")
    log(f"      after {took:.0f} s")
    check(await standby.state_is("binary_sensor.lifeboat_primary", "on", 10), "standby shows the primary as up")
    if page:
        await page.shows("hui-tile-card", "Connected", "the open page turns back to the tile by itself")
        check(await page.page.locator("ha-alert").count() == 0, "and the alert is gone")
    await asyncio.sleep(down_after + 30)
    check(notifications.titles(count) == ["Home is back"], "exactly one 'back' message, and nothing after it", notifications.titles(count))
    check(await primary.state_is(LIGHT["entity_id"], "off", 120), "primary has the light again")

    log("--- Restarting the primary normally")
    count = len(notifications.received)
    since = await host.now()
    await host.arun(f"docker restart {PREFIX}-ha-primary", timeout=600)

    async def heartbeat_again():
        text = await host.logs("ha-standby", since)
        goodbye = text.find("'type': 'lifeboat/goodbye'")
        return goodbye >= 0 and "'type': 'lifeboat/heartbeat'" in text[goodbye:]

    resumed = await until(heartbeat_again, 600, 5)
    check("'type': 'lifeboat/goodbye'" in await host.logs("ha-standby", since), "the goodbye arrived at the standby")
    check(resumed, "heartbeats resume after the goodbye")
    await asyncio.sleep(down_after + 30)
    check(notifications.titles(count) == [], "a normal restart sends nothing", notifications.titles(count))

    await pair_again_as_new(host, primary, standby, light_id)

    log("--- Taking the label off the light")
    await primary.add_label(light_id, [])

    async def released():
        entities, _, _ = await standby.registries()
        return await fabrics(primary, light_id) == ["Home"] and not any(entry["platform"] == "matter" and entry["entity_id"] == LIGHT["entity_id"] for entry in entities)

    check(await until(released, 240, 5), "the light's pairing and the standby's entity are removed", await fabrics(primary, light_id))

    async def page_dropped():
        content = await standby.page()
        return LIGHT["entity_id"] not in content and LOCK["entity_id"] in content

    check(await until(page_dropped, 60), "the page drops the light and keeps the lock")
    await coverage(primary, [LOCK, BUTTON, LEAK], 180, "after unlabeling the light")
    check(await mirrored(standby, "mqtt", "lock", LOCK, 5), "the lock is as before")
    if page:
        await page.shot("after-unlabel")

    if key:
        await esphome_devices(host, primary, standby, notifications, key, page)
    if args.homekit:
        await homekit_accessories(args, host, primary, standby, notifications, page)

    log("--- Nothing left to complain about")
    for instance, service in ((primary, "ha-primary"), (standby, "ha-standby")):
        issues = [issue["issue_id"] for issue in (await instance.ws("repairs/list_issues"))["issues"] if issue["domain"] == "lifeboat"]
        check(issues == [], f"{instance.label}: no Lifeboat repair issues", issues)
        # The primary was killed and restarted, but none of that is an error of Lifeboat's.
        errors = complaints(await host.logs(service), OFF_WHEN_RELEASED if args.homekit and instance is primary else ())
        check(errors == [], f"{instance.label}: Lifeboat logged no warnings or errors", errors[:3])
    check(len(complaints(UNEXPECTED)) == 1, "which a failure nobody asked for would have broken")
    # Every message of the whole run, so that one that came late, twice or out of turn is noticed wherever it came from.
    tests, outage = ["Lifeboat test alert"] * 3, ["Home is down", "Home is back"]
    later = [*(outage if key else []), *(["Home is down", CELLAR_WET, CELLAR_DRY, "Home is back"] if args.homekit else [])]
    wanted = [[*tests, *first, DRY, "Home is back", *later] for first in (("Home is down", WET), (WET, "Home is down"))]
    check(notifications.titles() in wanted, f"the phone got {len(wanted[0])} messages in all, and these", notifications.titles())


# The page, in a browser.


class Page:
    """The standby's /lifeboat page on a phone-sized screen."""

    def __init__(self, standby: HomeAssistant, directory: Path) -> None:
        self.standby, self.directory = standby, directory
        directory.mkdir(parents=True, exist_ok=True)
        self.page = None

    async def open(self):
        if self.page is None:
            from playwright.async_api import async_playwright  # noqa: PLC0415

            self.playwright = await async_playwright().start()
            browser = await self.playwright.chromium.launch(executable_path=os.environ.get("CHROMIUM") or None)
            context = await browser.new_context(viewport={"width": 400, "height": 860}, device_scale_factor=2, is_mobile=True, has_touch=True)
            self.page = await context.new_page()
            await self.page.goto(f"{self.standby.url}/lifeboat")
            await self.page.locator("input[name=username]").fill(self.standby.username)
            await self.page.locator("input[name=password]").fill(self.standby.password)
            await self.page.locator("input[name=password]").press("Enter")
        else:
            await self.page.goto(f"{self.standby.url}/lifeboat")
        await self.page.locator("hui-tile-card, hui-markdown-card").first.wait_for(timeout=60000)
        await asyncio.sleep(3)
        return self.page

    async def shot(self, name: str) -> None:
        await self.open()
        await self.capture(name)

    async def capture(self, name: str, full_page: bool = True) -> None:
        """Screenshot the page as it is, in light and dark."""
        for scheme, suffix in (("dark", "-dark"), ("light", "")):
            await self.page.emulate_media(color_scheme=scheme)
            await asyncio.sleep(1)
            await self.page.screenshot(path=self.directory / f"page-{name}{suffix}.png", full_page=full_page)
        log(f"      screenshot page-{name}.png, also dark")

    async def wide(self, name: str) -> None:
        await self.page.set_viewport_size({"width": 1400, "height": 860})
        await asyncio.sleep(2)
        await self.page.screenshot(path=self.directory / f"page-{name}-wide.png")
        await self.page.set_viewport_size({"width": 400, "height": 860})
        await asyncio.sleep(2)

    async def shows(self, selector: str, text: str, what: str) -> None:
        """Whether the open page comes to show this by itself, without being loaded again."""
        try:
            await self.page.locator(selector).filter(has_text=text).first.wait_for(timeout=30000)
        except Exception as err:  # Playwright's own timeout, which is not imported where there is no browser.
            check(False, what, type(err).__name__)
        else:
            check(True, what)

    async def check_widths(self) -> None:
        widths = [round((await tile.bounding_box())["width"]) for tile in await self.page.locator("hui-tile-card:visible").all()]
        check(widths and min(widths) > 340, "every tile takes the width of the phone", widths)

    async def check_question(self, question: str, area: str) -> None:
        check(await self.page.get_by_text(question, exact=True).is_visible(), f"the dialog asks '{question}'")
        check(await self.page.get_by_text("Are you sure").count() == 0, "and does not also ask 'Are you sure'")
        check(await self.page.locator("dialog-box").get_by_text(area, exact=True).is_visible(), f"and says where: {area}")

    def tile(self, name: str):
        return self.page.locator("hui-tile-card:visible").filter(has_text=name).first

    async def tap(self, name: str) -> bool:
        """Tap a tile and say whether it asked for confirmation."""
        await self.tile(name).tap()
        await asyncio.sleep(2)
        return await self.page.get_by_role("button", name="Cancel").is_visible()

    async def answer(self, name: str) -> None:
        await self.page.get_by_role("button", name=name, exact=True).tap()
        await asyncio.sleep(2)

    async def operate(self, devices: Devices, primary: HomeAssistant) -> None:
        await self.shot("up")
        await self.check_widths()
        await self.wide("up")
        standby = self.standby

        sent = len(devices.commands)
        asked = await self.tap(LOCK["name"])
        check(asked, "tapping the locked lock asks for confirmation")
        if asked:
            await self.check_question(f"Unlock {LOCK['name']}?", LOCK["area"])
            await self.capture("confirm-unlock", full_page=False)
            await self.answer("Cancel")
            # Had Cancel unlocked, the next tap would not ask and there would be no button to confirm with.
            check(devices.commands[sent:] == [], "canceling sends nothing", devices.commands[sent:])
            await self.tap(LOCK["name"])
            await self.answer("Unlock")
        check(await standby.state_is(LOCK["entity_id"], "unlocked", 15), "confirming unlocks")
        # Had the canceled dialog sent anything, it would be here before the confirmed one's.
        check(devices.commands[sent:] == [("e2e/lock/set", "UNLOCK")], "one command in all, so canceling sent none", devices.commands[sent:])
        await self.capture("unlocked")
        check(not await self.tap(LOCK["name"]), "locking does not ask")
        check(await standby.state_is(LOCK["entity_id"], "locked", 15), "one tap locks")

        presses = devices.presses()
        asked = await self.tap(BUTTON["name"])
        check(asked, "tapping the button asks for confirmation")
        if asked:
            await self.check_question(f"Press {BUTTON['name']}?", BUTTON["area"])
            await self.capture("confirm-button", full_page=False)
            await self.answer("Cancel")
            await self.tap(BUTTON["name"])
            await self.answer("Press")

        async def pressed():
            return devices.presses() == presses + 1

        check(await until(pressed, 15), "confirming presses once, so canceling did not press", devices.presses() - presses)

        check(not await self.tap(LIGHT["name"]), "the light does not ask")
        check(await standby.state_is(LIGHT["entity_id"], "on", 15), "one tap turns the light on")
        await self.capture("light-on")
        await self.tap(LIGHT["name"])
        check(await standby.state_is(LIGHT["entity_id"], "off", 15), "another tap turns it off")

    async def operate_while_down(self) -> None:
        standby = self.standby
        check(not await self.tap(LIGHT["name"]) and await standby.state_is(LIGHT["entity_id"], "on", 15), "with the primary down, a tap turns the light on")
        await self.tap(LIGHT["name"])
        check(await standby.state_is(LIGHT["entity_id"], "off", 15), "and off again")


async def collect_logs(host: Host, notifications: Notifications, directory: Path, esphome: bool, homekit: bool) -> None:
    log("Collecting the container logs")
    directory.mkdir(parents=True, exist_ok=True)
    more = (*(f"esphome-{kind}" for kind in ESPHOME_PORTS if esphome), *(["accessories"] if homekit else []))
    for service in ("ha-primary", "ha-standby", "matter-primary", "matter-standby", "light", "mosquitto", *more):
        with contextlib.suppress(Exception):
            (directory / f"{service}.log").write_text(await host.logs(service))
    (directory / "notifications.json").write_text(json.dumps(notifications.received, indent=2))


def remove_everything(host: Host) -> None:
    log("Removing everything from the host")
    if left := host.clean():
        check(False, "nothing is left on the host", left)
    else:
        log("Nothing is left on the host")


async def run(args: argparse.Namespace) -> None:
    host = Host(args.host)
    if args.clean:
        host.clean()
    host.preflight((*(ESPHOME_PORTS.values() if args.esphome else ()), *(ACCESSORY_PORTS if args.homekit else ())))
    # Made for this run alone, like the passwords.
    key = base64.b64encode(secrets.token_bytes(32)).decode() if args.esphome else None
    notifications = Notifications()
    stub_port = await notifications.start()
    tunnel = None
    with tempfile.TemporaryDirectory() as directory:
        stage(Path(directory), host, args.fast, key, args.homekit)
        host.claim()
        # From here on the host has something of this run's, so nothing may get between an interrupt and the cleanup.
        try:
            host.upload(Path(directory))
            tunnel = Tunnel(host, stub_port)
            devices = Devices(tunnel.ports[MQTT_PORT])
            try:
                async with aiohttp.ClientSession() as session:
                    await scenario(args, host, tunnel, devices, notifications, session, key)
            finally:
                await devices.stop()
        finally:
            try:
                if args.logs:
                    await collect_logs(host, notifications, args.logs, args.esphome, args.homekit)
            finally:
                try:
                    remove_everything(host)
                finally:
                    if tunnel:
                        tunnel.close()


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="cachy", help="SSH name of the Docker host")
    parser.add_argument("--fast", action="store_true", help="shortened timing constants")
    parser.add_argument("--esphome", action="store_true", help="also three ESPHome devices on the host platform")
    parser.add_argument("--homekit", action="store_true", help="also two simulated HomeKit accessories")
    parser.add_argument("--clean", action="store_true", help="first remove what a killed run left behind")
    parser.add_argument("--screenshots", type=Path, metavar="DIR")
    parser.add_argument("--logs", type=Path, metavar="DIR")
    args = parser.parse_args()
    task = asyncio.create_task(run(args))
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        asyncio.get_running_loop().add_signal_handler(signum, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        failures.append("interrupted")
    except Abort as err:
        log(f"ABORT {err}")
        failures.append(str(err))
    log(f"{'FAILED: ' + '; '.join(dict.fromkeys(failures)) if failures else 'PASSED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
