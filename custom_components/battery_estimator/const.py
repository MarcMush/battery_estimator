"""Constants for the Battery Estimator integration."""

from __future__ import annotations

DOMAIN = "battery_estimator"

STORAGE_VERSION = 1
STORAGE_KEY_PREFIX = f"{DOMAIN}.state"

# Configuration keys.
CONF_BATTERY_ENTITY = "battery_entity"
CONF_CHARGING_ENTITY = "charging_entity"
CONF_INFLUENCING_ENTITIES = "influencing_entities"
CONF_IMPORT_HISTORY = "import_history"

CONF_UPDATE_INTERVAL = "update_interval"
CONF_HALF_LIFE_DAYS = "half_life_days"

DEFAULT_UPDATE_INTERVAL = 60
DEFAULT_HALF_LIFE_DAYS = 14.0
DEFAULT_IMPORT_HISTORY = True
# Upper bound for Recorder import; the actual window follows purge_keep_days.
MAX_IMPORT_DAYS = 30

MIN_UPDATE_INTERVAL = 30
MAX_UPDATE_INTERVAL = 600

# Entity-discovery suffixes, most specific first.
CHARGING_SUFFIXES = ("charging_status", "battery_charging", "charging")
TRACKING_STATUS_SUFFIXES = ("live_tracking_status", "tracking_status")
TRACKING_MODE_SUFFIXES = ("live_tracking_mode", "tracking_mode")
PHONE_HOME_CADENCE_SUFFIXES = ("phone_home_cadence", "gps_mode")
SIGNAL_STRENGTH_SUFFIXES = ("signal_strength",)

# Older config entries stored fixed companion fields. Keep reading them so an
# existing setup still works after the move to a flexible influence list.
LEGACY_TRACKING_KEYS = (
    "tracking_status_entity",
    "live_tracking_entity",
    "tracking_mode_entity",
)
LEGACY_SIGNAL_KEY = "signal_entity"
LEGACY_USE_SIGNAL_KEY = "use_signal"
