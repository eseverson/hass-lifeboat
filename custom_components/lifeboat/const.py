"""Constants for Lifeboat."""

from typing import Final

DOMAIN: Final = "lifeboat"
DEFAULT_LABEL: Final = "critical"
DASHBOARD_PATH: Final = "/lifeboat"
# The page refers to the sensor by this ID.
PRIMARY_SENSOR: Final = "binary_sensor.lifeboat_primary"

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

# In seconds.
EVALUATE_INTERVAL: Final = 15
NOTIFY_RETRY: Final = 60
# A call that hangs would otherwise block its retries for good.
NOTIFY_TIMEOUT: Final = 60

# The router is checked on its DNS port.
ROUTER_PORT: Final = 53
