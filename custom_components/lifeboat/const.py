"""Constants for Lifeboat."""

from datetime import timedelta
from typing import Final

DOMAIN: Final = "lifeboat"
DEFAULT_LABEL: Final = "critical"
DASHBOARD_PATH: Final = "/lifeboat"
# The page refers to the sensor by this ID.
PRIMARY_SENSOR: Final = "binary_sensor.lifeboat_primary"
# On the primary.
COVERAGE_SENSOR: Final = "sensor.lifeboat_coverage"
# The action behind the page's "Try again" button.
RETRY_ZIGBEE_TAKEOVER: Final = "retry_zigbee_takeover"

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
# The same for a device that could not be released, which has no label any more and so is not in the coverage.
RELEASE_REPORTED_AFTER: Final = 900

# Why a device is not covered, as either role may have to say it.
REASON_NO_MATTER: Final = "Matter is not running on the standby"
REASON_NO_TEST: Final = "The standby could not test the device"
REASON_NO_ANSWER: Final = "The standby got no answer from the device"
REASON_UPDATE: Final = "Update Lifeboat on the standby"
# If what deals with devices could not be loaded there. The first is the code of the error.
ERROR_NOT_STARTED: Final = "not_started"
REASON_NOT_STARTED: Final = "Lifeboat could not start what controls devices on the standby: see the log there"
REASON_STARTING: Final = "Home Assistant is still starting on the standby"
# The code of the error for a server other than the one that the standby watches.
ERROR_OTHER_PRIMARY: Final = "other_primary"
# These two are also on the standby's page.
REASON_NO_RADIO: Final = "Lifeboat could not start what takes over the Zigbee radio on the standby: see the log there"
REASON_NO_COPY: Final = "The standby has no usable copy of the Zigbee network"

# How long the standby has to find the same thing wrong with its alerts until the user is told, in seconds. Right after its start, the action of a phone can still be missing.
ALERT_REPORTED_AFTER: Final = 900

# How long Home Assistant on the standby has to be a release behind until the user is told, in seconds, and how often to look.
HA_BEHIND_REPORTED_AFTER: Final = 1209600
VERSIONS_INTERVAL: Final = timedelta(hours=1)

# In seconds.
EVALUATE_INTERVAL: Final = 15
NOTIFY_RETRY: Final = 60
# A call that hangs would otherwise block its retries for good.
NOTIFY_TIMEOUT: Final = 60

# A little more than the standby gives each action.
TEST_ALERT_TIMEOUT: Final = 75

# The router is checked on its DNS port.
ROUTER_PORT: Final = 53

# The copy of the primary's Zigbee network, in seconds: how often it is made, and how long after a change, because ZHA writes its database at most every 30 s.
ZIGBEE_COPY_INTERVAL: Final = 3600
ZIGBEE_COPY_DELAY: Final = 40
# How often to look whether the network has other settings, which nothing announces. Together with the delay, that is less than a minute.
ZIGBEE_LOOK_INTERVAL: Final = 15
# Each copy wears the standby's storage. After this many copies within this many seconds because of changes, the next change waits until the pause after the last copy is over. A new connection gets no copy during the pause.
ZIGBEE_CHANGE_COPIES: Final = 3
ZIGBEE_CHANGE_PERIOD: Final = 1800
ZIGBEE_COPY_PAUSE: Final = 600
# For how long a copy counts for the coverage, and for how long a takeover that worked does.
ZIGBEE_COPY_VALID_FOR: Final = 10800
ZIGBEE_PROVEN_FOR: Final = 7776000
# In characters, as sent. Home Assistant accepts messages of up to 4 MB.
ZIGBEE_COPY_MAX: Final = 3500000

# The Zigbee radio on the standby, in seconds: how often to look whether the primary is back, and when to try again after a failure, the last one repeatedly.
RADIO_CHECK_INTERVAL: Final = 5
RADIO_RETRIES: Final = (60, 300, 900)
# How often it can be lost in one outage until the standby gives up, and how long it has to be held for that count to start again.
RADIO_LOSSES: Final = 3
RADIO_SETTLED_AFTER: Final = 1800
# How long the primary's port has to stay closed before the standby takes the radio again after letting go of it.
QUIET_BEFORE_RETAKE: Final = 180
# A silent connection to the radio comes before ZHA's: how long it is held, and how long the radio then has to notice that it is gone. If the radio closes it sooner than the third, or refuses it, nobody was disturbed. A gate in front of a radio that is off needs up to half a second for that, and this computer may be busy. A ZHA that has lost the radio needs more than a second to connect again.
RADIO_PROBE: Final = 2
RADIO_PAUSE: Final = 1
RADIO_REFUSED_WITHIN: Final = 0.8
# In a takeover test, the primary has only just let go of the radio. How long the standby goes on trying if its connection is closed at once, because a gate or the radio may not have noticed yet.
RADIO_FREED_WITHIN: Final = 5
# How long ZHA can take to start. On a small computer that is much longer than the 7 s it takes on a large one.
RADIO_TAKE_LIMIT: Final = 120
# How long Lifeboat waits for ZHA to stop when it is unloaded itself.
RADIO_STOP_LIMIT: Final = 30
# Handing the radio back, in seconds: how long the standby has to let go of it until it answers that it could not, how long the primary waits for the answer, and when it asks again after such an answer.
RADIO_FREE_LIMIT: Final = 60
RADIO_FREE_TIMEOUT: Final = 75
RADIO_ASK_AGAIN: Final = 60
# For how long after the answer the primary reloads its ZHA if that starts to wait for the radio. In that time, the standby does not take the radio again.
RADIO_RELOAD_WITHIN: Final = 120
# The takeover test, in seconds. The standby ends it before the primary gives up.
ZIGBEE_TEST_LIMIT: Final = 300
ZIGBEE_TEST_STANDBY_LIMIT: Final = 240
# How long the standby's answer can take to arrive before the primary starts its ZHA by itself.
ZIGBEE_TEST_MARGIN: Final = 10
# How often the standby looks who has answered, and how often it asks the devices that have not. The first time, ZHA has asked most of them by itself.
ZIGBEE_TEST_LOOK: Final = 1
ZIGBEE_TEST_ASK: Final = 10

# The device classes of the binary sensors that are announced during an outage.
SAFETY_CLASSES: Final = frozenset({"moisture", "smoke", "gas", "carbon_monoxide", "heat"})
# How long one of them has to be off until that is announced, in seconds. If it turns on again before that, it is still the same alarm.
SAFETY_CLEAR_AFTER: Final = 60
