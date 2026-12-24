<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/logo-dark.svg">
    <img src="docs/images/logo-light.svg" height="110" alt="Lifeboat">
  </picture>
</h1>

Lifeboat is a Home Assistant integration that keeps your most important devices under control when your main server goes down.

You run a second, small Home Assistant (the *standby*) on separate hardware, such as a Raspberry Pi. The standby watches the main server, alerts your phone when it stops responding, and has a page with the lights, locks and other devices you labeled as critical.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/outage-dark.png">
    <img src="docs/images/outage-light.png" width="320" alt="The Lifeboat page during an outage: a notice that the main server is down, and controls for a lock, a pet feeder and a lamp">
  </picture>
</p>

> [!NOTE]
> Lifeboat is at an early stage. It passes end-to-end tests with simulated devices, and its method of pairing Matter devices has been tried with a real light and a real door lock. It has not yet been through a real outage.

## What happens in an outage

| Main server | Notification | Sent |
| --- | --- | --- |
| Crashes, or loses power or its network connection | "Home is down" | After 3 minutes |
| Is shut down normally | "Home is down" | After 10 minutes, so a restart goes unnoticed |
| Still responds, but its Lifeboat integration no longer reports | "Lifeboat lost contact with Home" | After 15 minutes |
| Comes back | "Home is back" or "Lifeboat is working again" | Immediately |

"Home" stands for the name of your main server. Tapping a notification opens the **Lifeboat** page on the standby. The page asks for confirmation before it unlocks a door or presses a button, and it also works while the main server is running.

The standby is not a copy of your main server. It has none of its automations, history or dashboards.

## Supported devices

| Type | Requirements |
| --- | --- |
| Matter | A free pairing slot on the device. Thread devices also need a border router that does not depend on the main server. |
| ESPHome | An encryption key in the device's configuration (`api:` > `encryption:` > `key:`). |
| WLED | None. |
| MQTT | MQTT discovery, and a broker that keeps running without the main server (see [MQTT failover](docs/mqtt-failover.md)). The same goes for software such as Zigbee2MQTT. |

Other integrations, such as ZHA, Z-Wave, Bluetooth and cloud services, are not supported. There are a few exceptions within the supported types:

- **ESPHome:** Bluetooth proxies, voice assistants, Z-Wave and serial adapters, and devices that open the connection to Home Assistant themselves are refused, because the standby could take them away from the main server.
- **MQTT:** entities added in YAML or by hand do not appear on the standby.
- **Locks that need a code:** set a **Default code** for the lock entity on the standby. The page cannot ask for one.

## Requirements

- Home Assistant 2026.12 or later on both servers.
- Separate hardware for the standby, on the same network as your devices.
- A name for the standby that differs from the main server's. Matter devices list the standby's pairing under this name.
- The same time zone on both servers, and a correct clock on the standby. ESPHome devices can take the time from either server.

For Matter devices, the standby also needs a Matter server of its own:

- **Do not share one Matter server between the two.** Lifeboat refuses this, because releasing a device would unpair it from your main server.
- **Make it reachable only from the standby itself.** A Matter server has no login, so anyone who can reach it can open your locks. In Home Assistant OS, leave the port of the Matter Server app empty, which is the default. Elsewhere, start the server with `--listen-address 127.0.0.1`.

## Installation

Install Lifeboat on **both** servers.

**With HACS:** open the menu, choose **Custom repositories**, and add `https://github.com/eseverson/hass-lifeboat` with the type **Integration**. Download Lifeboat, then restart Home Assistant.

**By hand:** copy `custom_components/lifeboat` into the `custom_components` folder of your configuration, then restart Home Assistant.

## Setup

### 1. Prepare the standby

1. Set the name and time zone under **Settings > System > Home information**, then restart Home Assistant.
2. For Matter devices, add the **Matter** integration and connect it to the standby's own Matter server.
3. For MQTT devices, add the **MQTT** integration. If your broker runs on the main server, set up [MQTT failover](docs/mqtt-failover.md) first.
4. In the Home Assistant app on your phone, add the standby as another server. This creates a notify action on it, such as `notify.mobile_app_my_phone`.
5. Under **Settings > Devices & services**, add **Lifeboat** and choose **Standby: watches the main server and alerts when it is down**. Select the **Notify actions** to alert. The optional **Away hint** is added to the alert, for example "Away from home? Turn on the VPN first."
6. Signed in as an administrator, open your profile and create a token under **Security > Long-lived access tokens**.

### 2. Connect the main server

Under **Settings > Devices & services**, add **Lifeboat** and choose **Primary: the main server, which reports to the standby**.

| Field | Value |
| --- | --- |
| **Standby URL** | The address of the standby, such as `http://192.0.2.20:8123` |
| **Standby access token** | The token from the previous step |
| **Label** | `critical`, or a label of your choice. Lifeboat creates it if it does not exist. |
| **This server's address** | The address at which the standby reaches this server directly, not through a proxy, such as `http://192.0.2.10:8123` |
| **Router address** | The IP address of your router, such as `192.0.2.1` |

The router address lets the standby tell an outage of the main server from a problem with its own network. The router has to respond on port 53 (DNS); while it does not, the standby reports no outage. Without a router address, the standby reports the main server as down whenever it loses its own connection.

The **Lifeboat** page on the standby now shows the main server as "Connected". To change these settings later, choose **Reconfigure** on the main server or **Configure** on the standby.

