# Zigbee

A Zigbee radio can serve only one server at a time. The standby therefore keeps a copy of the main server's Zigbee network and uses the radio only while the main server is down. When the main server returns, the standby lets go of the radio within seconds, and Zigbee works on the main server again without your help.

## Prepare the takeover

1. On the main server, open **Settings > Connectivity > Zigbee > Network information**. The takeover works if the **Radio type** is `ezsp` and the **Serial port** starts with `socket://`, followed by the address of the radio.
2. If the radio only accepts connections from certain addresses, add the address of the standby.
3. Make sure that both servers have the same **Country** under **Settings > System > Home information**. ZHA sets the transmit power of the radio by it.
4. If `configuration.yaml` on the main server has a `zha:` section, copy it to the standby together with your custom quirk files, then restart the standby. Lifeboat does not copy these.

Do not set up or enable ZHA on the standby yourself. When you label the first Zigbee device, Lifeboat adds ZHA there within a few minutes and leaves it disabled until it is needed. It takes up about 80 MB of memory. The standby cannot have a Zigbee network of its own.

The copy includes the key of your Zigbee network and ZHA's options, such as the master code for alarm control panels. It is stored in a file that only the system user running Home Assistant can read, and is part of the standby's backups. Lifeboat deletes it when no Zigbee device has the label anymore.

If Zigbee devices already have the label from before Lifeboat supported them, updating Lifeboat on both servers is enough: it then copies the network and prepares the takeover by itself. If you do not want that, remove the label from these devices first.

Keep Home Assistant up to date on both servers, and [update the standby first](../README.md#updating). It cannot use a copy from a newer version of ZHA.

Optionally, a [gate](zigbee-gate.md) in front of the radio makes sure that the two servers never use it at the same time.

## Test the takeover

A Zigbee device counts as covered only after a takeover has worked for it, either in this test or in a real outage. Run the test once you have labeled your devices, and again after you change your quirks, the radio or its address. It is also a good idea after an update of Home Assistant on the standby, which can bring a new version of ZHA: Lifeboat does not ask for a new test then.

On the main server, signed in as an administrator, run **Test Zigbee takeover** (`lifeboat.test_zigbee_takeover`) under **Settings > Tools > Actions**. The standby takes over the radio, checks the devices and gives the radio back. **Zigbee does not work on the main server in the meantime,** for up to 5 minutes plus the time that ZHA needs to start again. Do not reload or enable ZHA there yourself while the test is running. Nothing is switched, but you get an alert for each Zigbee safety sensor that is on. If a leak begins during the test, only the standby alerts you, and automations on the main server do not react to it. The response lists the labeled Zigbee devices, with a reason for any that did not work. It also has a `warning` if ZHA is not running again on the main server. Battery-powered devices sleep most of the time, so the test only checks that the standby has them.

A successful takeover counts for 90 days. After that, or when the copy on the standby is 3 hours old, the devices are no longer covered, and Lifeboat reports this under Repairs.

## What to expect

- **While the main server is running,** the page only lists the names of the Zigbee devices, at the bottom.
- **The takeover** begins about 3 minutes after a crash, or 10 minutes after a normal shutdown, and is complete once ZHA has started on the standby. Until then, Zigbee does not work at all, and the page lists the devices under "Not available yet".
- **States** are from the copy until the device reports again, even that of a lock. The copy is renewed every hour, and within about a minute after you add or remove a device. A device added after the last copy is missing during an outage. The page says when the copy was made, and warns you if that was more than a day ago.
- **Alerts** are sent for every Zigbee safety sensor that shows as on after the takeover, even if it was already on before the outage or has cleared since the copy was made. A leak that begins between the crash and the takeover is missed until the sensor reports it again. If the standby restarts during the outage, "No more water" may not be sent.
- **If the standby cannot use the radio,** the page shows the reason after three attempts at the latest, and the standby tries again every 15 minutes. It stops trying after three failures, whether ZHA did not start or lost the radio, because something else may be using the radio. Attempts that get no connection do not count. Make sure that the main server is really down, then press **Try again** on the page. The action `lifeboat.retry_zigbee_takeover` on the standby does the same.
- **While the standby has the radio,** do not add or remove devices in ZHA there, change the channel or restore a backup. Nothing is copied back to the main server. If the channel or other network settings have changed, ZHA does not start there until you have decided under **Settings > System > Repairs** which settings to use.
- **After the outage,** battery-powered sensors show their old state on the main server until they report again.
