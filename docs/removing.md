# Removing Lifeboat

Deleting the integration does not remove the standby's pairings from your Matter devices or HomeKit accessories. To remove those as well:

1. Check that all HomeKit accessories that have or had the label are available on the main server. Lifeboat cannot remove the standby's pairing from one that is not, even though that accessory still disappears from the standby. If you have to switch one on, wait 15 minutes, because Lifeboat tries again only every 10 minutes.
2. Remove the label from all devices. Deleting the label itself does not unpair anything.
3. Wait until the WLED, ESPHome and HomeKit devices that Lifeboat added are gone from **Settings > Devices & services** on the standby, and until **Manage fabrics** on each Matter device's page on the main server no longer lists the standby. Lifeboat needs its records for this, so do not delete it earlier. If something cannot be removed, **Settings > System > Repairs** on the main server names the device after 15 minutes. Other HomeKit entries stay on the standby; [do not simply delete them](troubleshooting.md#the-standby-has-its-own-homekit-entry-for-an-accessory).
4. Delete Lifeboat on the standby, then on the main server.

If you delete Lifeboat only on the main server, the standby keeps the copy of your Zigbee network and its key.

If the standby no longer exists, run the action **Remove orphaned pairing** (`lifeboat.remove_orphaned_pairing`) for each Matter and HomeKit device instead of step 3. For devices behind a bridge, choose the bridge.

If you have already deleted Lifeboat:

- **Matter:** remove the standby under **Manage fabrics**.
- **HomeKit:** Home Assistant does not list the pairings of an accessory.
  - If the standby was not reinstalled and Lifeboat was never deleted there, add Lifeboat again on the main server with the same standby. Label the accessories, wait until they are [covered](troubleshooting.md#coverage), and follow the steps above.
  - Otherwise, have the HomeKit pairing code of each accessory ready. Then delete the accessory on the main server while it is switched on, which removes all of its pairings, and pair it again.
