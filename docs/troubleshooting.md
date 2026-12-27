# Troubleshooting

## Coverage

`sensor.lifeboat_coverage` on the main server shows how many of the labeled devices the standby can control. Its `total` attribute is the number of devices you labeled, and `devices` lists each of them, with a `reason` for any that is not covered. The `evidence` says how Lifeboat knows:

| Evidence | Devices | Meaning |
| --- | --- | --- |
| `live` | Matter, ESPHome, WLED, HomeKit | The device has answered the standby. |
| `mirrored` | MQTT | The standby has the state of the device from the broker. |
| `prepared` | Zigbee | A [takeover](zigbee.md#test-the-takeover) has worked for the device. |

`standby_home_assistant` and `standby_lifeboat` are the versions that the standby runs.

The check only reads from your devices and never operates them.

## Repair issues

Lifeboat reports problems under **Settings > System > Repairs** on the main server. Only the first issue in this table appears on the standby.

| Issue | What to do |
| --- | --- |
| Nobody is told about an outage | Select a notify action under **Configure** on the standby. |
| The standby cannot be reached | Check that the standby and its Lifeboat integration are running. If Home Assistant also asks you to sign in to the standby again, enter a new token. Appears after 10 minutes. |
| The standby watches another server | To use the standby for this server, choose **Reconfigure** in Lifeboat and confirm that the other server is replaced. Otherwise delete Lifeboat here. |
| Outage alerts may not work | Correct the setting named in the issue. Appears after 15 minutes. If you ignore the issue, new problems stay hidden until all are corrected or the main server restarts. |
| The standby runs an incompatible version | Update the older of the two Lifeboat installations. Outages are still detected. |
| Home Assistant on the standby is out of date | Update it. Appears when the standby has been at least one monthly release behind the main server for 14 days. |
| Lifeboat on the standby is out of date | Update it, then restart the standby. |
| *Device* may not work from the standby | Follow the reason given in the issue. Appears when a device that was covered has not been for 15 minutes. |
| The standby is no longer kept up to date | Update Lifeboat if there is a newer version, and restart Home Assistant. Otherwise [report it](https://github.com/eseverson/hass-lifeboat/issues) with the error from the log. Outages are still detected. |
| The label "critical" does not exist | Create it again and label your devices. Nothing is unpaired in the meantime. |
| Some shared devices do not have the new label | Label them, or confirm that they should be unpaired. |
| *Device* has only one free pairing slot | Confirm that the standby may use it, or remove another controller from the device. |
| *Device* has no free pairing slot | Remove a controller you no longer use from the device. |
| The standby may still be paired with *device* | Open **Manage fabrics** on the device's page, remove the standby if it is listed, then confirm. |
| The standby still has access to some devices | Switch on the devices named in the issue, and check that the standby is running. Lifeboat tries again every 10 minutes. Appears when a device could not be taken back for 15 minutes after its label was removed. |
| The standby was replaced | Confirm to share your devices with the new standby, and switch the old one off if it is still running. Do not confirm if the old one is coming back. Devices that are switched off keep the pairing with the old one until they are back. |
| The standby may still be using the Zigbee radio | Wait a few minutes. Lifeboat asks the standby again every minute. If the issue stays, restart Home Assistant on the standby. |
| The standby may still have a copy of the Zigbee network | Follow the reason given in the issue. Lifeboat tries again every 10 minutes. |

## No alert arrives

Lifeboat cannot alert you if:

- notifications are blocked on the phone, or the app is signed out of the standby;
- you selected a notify group, and its phones no longer exist or reject the alert;
- the standby cannot reach the internet, for example because its DNS server runs on the main server;
- the router is down as well. Put the router and the standby on a UPS to cover power cuts;
- the standby fails together with the main server, for example on the same power strip.

## Devices

### A Matter device stays at "The standby got no answer from the device"

The standby's pairing may have been removed on the device by hand. Remove the label, wait until the device is gone from **Settings > Devices & services** on the standby, and add the label again.

### The standby has its own HomeKit entry for an accessory

Do not simply delete an entry that Lifeboat did not create. If the standby was made from a backup of the main server, the entry is a copy, and deleting it unpairs the accessory from the main server. Switch the accessory off or disconnect it from the network first. Then delete the entry on the standby and switch the accessory on again. Lifeboat adds an entry of its own within about 10 minutes.

### A HomeKit accessory shows "Failed to unload" on the standby

Restart Home Assistant on the standby. This happens if you reload or disable the entry there by hand while the accessory rejects the standby's pairing.

### The log of the standby shows `TransportNotSupportedError`

Home Assistant logs this error each time Lifeboat removes a HomeKit accessory from the standby. It is harmless.

### Both servers ask whether encryption was removed from an ESPHome device

This happens when a device was flashed without its key. Confirm on the main server only, and leave the question on the standby unanswered. If you have already confirmed on the standby, it may have set a key of its own that locks out the main server. To clear that key, delete the device on the standby while it is switched on, then reload it on the main server and confirm there.
