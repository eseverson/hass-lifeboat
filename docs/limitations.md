# Limitations

## Devices

- **ESPHome:** Bluetooth proxies, voice assistants, Z-Wave and serial adapters, and devices that open the connection to Home Assistant themselves are refused, because the standby could take them away from the main server.
- **MQTT:** entities added in YAML or by hand do not appear on the standby.
- **HomeKit** means accessories that are paired with Home Assistant, not Apple Home or Siri. Those that are connected over Bluetooth or Thread are not supported.
- **HomeKit bridges** give the standby access to everything behind them, although its page shows only what you labeled.
- **HomeKit accessories that are switched off** when you delete them on the main server keep the standby's pairing until you reset them.
- **Locks that need a code:** set a **Default code** for the lock entity on the standby. The page cannot ask for one.
- **Firmware updates** are not offered on the standby. Install them from the main server.
- **ESPHome devices with a local fallback** (`api.connected`) do not switch to it while the standby is connected to them.
- **Zigbee devices** can only be controlled from the standby while the main server is down. See [What to expect](zigbee.md#what-to-expect).

## Outages

- **Without a router address,** the standby reports the main server as down whenever it loses its own connection. If the router does not respond, the standby reports no outage.
- **A safety sensor that was already on before the outage** causes no alert, unless it is a Zigbee sensor.
- **If the main server hangs but its web port still answers,** or if it starts in recovery mode, Lifeboat only reports that it lost contact, after 15 minutes. The standby then sends no alerts about water, smoke or gas and does not take over the Zigbee radio.

## Servers

- **Do not share one Matter server between the two.** Lifeboat refuses this, because releasing a device would unpair it from your main server.
- **Keep the clock of the standby correct.** ESPHome devices can take the time from either server.
- **A standby watches one main server.** It refuses any other until you confirm that it replaces the first one.
- **Never start a restored copy of the main server with Lifeboat enabled.** The standby cannot tell the two apart, so while one of them runs, it does not notice that the other is down. Lifeboat reports this under **Settings > System > Repairs** after 15 minutes.
- **If the standby was made from a backup of the main server,** never simply delete the HomeKit entries that came with it. This unpairs the accessories from the main server. See [how to delete them safely](troubleshooting.md#the-standby-has-its-own-homekit-entry-for-an-accessory).
- **After a downgrade,** Lifeboat may be unable to read some of its records. It leaves those devices alone until you update again.
