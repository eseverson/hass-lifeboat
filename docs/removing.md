# Removing Lifeboat

Deleting the integration does not remove the standby's pairings from your Matter devices. To remove those as well:

1. Remove the label from all devices. Deleting the label itself does not unpair anything.
2. Wait until the WLED and ESPHome devices are gone from **Settings > Devices & services** on the standby, and until **Manage fabrics** on each Matter device's page on the main server no longer lists the standby. Lifeboat needs its records for this, so do not delete it earlier.
3. Delete Lifeboat on the standby, then on the main server.

If you delete Lifeboat only on the main server, the standby keeps the copy of your Zigbee network and its key.

If the standby no longer exists, replace step 2 with the action **Remove orphaned pairing** (`lifeboat.remove_orphaned_pairing`) for each Matter device. If you have already deleted Lifeboat, remove the standby under **Manage fabrics**.
