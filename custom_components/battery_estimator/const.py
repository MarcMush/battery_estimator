"""Constants for the Battery Estimator integration."""

from __future__ import annotations

DOMAIN = "battery_estimator"

STORAGE_VERSION = 1
STORAGE_KEY_PREFIX = f"{DOMAIN}.state"

# Configuration keys.
CONF_BATTERY_ENTITY = "battery_entity"
CONF_CHARGING_ENTITY = "charging_entity"
CONF_TRACKING_STATUS_ENTITY = "tracking_status_entity"
CONF_TRACKING_MODE_ENTITY = "tracking_mode_entity"
CONF_LIVE_TRACKING_ENTITY = "live_tracking_entity"
CONF_SIGNAL_ENTITY = "signal_entity"
CONF_IMPORT_HISTORY = "import_history"

CONF_UPDATE_INTERVAL = "update_interval"
CONF_USE_SIGNAL = "use_signal"
CONF_USE_FIND = "use_find"
CONF_HALF_LIFE_DAYS = "half_life_days"

DEFAULT_UPDATE_INTERVAL = 60
DEFAULT_USE_SIGNAL = True
DEFAULT_USE_FIND = True
DEFAULT_HALF_LIFE_DAYS = 14.0
DEFAULT_IMPORT_HISTORY = True
# Upper bound for Recorder import; the actual window follows purge_keep_days.
MAX_IMPORT_DAYS = 30

MIN_UPDATE_INTERVAL = 30
MAX_UPDATE_INTERVAL = 600

# Entity-discovery suffixes, most specific first.
COMPANION_SUFFIXES = {
    CONF_CHARGING_ENTITY: ("charging_status", "battery_charging", "charging"),
    CONF_TRACKING_STATUS_ENTITY: (
        "live_tracking_status",
        "tracking_status",
    ),
    CONF_TRACKING_MODE_ENTITY: ("live_tracking_mode", "tracking_mode"),
    CONF_LIVE_TRACKING_ENTITY: ("live_tracking", "tracking_active"),
    CONF_SIGNAL_ENTITY: ("signal_strength",),
}
