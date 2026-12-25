<h1 align="center"><img src="docs/images/logo.svg" height="110" alt="Lifeboat"></h1>

Lifeboat is a Home Assistant integration that keeps your most important devices under control when your main server goes down.

You run a second, small Home Assistant (the *standby*) on separate hardware, such as a Raspberry Pi. The standby watches the main server, alerts your phone when it stops responding, and has a page with the lights, locks and other devices you labeled as critical. During an outage, it also warns you of water leaks, smoke and gas.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/outage-dark.png">
    <img src="docs/images/outage-light.png" width="320" alt="The Lifeboat page during an outage: a notice that the main server is down, and controls for a lock, a pet feeder and a lamp">
  </picture>
</p>

> [!NOTE]
> Lifeboat is at an early stage. It passes end-to-end tests with simulated devices, and its method of pairing Matter devices has been tried with a real light and a real door lock. The Zigbee takeover has been tried with a real radio (SMLIGHT SLZB-06M) while the main server was shut down for 17 minutes. Lifeboat has not yet been through a crash or a power cut of the main server.

## What happens in an outage

| Main server | Notification | Sent |
| --- | --- | --- |
| Crashes, or loses power or its network connection | "Home is down" | After 3 minutes |
| Is shut down normally | "Home is down" | After 10 minutes, so a restart goes unnoticed |
| Still responds, but its Lifeboat integration no longer reports | "Lifeboat lost contact with Home" | After 15 minutes |
| Comes back | "Home is back" or "Lifeboat is working again" | Immediately |

"Home" stands for the name of your main server. Tapping a notification opens the **Lifeboat** page on the standby. The page asks for confirmation before it unlocks a door or presses a button. Except for Zigbee devices, it also works while the main server is running.

