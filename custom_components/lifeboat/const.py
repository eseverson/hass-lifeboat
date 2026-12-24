"""Constants for Lifeboat."""

from typing import Final

DOMAIN: Final = "lifeboat"
DEFAULT_LABEL: Final = "critical"
DASHBOARD_PATH: Final = "/lifeboat"
# The page refers to the sensor by this ID.
PRIMARY_SENSOR: Final = "binary_sensor.lifeboat_primary"
# On the primary.
COVERAGE_SENSOR: Final = "sensor.lifeboat_coverage"

# Both instances speak this; they may be months apart, so it only changes on an incompatible change.
PROTOCOL: Final = 1

# All in seconds.
HEARTBEAT_INTERVAL: Final = 30
DOWN_AFTER: Final = 180
# A primary that announced its shutdown is probably restarting or updating.
GRACE_AFTER_GOODBYE: Final = 600
# After a power cut the standby boots well before the primary does.
STARTUP_GRACE: Final = 600
LINK_BROKEN_AFTER: Final = 900

CONF_ROLE: Final = "role"
ROLE_STANDBY: Final = "standby"
ROLE_PRIMARY: Final = "primary"
CONF_NOTIFY_ACTIONS: Final = "notify_actions"
CONF_AWAY_HINT: Final = "away_hint"
CONF_LABEL: Final = "label"
# Where the standby reaches the primary.
CONF_ADDRESS: Final = "address"
CONF_ROUTER_HOST: Final = "router_host"

# The primary's side of the link, in seconds.
CALL_TIMEOUT: Final = 30
# Home Assistant may be stopping, so it cannot wait long.
GOODBYE_TIMEOUT: Final = 5
CLOSE_TIMEOUT: Final = 1
RECONNECT_FIRST: Final = 5
RECONNECT_MAX: Final = 60
# After a rejected token.
AUTH_RETRY: Final = 3600
UNREACHABLE_AFTER: Final = 600

# When the primary compares the labeled devices with what the standby has, in seconds. The first is how long the registries have to be quiet.
CHANGE_DELAY: Final = 10
# If they never are, it waits no longer than this: a label has to count within a minute.
CHANGE_LIMIT: Final = 45
RUN_INTERVAL: Final = 86400
# After a failed pairing, and after a run that had to leave something undone.
RETRY_AFTER: Final = 600
# How many times a failed pairing is retried after RETRY_AFTER; from then on after RUN_INTERVAL.
QUICK_RETRIES: Final = 3

# When the standby is asked again for entities it has not created yet, in seconds. It needs a moment after a pairing; after that many quick tries, RETRY_AFTER.
MISSING_RETRY: Final = 30
MISSING_QUICK_RETRIES: Final = 5

# Matter, in seconds. Pairing took up to 39 s, but the search for the device alone can take 3 minutes.
PAIRING_TIMEOUT: Final = 300
# The standby answers before the primary gives up.
COMMISSION_TIMEOUT: Final = 285
# Within what is left of that: which pairing of the device is the standby's.
INDEX_TIMEOUT: Final = 10
# One call to the Matter server; a battery-powered device can be slow to answer.
MATTER_TIMEOUT: Final = 60
RELEASE_TIMEOUT: Final = 75
# How long a device has to answer the standby's test. A lock that sleeps can take several seconds.
TEST_TIMEOUT: Final = 20

# WLED and ESPHome, in seconds. Installing what an integration needs can take minutes on a small computer. The standby answers before the primary gives up.
ENTRY_TIMEOUT: Final = 300
SETUP_TIMEOUT: Final = 285

# When the primary has a device tested, in seconds: daily, after a failure once after RETRY_AFTER, and then like this until it works.
TEST_FAILED_RETRY: Final = 3600
# How long a successful test counts.
TEST_VALID_FOR: Final = 172800
# How long a device has to be without coverage until the user is told. Longer than RETRY_AFTER, so that a second test comes first.
LOSS_REPORTED_AFTER: Final = 900

# Why a device is not covered, as either role may have to say it.
REASON_NO_MATTER: Final = "Matter is not running on the standby"
REASON_UPDATE: Final = "Update Lifeboat on the standby"
REASON_STARTING: Final = "Home Assistant is still starting on the standby"

# How long the standby has to find the same thing wrong with its alerts until the user is told, in seconds. Right after its start, the action of a phone can still be missing.
ALERT_REPORTED_AFTER: Final = 900

# In seconds.
EVALUATE_INTERVAL: Final = 15
NOTIFY_RETRY: Final = 60
# A call that hangs would otherwise block its retries for good.
NOTIFY_TIMEOUT: Final = 60

# A little more than the standby gives each action.
TEST_ALERT_TIMEOUT: Final = 75

# The router is checked on its DNS port.
ROUTER_PORT: Final = 53
