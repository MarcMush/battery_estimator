"""Smoke tests for config flow and sensor modules with fake HA objects.

These tests do not test Home Assistant itself. They import the integration
modules and run the flow/sensor code paths to catch missing names and wiring
mistakes without installing Home Assistant.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "custom_components"))

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
BATTERY = "sensor.kafi_battery_level"


def _ensure_module(name: str):
    module = sys.modules.get(name)
    if module is None:
        module = types.ModuleType(name)
        sys.modules[name] = module
        if "." not in name:
            module.__path__ = []
    if "." in name:
        parent_name, child_name = name.rsplit(".", 1)
        parent = _ensure_module(parent_name)
        if not hasattr(parent, child_name):
            setattr(parent, child_name, module)
    return module


def _set_defaults(module, **attrs) -> None:
    for key, value in attrs.items():
        if not hasattr(module, key):
            setattr(module, key, value)


class FakeMarker:
    def __init__(self, key, default=..., description=None):
        self.key = key
        self.default = default
        self.description = description


class FakeSchema:
    def __init__(self, schema):
        self.schema = schema


def _install_stubs() -> None:
    # Minimal voluptuous-compatible names (HA aliases voluptuous to probatio).
    vol = _ensure_module("voluptuous")
    _set_defaults(vol, Schema=FakeSchema, Optional=FakeMarker, Required=FakeMarker)

    ha = _ensure_module("homeassistant")
    ce = _ensure_module("homeassistant.config_entries")
    core = _ensure_module("homeassistant.core")
    const = _ensure_module("homeassistant.const")

    class ConfigEntry:
        pass

    class ConfigFlow:
        def __init_subclass__(cls, **kwargs):
            super().__init_subclass__()

        def __init__(self):
            self.hass = None
            self._unique_id = None

        async def async_set_unique_id(self, unique_id):
            self._unique_id = unique_id

        def _abort_if_unique_id_configured(self):
            return None

        def async_show_form(self, **kwargs):
            return {"type": "form", **kwargs}

        def async_create_entry(self, **kwargs):
            return {"type": "create_entry", **kwargs}

    class OptionsFlow:
        def __init__(self):
            self.hass = None
            self._config_entry_id = "entry1"

        @property
        def config_entry(self):
            return self.hass.config_entries.async_get_known_entry(
                self._config_entry_id
            )

        def async_show_form(self, **kwargs):
            return {"type": "form", **kwargs}

        def async_create_entry(self, **kwargs):
            return {"type": "create_entry", **kwargs}

    _set_defaults(
        ce,
        ConfigEntry=ConfigEntry,
        ConfigFlow=ConfigFlow,
        OptionsFlow=OptionsFlow,
        ConfigFlowResult=dict,
    )
    _set_defaults(
        core,
        Event=object,
        HomeAssistant=object,
        callback=lambda func: func,
    )
    _set_defaults(
        const,
        Platform=types.SimpleNamespace(SENSOR="sensor"),
        PERCENTAGE="%",
    )

    helpers = _ensure_module("homeassistant.helpers")
    _set_defaults(
        helpers,
    )

    class Selector:
        def __init__(self, config=None):
            self.config = config

    class BooleanSelector(Selector):
        pass

    class EntitySelector(Selector):
        pass

    class EntitySelectorConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class NumberSelector(Selector):
        pass

    class NumberSelectorConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class NumberSelectorMode:
        BOX = "box"

    selector = _ensure_module("homeassistant.helpers.selector")
    _set_defaults(
        selector,
        BooleanSelector=BooleanSelector,
        EntitySelector=EntitySelector,
        EntitySelectorConfig=EntitySelectorConfig,
        NumberSelector=NumberSelector,
        NumberSelectorConfig=NumberSelectorConfig,
        NumberSelectorMode=NumberSelectorMode,
    )

    class FakeRegistry:
        def __init__(self, entries=None):
            self.entries = entries or {}

        def async_get(self, entity_id):
            return self.entries.get(entity_id)

        def async_entries_for_device(self, device_id, include_disabled_entities=False):
            return [
                entry
                for entry in self.entries.values()
                if getattr(entry, "device_id", None) == device_id
            ]

    entity_registry = _ensure_module("homeassistant.helpers.entity_registry")
    _set_defaults(
        entity_registry,
        async_get=lambda hass: hass.entity_registry,
        async_entries_for_device=lambda reg, device_id, include_disabled_entities=False: reg.async_entries_for_device(
            device_id, include_disabled_entities
        ),
    )

    class DeviceInfo(dict):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)

    class FakeDeviceRegistry:
        def __init__(self, devices=None):
            self.devices = devices or {}

        def async_get(self, device_id):
            return self.devices.get(device_id)

    device_registry = _ensure_module("homeassistant.helpers.device_registry")
    _set_defaults(
        device_registry,
        DeviceInfo=DeviceInfo,
        async_get=lambda hass: hass.device_registry,
    )

    entity_platform = _ensure_module("homeassistant.helpers.entity_platform")
    _set_defaults(entity_platform, AddEntitiesCallback=object)

    components = _ensure_module("homeassistant.components")
    _set_defaults(components)

    class SensorEntity:
        _attr_name = None

        def __init__(self):
            self._removed = []

        @property
        def unique_id(self):
            return getattr(self, "_attr_unique_id", None)

        @property
        def device_info(self):
            return getattr(self, "_attr_device_info", None)

        def async_on_remove(self, action):
            if not hasattr(self, "_removed"):
                self._removed = []
            self._removed.append(action)

        def async_write_ha_state(self):
            self.writes = getattr(self, "writes", 0) + 1

    sensor_module = _ensure_module("homeassistant.components.sensor")
    _set_defaults(
        sensor_module,
        SensorEntity=SensorEntity,
        SensorDeviceClass=types.SimpleNamespace(BATTERY="battery"),
        SensorStateClass=types.SimpleNamespace(MEASUREMENT="measurement"),
    )

    # Stubs used by coordinator.py when this file runs on its own.
    event = _ensure_module("homeassistant.helpers.event")
    _set_defaults(
        event,
        async_track_state_change_event=lambda hass, entities, cb: lambda: None,
        async_track_time_interval=lambda hass, cb, interval: lambda: None,
    )

    class Store:
        def __init__(self, hass, version, key):
            self.key = key

        async def async_load(self):
            return None

        async def async_save(self, data):
            return None

        def async_delay_save(self, data_func, delay):
            return None

    storage = _ensure_module("homeassistant.helpers.storage")
    _set_defaults(storage, Store=Store)
    util = _ensure_module("homeassistant.util")
    _set_defaults(util)
    util_dt = _ensure_module("homeassistant.util.dt")
    _set_defaults(util_dt, utcnow=lambda: NOW)


_install_stubs()

import homeassistant.helpers.entity_registry as er  # noqa: E402
from battery_estimator import config_flow, sensor as sensor_module  # noqa: E402

COMPANION_EXPECTED = {
    "charging_entity": "binary_sensor.kafi_charging_status",
    "influencing_entities": [
        "sensor.kafi_live_tracking_status",
        "select.kafi_phone_home_cadence",
        "sensor.kafi_signal_strength",
    ],
}


class FakeStates:
    def __init__(self, states=None):
        self._states = states or {}

    def get(self, entity_id):
        return self._states.get(entity_id)

    def async_entity_ids(self):
        return list(self._states)


class FakeHass:
    def __init__(self, entries, device_id="dev1"):
        self.entity_registry = types.SimpleNamespace(
            entries=entries,
            entities=entries,
            async_get=lambda entity_id: entries.get(entity_id),
            async_entries_for_device=lambda device_id, include_disabled_entities=False: [
                entry
                for entry in entries.values()
                if getattr(entry, "device_id", None) == device_id
            ],
        )
        self.device_registry = types.SimpleNamespace(
            async_get=lambda device_id: types.SimpleNamespace(
                identifiers={("pitpat", "kafi")},
                name="Kafi",
                name_by_user=None,
                manufacturer="PitPat",
                model="Tracker",
            )
            if device_id == "dev1"
            else None
        )
        self.states = FakeStates({BATTERY: types.SimpleNamespace(name="Kafi battery")})
        self.config_entries = types.SimpleNamespace(
            async_get_known_entry=lambda entry_id: types.SimpleNamespace(
                entry_id=entry_id,
                data={},
                options={"update_interval": 120},
            )
        )


def make_registry():
    entries = {}
    device_entities = {
        BATTERY: "sensor",
        "binary_sensor.kafi_charging_status": "binary_sensor",
        "sensor.kafi_live_tracking_status": "sensor",
        "sensor.kafi_live_tracking_mode": "sensor",
        "binary_sensor.kafi_live_tracking": "binary_sensor",
        "sensor.kafi_signal_strength": "sensor",
        "select.kafi_phone_home_cadence": "select",
        "button.kafi_find_my_dog": "button",
        "sensor.kafi_last_message_received": "sensor",
    }
    for index, (entity_id, domain) in enumerate(device_entities.items()):
        entries[entity_id] = types.SimpleNamespace(
            entity_id=entity_id,
            domain=domain,
            device_id="dev1",
            unique_id=f"unique{index}",
        )
    # Entity on another device with a similar suffix must not be picked.
    entries["sensor.other_signal_strength"] = types.SimpleNamespace(
        entity_id="sensor.other_signal_strength",
        domain="sensor",
        device_id="other",
        unique_id="other1",
    )
    return entries


class ConfigFlowTests(unittest.TestCase):
    def test_discover_companions_on_device(self) -> None:
        hass = FakeHass(make_registry())
        found = config_flow.discover_companions(hass, BATTERY)
        self.assertEqual(found, COMPANION_EXPECTED)

    def test_discover_companions_without_registry_falls_back_to_states(self) -> None:
        hass = FakeHass({})
        hass.entity_registry.entries = {}
        hass.states = FakeStates(
            {
                BATTERY: types.SimpleNamespace(name="Kafi battery"),
                "sensor.kafi_charging_status": object(),
                "sensor.kafi_live_tracking_status": object(),
                "sensor.kafi_live_tracking_mode": object(),
                "binary_sensor.kafi_live_tracking": object(),
                "sensor.kafi_signal_strength": object(),
                "select.kafi_phone_home_cadence": object(),
            }
        )
        found = config_flow.discover_companions(hass, BATTERY)
        self.assertEqual(found["charging_entity"], "sensor.kafi_charging_status")
        self.assertEqual(
            found["influencing_entities"],
            [
                "sensor.kafi_live_tracking_status",
                "select.kafi_phone_home_cadence",
                "sensor.kafi_signal_strength",
            ],
        )

    def test_discover_non_pitpat_has_no_default_influences(self) -> None:
        hass = FakeHass(make_registry())
        hass.device_registry.async_get = lambda device_id: types.SimpleNamespace(
            identifiers={("other", "tracker")},
            manufacturer="Other",
        )
        found = config_flow.discover_companions(hass, BATTERY)
        self.assertEqual(found["influencing_entities"], [])
        self.assertEqual(
            found["charging_entity"], "binary_sensor.kafi_charging_status"
        )

    def test_config_flow_user_and_companions_steps(self) -> None:
        hass = FakeHass(make_registry())
        flow = config_flow.BatteryEstimatorConfigFlow()
        flow.hass = hass

        form = asyncio.run(flow.async_step_user(None))
        self.assertEqual(form["type"], "form")
        self.assertEqual(form["step_id"], "user")

        companions_form = asyncio.run(
            flow.async_step_user({"battery_entity": BATTERY})
        )
        self.assertEqual(companions_form["type"], "form")
        self.assertEqual(companions_form["step_id"], "companions")
        self.assertEqual(flow._unique_id, BATTERY)
        schema_fields = companions_form["data_schema"].schema
        suggested = {
            field.key: field.description.get("suggested_value")
            for field in schema_fields
            if isinstance(field, FakeMarker) and field.description
        }
        self.assertEqual(suggested, COMPANION_EXPECTED)
        self.assertIn(
            config_flow.CONF_IMPORT_HISTORY,
            [
                field.key
                for field in schema_fields
                if isinstance(field, FakeMarker)
            ],
        )

        result = asyncio.run(
            flow.async_step_companions(
                {
                    "battery_entity": BATTERY,
                    **COMPANION_EXPECTED,
                    "import_history": False,
                }
            )
        )
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["title"], "Kafi battery")
        self.assertEqual(result["data"]["battery_entity"], BATTERY)
        self.assertFalse(result["data"]["import_history"])
        self.assertEqual(
            result["data"]["charging_entity"], "binary_sensor.kafi_charging_status"
        )
        self.assertEqual(
            result["data"]["influencing_entities"],
            COMPANION_EXPECTED["influencing_entities"],
        )

    def test_config_flow_allows_no_influencing_sensors(self) -> None:
        hass = FakeHass(make_registry())
        flow = config_flow.BatteryEstimatorConfigFlow()
        flow.hass = hass
        asyncio.run(flow.async_step_user({"battery_entity": BATTERY}))
        result = asyncio.run(
            flow.async_step_companions(
                {
                    "battery_entity": BATTERY,
                    "charging_entity": "",
                    "influencing_entities": [],
                    "import_history": False,
                }
            )
        )
        self.assertEqual(result["type"], "create_entry")
        self.assertNotIn("charging_entity", result["data"])
        self.assertNotIn("influencing_entities", result["data"])

    def test_options_flow_defaults_and_submit(self) -> None:
        hass = FakeHass(make_registry())
        flow = config_flow.BatteryEstimatorOptionsFlow()
        flow.hass = hass
        form = asyncio.run(flow.async_step_init(None))
        self.assertEqual(form["type"], "form")
        self.assertEqual(form["step_id"], "init")
        fields = [
            field for field in form["data_schema"].schema
            if isinstance(field, FakeMarker)
        ]
        defaults = {
            field.key: field.default
            for field in fields
            if field.default is not ...
        }
        self.assertEqual(
            defaults, {"update_interval": 120, "half_life_days": 14.0}
        )
        self.assertIn(
            "influencing_entities", [field.key for field in fields]
        )

        submitted = {
            "update_interval": 90,
            "influencing_entities": [
                "sensor.kafi_live_tracking_status",
                "select.kafi_phone_home_cadence",
            ],
            "half_life_days": 7.0,
        }
        result = asyncio.run(flow.async_step_init(submitted))
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["data"], submitted)

        empty = asyncio.run(
            flow.async_step_init(
                {
                    "update_interval": 90,
                    "influencing_entities": [],
                    "half_life_days": 7.0,
                }
            )
        )
        self.assertEqual(empty["data"]["influencing_entities"], [])


class FakeController:
    def __init__(self):
        self.config = {"battery_entity": BATTERY}
        self.available = True
        self.percent = 72.34
        self.unadjusted_percent = 80.0
        self.charging = False
        self.min_level = 17.35
        self.max_level = 104.49
        self.discharge_rate = 0.82
        self.rate = -0.82
        self.attributes = {"raw_level": 70.0}
        self.listeners = []

    def async_add_listener(self, listener):
        self.listeners.append(listener)

        def remove():
            self.listeners.remove(listener)

        return remove


class SensorTests(unittest.TestCase):
    def test_sensor_state_icon_and_device(self) -> None:
        hass = FakeHass(make_registry())
        controller = FakeController()
        device_info = sensor_module._device_info(
            hass, types.SimpleNamespace(entry_id="entry1", title="Kafi"), controller
        )
        self.assertEqual(device_info["identifiers"], {("pitpat", "kafi")})
        self.assertEqual(device_info["name"], "Kafi")
        self.assertEqual(device_info["manufacturer"], "PitPat")

        entity = sensor_module.BatteryEstimatorSensor(controller, device_info)
        self.assertEqual(entity.unique_id, f"{BATTERY}_battery_estimate")
        self.assertTrue(entity.available)
        self.assertEqual(entity.native_value, 72.3)
        self.assertEqual(entity.icon, "mdi:battery-70")
        self.assertEqual(entity.extra_state_attributes, {"raw_level": 70.0})

        controller.charging = True
        self.assertEqual(entity.icon, "mdi:battery-charging")
        controller.charging = False
        controller.percent = None
        self.assertIsNone(entity.native_value)
        self.assertEqual(entity.icon, "mdi:battery-unknown")
        controller.available = False
        self.assertFalse(entity.available)

        controller.percent = 96.0
        self.assertEqual(entity.icon, "mdi:battery")

        asyncio.run(entity.async_added_to_hass())
        self.assertEqual(getattr(entity, "writes", 0), 0)
        controller.listeners[0]()
        self.assertEqual(entity.writes, 1)

    def test_sensor_falls_back_to_own_device(self) -> None:
        hass = FakeHass({})
        hass.entity_registry.entries = {}
        controller = FakeController()
        device_info = sensor_module._device_info(
            hass, types.SimpleNamespace(entry_id="entry9", title="No device"), controller
        )
        self.assertEqual(
            device_info["identifiers"], {("battery_estimator", "entry9")}
        )

    def test_unadjusted_battery_sensor(self) -> None:
        hass = FakeHass(make_registry())
        controller = FakeController()
        device_info = sensor_module._device_info(
            hass, types.SimpleNamespace(entry_id="entry1", title="Kafi"), controller
        )
        entity = sensor_module.BatteryEstimatorUnadjustedSensor(
            controller, device_info
        )
        self.assertEqual(
            entity.unique_id, f"{BATTERY}_battery_estimate_unadjusted"
        )
        self.assertTrue(entity.available)
        self.assertEqual(entity.native_value, 80.0)
        self.assertEqual(entity.icon, "mdi:battery-80")
        controller.charging = True
        self.assertEqual(entity.icon, "mdi:battery-charging")
        controller.charging = False
        controller.unadjusted_percent = None
        controller.available = False
        self.assertIsNone(entity.native_value)
        self.assertEqual(entity.icon, "mdi:battery-unknown")
        self.assertFalse(entity.available)

    def test_min_and_max_sensors(self) -> None:
        hass = FakeHass(make_registry())
        controller = FakeController()
        device_info = sensor_module._device_info(
            hass, types.SimpleNamespace(entry_id="entry1", title="Kafi"), controller
        )
        minimum = sensor_module.BatteryEstimatorMinSensor(controller, device_info)
        maximum = sensor_module.BatteryEstimatorMaxSensor(controller, device_info)
        self.assertEqual(minimum.unique_id, f"{BATTERY}_battery_estimate_min")
        self.assertEqual(maximum.unique_id, f"{BATTERY}_battery_estimate_max")
        self.assertEqual(minimum.native_value, 17.35)
        self.assertEqual(maximum.native_value, 104.49)

        asyncio.run(minimum.async_added_to_hass())
        asyncio.run(maximum.async_added_to_hass())
        controller.min_level = 16.0
        controller.max_level = 105.0
        for listener in list(controller.listeners):
            listener()
        self.assertEqual(minimum.writes, 1)
        self.assertEqual(maximum.writes, 1)
        self.assertEqual(minimum.native_value, 16.0)
        self.assertEqual(maximum.native_value, 105.0)

    def test_rate_sensor(self) -> None:
        hass = FakeHass(make_registry())
        controller = FakeController()
        device_info = sensor_module._device_info(
            hass, types.SimpleNamespace(entry_id="entry1", title="Kafi"), controller
        )
        entity = sensor_module.BatteryEstimatorRateSensor(
            controller, device_info
        )
        self.assertEqual(
            entity.unique_id, f"{BATTERY}_battery_estimate_discharge_rate"
        )
        self.assertEqual(entity._attr_name, "Estimated battery rate")
        self.assertEqual(entity.native_value, -0.82)
        self.assertEqual(entity._attr_native_unit_of_measurement, "%/h")
        self.assertTrue(entity.available)

        asyncio.run(entity.async_added_to_hass())
        controller.rate = 7.5
        controller.listeners[-1]()
        self.assertEqual(entity.writes, 1)
        self.assertEqual(entity.native_value, 7.5)
        controller.available = False
        self.assertFalse(entity.available)

    def test_setup_adds_all_five_sensors(self) -> None:
        hass = FakeHass(make_registry())
        controller = FakeController()
        hass.data = {"battery_estimator": {"entry1": controller}}
        added = []
        asyncio.run(
            sensor_module.async_setup_entry(
                hass,
                types.SimpleNamespace(entry_id="entry1", title="Kafi"),
                added.extend,
            )
        )
        self.assertEqual(
            [type(entity) for entity in added],
            [
                sensor_module.BatteryEstimatorSensor,
                sensor_module.BatteryEstimatorUnadjustedSensor,
                sensor_module.BatteryEstimatorMinSensor,
                sensor_module.BatteryEstimatorMaxSensor,
                sensor_module.BatteryEstimatorRateSensor,
            ],
        )


class AssetTests(unittest.TestCase):
    def test_json_assets_are_valid(self) -> None:
        base = ROOT / "custom_components" / "battery_estimator"
        strings = json.loads((base / "strings.json").read_text())
        english = json.loads((base / "translations" / "en.json").read_text())
        manifest = json.loads((base / "manifest.json").read_text())
        hacs = json.loads((ROOT / "hacs.json").read_text())
        self.assertEqual(strings, english)
        self.assertEqual(manifest["domain"], "battery_estimator")
        self.assertTrue(manifest["config_flow"])
        self.assertEqual(manifest["version"], "0.1.0")
        self.assertEqual(hacs["name"], "Battery Estimator")

        config_steps = strings["config"]["step"]
        self.assertEqual(set(config_steps), {"user", "companions"})
        self.assertIn("battery_entity", config_steps["user"]["data"])
        companion_fields = set(config_steps["companions"]["data"])
        self.assertEqual(
            companion_fields,
            set(COMPANION_EXPECTED) | {"import_history"},
        )
        self.assertIn("{battery_entity}", config_steps["companions"]["description"])
        option_fields = set(strings["options"]["step"]["init"]["data"])
        self.assertEqual(
            option_fields,
            {"update_interval", "influencing_entities", "half_life_days"},
        )


if __name__ == "__main__":
    unittest.main()