During an outage, the standby also alerts you when a labeled safety sensor detects water, smoke, gas, carbon monoxide or heat ("Water detected: Kitchen Sink"), and again when the sensor has been clear for a minute ("No more water: Kitchen Sink"). If a sensor turns on before the standby has noticed the outage, its alert arrives together with "Home is down". A sensor that was already on before the outage causes no alert. Zigbee sensors differ, see [What to expect](#what-to-expect).

The standby is not a copy of your main server. It has none of its automations, history or dashboards.

The standby does not offer firmware updates for your devices. Install them from the main server.

## Supported devices

| Type | Requirements |
| --- | --- |
| Matter | A free pairing slot on the device. Thread devices also need a border router that does not depend on the main server. |
| ESPHome | An encryption key in the device's configuration (`api:` > `encryption:` > `key:`). |
| WLED | None. |
| MQTT | MQTT discovery, and a broker that keeps running without the main server (see [MQTT failover](docs/mqtt-failover.md)). The same goes for software such as Zigbee2MQTT. |
| Zigbee (ZHA) | A Silicon Labs radio that is connected over the network, not by USB (see [Zigbee](#zigbee)). |

Other integrations, such as Z-Wave, Bluetooth and cloud services, are not supported. There are a few exceptions within the supported types:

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
4. For Zigbee devices, follow [Prepare the takeover](#prepare-the-takeover).
5. In the Home Assistant app on your phone, add the standby as another server. This creates a notify action on it, such as `notify.mobile_app_my_phone`.
6. Under **Settings > Devices & services**, add **Lifeboat** and choose **Standby: watches the main server and alerts when it is down**. Select the **Notify actions** to alert. Choose the action of each phone, not a notify group: a group does not tell Lifeboat when a phone could not be alerted. The optional **Away hint** is added to the alert, for example "Away from home? Turn on the VPN first."
7. Signed in as an administrator, open your profile and create a token under **Security > Long-lived access tokens**.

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

On the main server, add the label `critical` to devices or to individual entities. Labeling a device includes all its lights, locks, switches, covers, fans, climate controls, buttons and valves, and its safety sensors for water, smoke, gas, carbon monoxide and heat. Other sensors, such as door or temperature sensors, need the label themselves. They appear on the page but cause no alerts. Lifeboat picks up a label within a minute; pairing a Matter device can take a few minutes more.

### 4. Check the coverage

On the main server, open `sensor.lifeboat_coverage` under **Settings > Tools > States**. The state is the number of devices the standby can control, and the `total` attribute is the number of devices you labeled. The `devices` attribute lists each of them, with a `reason` for any that is not covered.

Lifeboat repeats this check every day. It only reads from your devices and never operates them. Matter, ESPHome and WLED devices have to answer the standby (`live`); for MQTT devices, the standby has to have their state from the broker (`mirrored`); for Zigbee devices, a [takeover](#test-the-takeover) has to have worked (`prepared`).

### 5. Test the alert

On the main server, run **Send test alert** (`lifeboat.send_test_alert`) under **Settings > Tools > Actions**. The action succeeds as soon as the notification has been accepted for delivery, so check that it arrives on your phone. Then tap it and operate a device on the page.

Repeat the test whenever you change phones, after selecting the new notify action on the standby.

## Zigbee

A Zigbee radio can serve only one server at a time. The standby therefore keeps a copy of the main server's Zigbee network and uses the radio only while the main server is down. When the main server returns, the standby lets go of the radio within seconds, and Zigbee works on the main server again without your help.

### Prepare the takeover

1. On the main server, open **Settings > Connectivity > Zigbee > Network information**. The takeover works if the **Radio type** is `ezsp` and the **Serial port** starts with `socket://`, followed by the address of the radio.
2. If the radio only accepts connections from certain addresses, add the address of the standby.
3. Make sure that both servers have the same **Country** under **Settings > System > Home information**. ZHA sets the transmit power of the radio by it.
4. If `configuration.yaml` on the main server has a `zha:` section, copy it to the standby together with your custom quirk files, then restart the standby. Lifeboat does not copy these.

Do not set up or enable ZHA on the standby yourself. When you label the first Zigbee device, Lifeboat adds ZHA there within a few minutes and leaves it disabled until it is needed. It takes up about 80 MB of memory. The standby cannot have a Zigbee network of its own.

If Zigbee devices already have the label from before Lifeboat supported them, updating Lifeboat on both servers is enough: it then copies the network, including its key, and prepares the takeover by itself. If you do not want that, remove the label from these devices first.

Update Home Assistant on the standby along with the main server. It cannot use a copy from a newer version of ZHA.

Optionally, a [gate](docs/zigbee-gate.md) in front of the radio makes sure that the two servers never use it at the same time.

### Test the takeover

A Zigbee device counts as covered only after a takeover has worked for it, either in this test or in a real outage. Run the test once you have labeled your devices, and again after you change your quirks, the radio or its address.

On the main server, signed in as an administrator, run **Test Zigbee takeover** (`lifeboat.test_zigbee_takeover`) under **Settings > Tools > Actions**. The standby takes over the radio, checks the devices and gives the radio back. **Zigbee does not work on the main server in the meantime,** for up to 5 minutes plus the time that ZHA needs to start again. Do not reload or enable ZHA there yourself while the test is running. Nothing is switched, but you get an alert for each Zigbee safety sensor that is on. If a leak begins during the test, only the standby alerts you, and automations on the main server do not react to it. The response lists the labeled Zigbee devices, with a reason for any that did not work. It also has a `warning` if ZHA is not running again on the main server. Battery-powered devices sleep most of the time, so the test only checks that the standby has them.

A successful takeover counts for 90 days. After that, or when the copy on the standby is 3 hours old, the devices are no longer covered, and Lifeboat reports this under Repairs.

### What to expect

- **While the main server is running,** the page only lists the names of the Zigbee devices, at the bottom.
- **The takeover** begins about 3 minutes after a crash, or 10 minutes after a normal shutdown, and is complete once ZHA has started on the standby. Until then, Zigbee does not work at all, and the page lists the devices under "Not available yet".
- **States** are from the copy until the device reports again, even that of a lock. The copy is renewed every hour, and within about a minute after you add or remove a device. A device added after the last copy is missing during an outage. The page says when the copy was made, and warns you if that was more than a day ago.
- **Alerts** are sent for every Zigbee safety sensor that shows as on after the takeover, even if it was already on before the outage or has cleared since the copy was made. A leak that begins between the crash and the takeover is missed until the sensor reports it again. If the standby restarts during the outage, "No more water" may not be sent.
- **If the standby cannot use the radio,** the page shows the reason after three attempts at the latest, and the standby tries again every 15 minutes. It stops trying after three failures, whether ZHA did not start or lost the radio, because something else may be using the radio. Attempts that get no connection do not count. Make sure that the main server is really down, then press **Try again** on the page. The action `lifeboat.retry_zigbee_takeover` on the standby does the same.
- **While the standby has the radio,** do not add or remove devices in ZHA there, change the channel or restore a backup. Nothing is copied back to the main server. If the channel or other network settings have changed, ZHA does not start there until you have decided under **Settings > System > Repairs** which settings to use.
- **After the outage,** battery-powered sensors show their old state on the main server until they report again.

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
| The standby may still be using the Zigbee radio | Wait a few minutes. Lifeboat asks the standby again every minute. If the issue stays, restart Home Assistant on the standby. |
| The standby may still have a copy of the Zigbee network | Follow the reason given in the issue. Lifeboat tries again every 10 minutes. |

## Security

- **Protect the access token.** Anyone who has it can unlock your doors through the standby. The same applies to backups of either server.
- **Limit who can sign in to the standby.** Every user account on it can open the Lifeboat page and unlock doors.
- **Consider HTTPS for the standby.** With `http://`, the token, Matter pairing codes, ESPHome keys and the Zigbee network key cross your network unencrypted. With `https://`, Lifeboat verifies the certificate.
- **Keep the standby's Matter server private,** as described under [Requirements](#requirements).
- **The standby holds your Zigbee network key** if you label Zigbee devices. Anyone who has the key can join the network and control its devices. The key is stored in a file that only the system user running Home Assistant can read, and is part of the standby's backups. Lifeboat deletes the file when no Zigbee device has the label anymore. ZHA's options are copied as well, including the master code for alarm control panels if you have set one.

## Limitations

- **Use one main server per standby.** Never start a restored copy of the main server with Lifeboat enabled. The standby would take its reports for those of the real server and miss an outage.
- **ESPHome devices with a local fallback** (`api.connected`) do not switch to it while the standby is connected to them.
- **If the main server hangs but its web port still answers,** or if it starts in recovery mode, Lifeboat only reports that it lost contact, after 15 minutes. The standby then sends no alerts about water, smoke or gas and does not take over the Zigbee radio.
- **After a downgrade,** Lifeboat may be unable to read some of its records. It leaves those devices alone until you update again.

Lifeboat cannot alert you if:

- notifications are blocked on the phone, or the app is signed out of the standby;
- you selected a notify group, and its phones no longer exist or reject the alert;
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

If you delete Lifeboat only on the main server, the standby keeps the copy of your Zigbee network and its key.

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