### 3. Label your devices

On the main server, add the label `critical` to devices or to individual entities. Labeling a device includes all its lights, locks, switches, covers, fans, climate controls, buttons and valves. Lifeboat picks up a label within a minute; pairing a Matter device can take a few minutes more.

### 4. Check the coverage

On the main server, open `sensor.lifeboat_coverage` under **Settings > Tools > States**. The state is the number of devices the standby can control, and the `total` attribute is the number of devices you labeled. The `devices` attribute lists each of them, with a `reason` for any that is not covered.

Lifeboat repeats this check every day. It only reads from your devices and never operates them. Matter, ESPHome and WLED devices have to answer the standby (`live`); for MQTT devices, the standby has to have their state from the broker (`mirrored`).

### 5. Test the alert

On the main server, run **Send test alert** (`lifeboat.send_test_alert`) under **Settings > Tools > Actions**. The action succeeds as soon as the notification has been accepted for delivery, so check that it arrives on your phone. Then tap it and operate a device on the page.

Repeat the test whenever you change phones, after selecting the new notify action on the standby.

## Repair issues

Lifeboat reports problems under **Settings > System > Repairs** on the main server. Only the first issue in this table appears on the standby.

| Issue | What to do |
| --- | --- |
| Nobody is told about an outage | Select a notify action under **Configure** on the standby. |
| The standby cannot be reached | Check that the standby and its Lifeboat integration are running. If Home Assistant also asks you to sign in to the standby again, enter a new token. Appears after 10 minutes. |
| Outage alerts may not work | Correct the setting named in the issue. Appears after 15 minutes. If you ignore the issue, new problems stay hidden until all are corrected or the main server restarts. |
| The standby runs an incompatible version | Update the older of the two Lifeboat installations. Outages are still detected. |
| *Device* may not work from the standby | Follow the reason given in the issue. Appears when a device that was covered has not been for 15 minutes. |
| The label "critical" does not exist | Create it again and label your devices. Nothing is unpaired in the meantime. |
| Some shared devices do not have the new label | Label them, or confirm that they should be unpaired. |
| *Device* has only one free pairing slot | Confirm that the standby may use it, or remove another controller from the device. |
| *Device* has no free pairing slot | Remove a controller you no longer use from the device. |
| The standby may still be paired with *device* | Open **Manage fabrics** on the device's page, remove the standby if it is listed, then confirm. |
| The standby was replaced | Confirm to pair your devices with the new standby. Do not confirm if the old one is coming back. |

## Security

- **Protect the access token.** Anyone who has it can unlock your doors through the standby. The same applies to backups of either server.
- **Limit who can sign in to the standby.** Every user account on it can open the Lifeboat page and unlock doors.
- **Consider HTTPS for the standby.** With `http://`, the token, Matter pairing codes and ESPHome keys cross your network unencrypted. With `https://`, Lifeboat verifies the certificate.
- **Keep the standby's Matter server private,** as described under [Requirements](#requirements).

## Limitations

- **Use one main server per standby.** Never start a restored copy of the main server with Lifeboat enabled. The standby would take its reports for those of the real server and miss an outage.
- **ESPHome devices with a local fallback** (`api.connected`) do not switch to it while the standby is connected to them.
- **After a downgrade,** Lifeboat may be unable to read some of its records. It leaves those devices alone until you update again.

Lifeboat cannot alert you if:

- notifications are blocked on the phone, or the app is signed out of the standby;
- the selected notify group contains only phones that no longer exist;
- the standby cannot reach the internet, for example because its DNS server runs on the main server;
- the router is down as well. Put the router and the standby on a UPS to cover power cuts;
- the standby fails together with the main server, for example on the same power strip.

## Troubleshooting

**A Matter device stays at "The standby got no answer from the device".** The standby's pairing may have been removed on the device by hand. Remove the label, wait until the device is gone from **Settings > Devices & services** on the standby, and add the label again.

**Both servers ask whether encryption was removed from an ESPHome device.** This happens when a device was flashed without its key. Confirm on the main server only, and leave the question on the standby unanswered. If you have already confirmed on the standby, it may have set a key of its own that locks out the main server. To clear that key, delete the device on the standby while it is switched on, then reload it on the main server and confirm there.

## Removing Lifeboat

Deleting the integration does not remove the standby's pairings from your Matter devices. To remove those as well:

1. Remove the label from all devices. Deleting the label itself does not unpair anything.
2. Wait until the WLED and ESPHome devices are gone from **Settings > Devices & services** on the standby, and until **Manage fabrics** on each Matter device's page on the main server no longer lists the standby. Lifeboat needs its records for this, so do not delete it earlier.
3. Delete Lifeboat on the standby, then on the main server.

If the standby no longer exists, replace step 2 with the action **Remove orphaned pairing** (`lifeboat.remove_orphaned_pairing`) for each Matter device. If you have already deleted Lifeboat, remove the standby under **Manage fabrics**.

## Development

The unit tests need [uv](https://docs.astral.sh/uv/):

```sh
uv sync
uv run pytest -q
```

The end-to-end test runs two complete Home Assistant installations with simulated devices. It needs a disposable Docker host that you can reach over SSH and that has passwordless sudo. `--fast` shortens the waiting times, and `--esphome` includes ESPHome devices:

```sh
uv run --no-project --with aiohttp --with aiomqtt tests/e2e/run.py --host my-docker-host --fast
```

## License

[MIT](LICENSE)
