<h1 align="center"><img src="docs/images/logo.svg" height="110" alt="Lifeboat"></h1>

Lifeboat is a Home Assistant integration that keeps your most important devices under control when your main server goes down.

You run a second, small Home Assistant (the *standby*) on separate hardware, such as a Raspberry Pi. The standby watches the main server, alerts your phone when it stops responding, and has a page with the lights, locks and other devices you labeled as critical. During an outage, it also warns you of water leaks, smoke and gas.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/outage-dark.png">
    <img src="docs/images/outage-light.png" width="320" alt="The Lifeboat page during an outage: a notice that the main server is down, and controls for a lock, a pet feeder and a lamp">
  </picture>
</p>

## What happens in an outage

| Main server | Notification | Sent |
| --- | --- | --- |
| Crashes, or loses power or its network connection | "Home is down" | After 3 minutes |
| Is shut down normally | "Home is down" | After 10 minutes, so a restart goes unnoticed |
| Still responds, but its Lifeboat integration no longer reports | "Lifeboat lost contact with Home" | After 15 minutes |
| Comes back | "Home is back" or "Lifeboat is working again" | Immediately |

"Home" stands for the name of your main server. Tapping a notification opens the **Lifeboat** page on the standby, where you can control the labeled devices. During an outage, the standby also alerts you when a labeled sensor detects water, smoke, gas, carbon monoxide or heat, and again when it is clear.

The standby is not a copy of your main server. It has none of its automations, history or dashboards.

## Supported devices

| Type | Requirements |
| --- | --- |
| Matter | A free pairing slot on the device. Thread devices also need a border router that does not depend on the main server. |
| ESPHome | An encryption key in the device's configuration (`api:` > `encryption:` > `key:`). |
| WLED | None. |
| HomeKit | An accessory on the network that the main server controls through the HomeKit Device integration. |
| MQTT | MQTT discovery, and a broker that keeps running without the main server (see [MQTT failover](docs/mqtt-failover.md)). The same goes for software such as Zigbee2MQTT. |
| Zigbee (ZHA) | A Silicon Labs radio that is connected over the network, not by USB (see [Zigbee](docs/zigbee.md)). |

Z-Wave, Bluetooth, cloud services and other integrations are not supported. See [Limitations](docs/limitations.md) for exceptions within the supported types.

## Requirements

- Home Assistant 2026.12 or later on both servers.
- Separate hardware for the standby, on the same network as your devices.
- The same time zone on both servers, but different names. Matter devices list the standby's pairing under its name.
- For Matter devices, a Matter server of the standby's own that only the standby can reach, because it has no login. In Home Assistant OS, leave the port of the Matter Server app empty, which is the default. Elsewhere, start the server with `--listen-address 127.0.0.1`.

The standby can open your locks and holds the keys of your devices, so protect it like your main server.

## Installation

Install Lifeboat on **both** servers, then restart them.

- **With HACS:** open the menu, choose **Custom repositories**, add `https://github.com/eseverson/hass-lifeboat` with the type **Integration**, and download Lifeboat.
- **By hand:** copy `custom_components/lifeboat` into the `custom_components` folder of your configuration.

## Setup

### 1. Prepare the standby

1. Set the name and time zone under **Settings > System > Home information**, then restart Home Assistant.
2. Add the integrations your devices need: **Matter**, connected to the standby's own Matter server, and **MQTT**. For Zigbee, follow [Prepare the takeover](docs/zigbee.md#prepare-the-takeover) instead of adding ZHA.
3. In the Home Assistant app on your phone, add the standby as another server. This creates a notify action on it, such as `notify.mobile_app_my_phone`.
4. Under **Settings > Devices & services**, add **Lifeboat** and choose **Standby: watches the main server and alerts when it is down**. Select the notify action of each phone, not a notify group: a group does not tell Lifeboat when a phone could not be alerted.
5. Signed in as an administrator, open your profile and create a token under **Security > Long-lived access tokens**.

### 2. Connect the main server

Under **Settings > Devices & services**, add **Lifeboat** and choose **Primary: the main server, which reports to the standby**.

| Field | Value |
| --- | --- |
| **Standby URL** | The address of the standby, such as `http://192.0.2.20:8123`. With `https://`, tokens and device keys are encrypted on their way to the standby. |
| **Standby access token** | The token from the previous step |
| **Label** | `critical`, or a label of your choice. Lifeboat creates it if it does not exist. |
| **This server's address** | The address at which the standby reaches this server directly, not through a proxy, such as `http://192.0.2.10:8123` |
| **Router address** | The IP address of your router, such as `192.0.2.1`. It lets the standby tell an outage of the main server from a problem with its own network, and has to respond on port 53 (DNS). |

To change these settings later, choose **Reconfigure** on the main server or **Configure** on the standby.

### 3. Label your devices

On the main server, add the label `critical` to devices or to individual entities. Labeling a device includes its controls, such as lights, locks and switches, and its safety sensors for water, smoke, gas, carbon monoxide and heat. Other sensors need the label themselves, and cause no alerts. Lifeboat picks up a label within a minute; pairing a Matter device can take a few minutes more.

Sharing the first HomeKit accessory loads Home Assistant's Bluetooth and discovery integrations on the standby, if they are not loaded yet; you can ignore the devices that they discover.

### 4. Check that it works

- **Coverage:** on the main server, open `sensor.lifeboat_coverage` under **Settings > Tools > States**. It shows how many of the labeled devices the standby can control, and the `devices` attribute gives a reason for any that is not covered. Lifeboat repeats this check every day.
- **Alert:** on the main server, run **Send test alert** (`lifeboat.send_test_alert`) under **Settings > Tools > Actions**. Check that it arrives on your phone, tap it, and operate a device on the page. Repeat this whenever you change phones.
- **Zigbee:** [test the takeover](docs/zigbee.md#test-the-takeover). Zigbee devices are not covered before that.

## Updating

Update the standby first, then the main server. This goes for both Home Assistant and Lifeboat: a newer standby can work with an older main server, but not always the other way around. In particular, the standby cannot use a copy of the Zigbee network from a newer version of ZHA.

1. Update the standby while the main server is running, and wait until `sensor.lifeboat_coverage` on the main server shows your devices as covered again.
2. Update the main server.
3. If you have Zigbee devices, [test the takeover](docs/zigbee.md#test-the-takeover) again.

The two servers do not need to run exactly the same version. Lifeboat reports under **Settings > System > Repairs** if the standby falls behind.

## Documentation

- [Zigbee](docs/zigbee.md), and an optional [gate for the radio](docs/zigbee-gate.md)
- [MQTT failover](docs/mqtt-failover.md)
- [Troubleshooting](docs/troubleshooting.md), including the repair issues
- [Limitations](docs/limitations.md)
- [Removing Lifeboat](docs/removing.md)
- [Development](docs/development.md)

## License

[MIT](LICENSE)
