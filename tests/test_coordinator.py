"""Exercise the Home Assistant glue with small fake HA modules.

Home Assistant is not installed in this workspace, so these tests stub the few
HA objects the controller uses. They catch wiring bugs in the controller
without testing HA itself.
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


def _install_module(name: str, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


class FakeState:
    def __init__(self, state: str, attributes: dict | None = None, name: str = "x"):
        self.state = state
        self.attributes = attributes or {}
        self.name = name


class FakeEvent:
    def __init__(self, data: dict, time_fired: datetime):
        self.data = data
        self.time_fired = time_fired


class FakeStates:
    def __init__(self) -> None:
        self._states: dict[str, FakeState] = {}

    def set(self, entity_id: str, state: str) -> FakeState:
        obj = FakeState(state, name=entity_id)
        self._states[entity_id] = obj
        return obj

    def get(self, entity_id: str) -> FakeState | None:
        return self._states.get(entity_id)

    def async_entity_ids(self):
        return list(self._states)


class FakeServices:
    def __init__(self) -> None:
        self.has_history = False
        self.history_response: dict = {}
        self.calls: list[dict] = []

    def has_service(self, domain: str, service: str) -> bool:
        return self.has_history and domain == "recorder" and service == "get_history"

    async def async_call(self, domain, service, data, blocking=False, return_response=False):
        assert domain == "recorder" and service == "get_history"
        assert blocking and return_response
        self.calls.append(dict(data))
        return self.history_response


class FakeHass:
    def __init__(self) -> None:
        self.states = FakeStates()
        self.services = FakeServices()
        self.data: dict = {}
        self.recorder_instance = types.SimpleNamespace(keep_days=30)
        self.state_listeners: list = []
        self.tick_listeners: list = []


class FakeConfigEntry:
    def __init__(self, data: dict, options: dict | None = None, entry_id: str = "entry1"):
        self.data = data
        self.options = options or {}
        self.entry_id = entry_id
        self.title = "Kafi battery"

    def add_update_listener(self, listener):
        return lambda: None

    def async_on_unload(self, action):
        return None


class FakeStore:
    saved: dict[str, dict] = {}

    def __init__(self, hass, version, key):
        self.key = key
        self.version = version

    async def async_load(self):
        return self.saved.get(self.key)

    async def async_save(self, data):
        # Round-trip through JSON to mimic real Store serialization.
        self.saved[self.key] = json.loads(json.dumps(data, default=str))

    def async_delay_save(self, data_func, delay):
        self.saved[self.key] = json.loads(json.dumps(data_func(), default=str))


def _install_recorder_stub() -> None:
    module = sys.modules.get("homeassistant.helpers.recorder")
    if module is None:
        module = _install_module("homeassistant.helpers.recorder")
        import homeassistant.helpers as helpers  # noqa: PLC0415

        helpers.recorder = module
    if not hasattr(module, "get_instance"):
        module.get_instance = lambda hass: hass.recorder_instance


def _install_stubs() -> None:
    if "homeassistant" in sys.modules:
        _install_recorder_stub()
        return
    _install_module("homeassistant")
    sys.modules["homeassistant"].__path__ = []
    _install_module(
        "homeassistant.config_entries",
        ConfigEntry=FakeConfigEntry,
    )
    _install_module(
        "homeassistant.core",
        Event=FakeEvent,
        HomeAssistant=FakeHass,
        callback=lambda func: func,
    )
    _install_module(
        "homeassistant.const",
        Platform=types.SimpleNamespace(SENSOR="sensor"),
    )
    _install_module("homeassistant.helpers")
    sys.modules["homeassistant.helpers"].__path__ = []
    _install_module("homeassistant.util")
    sys.modules["homeassistant.util"].__path__ = []
    _install_module("homeassistant.util.dt", utcnow=lambda: NOW)

    def track_states(hass, entities, callback):
        entry = (list(entities), callback)
        hass.state_listeners.append(entry)
        return lambda: hass.state_listeners.remove(entry)

    def track_interval(hass, callback, interval):
        entry = (callback, interval)
        hass.tick_listeners.append(entry)
        return lambda: hass.tick_listeners.remove(entry)

    _install_module(
        "homeassistant.helpers.event",
        async_track_state_change_event=track_states,
        async_track_time_interval=track_interval,
    )
    _install_module("homeassistant.helpers.storage", Store=FakeStore)
    _install_recorder_stub()


_install_stubs()

import homeassistant.util.dt as ha_dt  # noqa: E402
from battery_estimator import coordinator as coordinator_module  # noqa: E402
from battery_estimator.coordinator import (  # noqa: E402
    BatteryEstimatorController,
    influence_prior,
    map_influence_state,
    normalize_signal,
)

BATTERY = "sensor.kafi_battery_level"
CHARGING = "binary_sensor.kafi_charging_status"
STATUS = "sensor.kafi_live_tracking_status"
CADENCE = "select.kafi_phone_home_cadence"
SIGNAL = "sensor.kafi_signal_strength"
MODE = "sensor.kafi_live_tracking_mode"
LIVE = "binary_sensor.kafi_live_tracking"


def make_hass(battery: str = "70", status: str = "Not tracking",
              cadence: str = "Urgent", charging: str = "off",
              signal: str = "20") -> FakeHass:
    hass = FakeHass()
    hass.states.set(BATTERY, battery)
    hass.states.set(CHARGING, charging)
    hass.states.set(STATUS, status)
    hass.states.set(CADENCE, cadence)
    hass.states.set(SIGNAL, signal)
    return hass


def make_entry(import_history: bool = False) -> FakeConfigEntry:
    return FakeConfigEntry(
        {
            "battery_entity": BATTERY,
            "charging_entity": CHARGING,
            "influencing_entities": [STATUS, CADENCE, SIGNAL],
            "import_history": import_history,
        }
    )


def fire(hass: FakeHass, entity_id: str, new_state: str, at: datetime) -> None:
    old = hass.states.get(entity_id)
    new = hass.states.set(entity_id, new_state)
    for entities, callback in list(hass.state_listeners):
        if entity_id in entities:
            callback(
                FakeEvent(
                    {"entity_id": entity_id, "old_state": old, "new_state": new},
                    at,
                )
            )


def tick(hass: FakeHass, at: datetime) -> None:
    for callback, _interval in list(hass.tick_listeners):
        callback(at)


class MappingTests(unittest.TestCase):
    def test_normalize_signal(self) -> None:
        self.assertEqual(normalize_signal(None), None)
        self.assertEqual(normalize_signal(20.0), 20.0)
        self.assertEqual(normalize_signal(4.0), 100.0)
        self.assertEqual(normalize_signal(-120.0), 0.0)
        self.assertEqual(normalize_signal(-85.0), 50.0)
        self.assertEqual(normalize_signal(150.0), 100.0)

    def test_influence_state_mapping(self) -> None:
        self.assertEqual(map_influence_state(STATUS, "Not tracking"), 0.0)
        self.assertEqual(map_influence_state(STATUS, "Idle"), 0.0)
        self.assertEqual(map_influence_state(STATUS, "Waiting for connection"), 0.25)
        self.assertEqual(
            map_influence_state(STATUS, "Listening for satellites"), 0.75
        )
        self.assertEqual(map_influence_state(STATUS, "Tracking"), 1.0)
        self.assertEqual(map_influence_state(STATUS, "Live tracking"), 1.0)
        self.assertEqual(map_influence_state(MODE, "None"), 0.0)
        self.assertEqual(map_influence_state(MODE, "Walk"), 1.0)
        self.assertEqual(map_influence_state(MODE, "Find my dog"), 1.0)
        self.assertEqual(map_influence_state(CADENCE, "Economy"), 0.0)
        self.assertEqual(map_influence_state(CADENCE, "Standard"), 0.5)
        self.assertEqual(map_influence_state(CADENCE, "Urgent"), 1.0)
        self.assertEqual(map_influence_state(CADENCE, "urgent"), 1.0)
        self.assertEqual(map_influence_state(SIGNAL, "20"), 0.0)
        self.assertEqual(map_influence_state(SIGNAL, "60"), 1.0)
        self.assertEqual(map_influence_state(SIGNAL, "4"), 1.0)
        self.assertEqual(map_influence_state("binary_sensor.rain", "on"), 1.0)
        self.assertEqual(map_influence_state("binary_sensor.rain", "off"), 0.0)
        self.assertEqual(map_influence_state("sensor.count", "0"), 0.0)
        self.assertEqual(map_influence_state("sensor.count", "5"), 1.0)
        self.assertIsNone(map_influence_state(STATUS, "unavailable"))
        self.assertIsNone(map_influence_state(STATUS, None))

    def test_influence_priors(self) -> None:
        self.assertEqual(influence_prior(STATUS), coordinator_module.TRACKING_PRIOR)
        self.assertEqual(influence_prior(CADENCE), coordinator_module.CADENCE_PRIOR)
        self.assertEqual(
            influence_prior("select.dog_gps_mode"), coordinator_module.CADENCE_PRIOR
        )
        self.assertEqual(influence_prior(SIGNAL), coordinator_module.SIGNAL_PRIOR)
        self.assertEqual(
            influence_prior("binary_sensor.rain"),
            coordinator_module.GENERIC_INFLUENCE_PRIOR,
        )


class ControllerTests(unittest.TestCase):
    def setUp(self) -> None:
        FakeStore.saved.clear()
        ha_dt.utcnow = lambda: NOW

    def test_live_updates_take_new_reading_as_truth(self) -> None:
        hass = make_hass()
        controller = BatteryEstimatorController(hass, make_entry())
        asyncio.run(controller.async_setup())
        self.assertAlmostEqual(controller.percent, 70.0, places=3)
        self.assertFalse(controller.charging)
        self.assertEqual(len(hass.tick_listeners), 1)
        self.assertEqual(hass.tick_listeners[0][1], timedelta(seconds=60))
        self.assertEqual(controller.estimator.influence_values[CADENCE], 1.0)
        self.assertEqual(controller.estimator.influence_values[SIGNAL], 0.0)

        # Idle prediction between raw readings.
        tick(hass, NOW + timedelta(minutes=30))
        idle_percent = controller.percent
        self.assertLess(idle_percent, 70.0)
        self.assertLess(70.0 - idle_percent, 0.8)

        # Tracking turns on: drain becomes much faster.
        t = NOW + timedelta(minutes=30)
        fire(hass, STATUS, "Live tracking", t)
        self.assertEqual(controller.estimator.influence_values[STATUS], 1.0)
        tick(hass, t + timedelta(minutes=10))
        tracking_percent = controller.percent
        tracking_drop = idle_percent - tracking_percent
        idle_drop_per_10min = (70.0 - idle_percent) / 3.0
        self.assertGreater(tracking_drop, idle_drop_per_10min * 8.0)

        # A fresh raw reading snaps the estimate back.
        t = t + timedelta(minutes=10)
        fire(hass, BATTERY, "65", t)
        self.assertAlmostEqual(controller.percent, 65.0, places=6)
        attrs = controller.attributes
        for key in (
            "raw_level",
            "unadjusted_percent",
            "extended_percent",
            "learned_min_raw_level",
            "learned_top_reserve",
            "learned_base_rate_per_hour",
            "learned_influence_rates_per_hour",
            "influence_values",
            "current_rate_per_hour",
            "current_discharge_rate_per_hour",
            "time_to_empty_hours_at_current_rate",
            "charging",
        ):
            self.assertIn(key, attrs)
        self.assertEqual(attrs["raw_level"], 65.0)
        self.assertEqual(attrs["unadjusted_percent"], 65.0)
        self.assertEqual(attrs["influence_values"][STATUS], 1.0)
        self.assertGreater(attrs["current_discharge_rate_per_hour"], 5.0)
        self.assertLess(attrs["current_rate_per_hour"], -5.0)
        self.assertLess(controller.rate, 0.0)

    def test_cadence_and_charging_attributes(self) -> None:
        hass = make_hass(status="Not tracking", cadence="Urgent")
        controller = BatteryEstimatorController(hass, make_entry())
        asyncio.run(controller.async_setup())
        # Simulate a previously learned hidden top reserve.
        controller.estimator.min_raw = 17.35
        controller.estimator.top_reserve = 10.0
        controller.estimator.post100_hours = 6.0
        self.assertEqual(controller.min_level, 17.35)
        self.assertEqual(controller.max_level, 110.0)
        self.assertEqual(controller.attributes["learned_max_raw_level"], 110.0)

        self.assertEqual(controller.estimator.influence_values[CADENCE], 1.0)
        urgent_rate = controller.estimator.discharge_rate()
        self.assertEqual(controller.discharge_rate, urgent_rate)
        fire(hass, CADENCE, "Economy", NOW + timedelta(minutes=1))
        self.assertEqual(controller.estimator.influence_values[CADENCE], 0.0)
        economy_rate = controller.estimator.discharge_rate()
        self.assertLess(economy_rate, urgent_rate)
        fire(hass, CADENCE, "Standard", NOW + timedelta(minutes=2))
        standard_rate = controller.estimator.discharge_rate()
        self.assertGreater(standard_rate, economy_rate)
        self.assertLess(standard_rate, urgent_rate)
        fire(hass, CADENCE, "Urgent", NOW + timedelta(minutes=3))

        fire(hass, CHARGING, "on", NOW + timedelta(minutes=4))
        self.assertTrue(controller.charging)
        self.assertGreater(controller.rate, 0.0)
        attrs = controller.attributes
        self.assertTrue(attrs["charging"])
        self.assertGreater(attrs["current_rate_per_hour"], 0.0)
        self.assertIn("time_to_full_hours", attrs)

        # Charging past raw 100 raises the extended value above 100.
        t = NOW + timedelta(minutes=5)
        fire(hass, BATTERY, "100", t)
        tick(hass, t + timedelta(hours=3))
        attrs = controller.attributes
        self.assertGreater(attrs["extended_percent"], 100.0)
        self.assertGreater(attrs["charge_beyond_raw_full_hours"], 0.0)

    def test_shutdown_learning_persists_across_restart(self) -> None:
        hass = make_hass(battery="17.35")
        controller = BatteryEstimatorController(hass, make_entry())
        asyncio.run(controller.async_setup())

        t = NOW + timedelta(minutes=1)
        fire(hass, BATTERY, "0", t)
        self.assertEqual(controller.percent, 0.0)
        self.assertEqual(controller.estimator.min_raw, 17.35)
        asyncio.run(controller.async_shutdown())
        self.assertEqual(hass.state_listeners, [])
        self.assertIn("battery_estimator.state.entry1", FakeStore.saved)
        self.assertEqual(
            FakeStore.saved["battery_estimator.state.entry1"]["min_raw"], 17.35
        )

        # "Restart": a new controller loads the stored calibration and anchors
        # to the current raw reading.
        hass2 = make_hass(battery="25", status="Live tracking")
        entry2 = make_entry()
        controller2 = BatteryEstimatorController(hass2, entry2)
        asyncio.run(controller2.async_setup())
        self.assertEqual(controller2.estimator.min_raw, 17.35)
        expected = (25.0 - 17.35) / (100.0 - 17.35) * 100.0
        self.assertAlmostEqual(controller2.percent, expected, places=6)
        self.assertAlmostEqual(controller2.unadjusted_percent, 25.0, places=6)
        self.assertLess(controller2.rate, 0.0)
        self.assertEqual(controller2.estimator.influence_values[STATUS], 1.0)

    def test_no_influencing_sensors_is_allowed(self) -> None:
        hass = make_hass()
        entry = FakeConfigEntry(
            {
                "battery_entity": BATTERY,
                "charging_entity": CHARGING,
                "influencing_entities": [],
            }
        )
        controller = BatteryEstimatorController(hass, entry)
        asyncio.run(controller.async_setup())
        self.assertEqual(controller.influencing_entities, ())
        self.assertAlmostEqual(controller.percent, 70.0, places=6)
        self.assertEqual(controller.attributes["influence_values"], {})
        self.assertAlmostEqual(
            controller.estimator.discharge_rate(),
            controller.estimator.base_rate,
            places=6,
        )

    def test_legacy_companion_config_migrates_to_reduced_set(self) -> None:
        entry = FakeConfigEntry(
            {
                "battery_entity": BATTERY,
                "charging_entity": CHARGING,
                "tracking_status_entity": STATUS,
                "tracking_mode_entity": MODE,
                "live_tracking_entity": LIVE,
                "signal_entity": SIGNAL,
            }
        )
        controller = BatteryEstimatorController(make_hass(), entry)
        self.assertEqual(controller.influencing_entities, (STATUS, SIGNAL))

        # An old entry that disabled signal keeps signal off.
        entry_no_signal = FakeConfigEntry(entry.data, options={"use_signal": False})
        controller = BatteryEstimatorController(make_hass(), entry_no_signal)
        self.assertEqual(controller.influencing_entities, (STATUS,))

    def test_recorder_history_import(self) -> None:
        hass = FakeHass()
        hass.states.set(BATTERY, "48")
        hass.states.set(CHARGING, "off")
        hass.states.set(STATUS, "Not tracking")
        hass.states.set(CADENCE, "Urgent")
        hass.states.set(SIGNAL, "20")
        hass.services.has_history = True
        hass.recorder_instance.keep_days = 10

        def iso(delta_hours: float) -> str:
            return (NOW + timedelta(hours=delta_hours)).isoformat()

        hass.services.history_response = {
            "history": {
                BATTERY: [
                    {"start": iso(-3), "state": "60"},
                    {"start": iso(-2), "state": "55"},
                    {"start": iso(-1), "state": "50"},
                ],
                CHARGING: [{"start": iso(-4), "state": "off"}],
                STATUS: [{"start": iso(-4), "state": "Live tracking"}],
                CADENCE: [{"start": iso(-4), "state": "Urgent"}],
                SIGNAL: [{"start": iso(-4), "state": "20"}],
            }
        }

        controller = BatteryEstimatorController(hass, make_entry(import_history=True))
        asyncio.run(controller.async_setup())
        est = controller.estimator
        self.assertGreater(len(est.observations), 0)
        self.assertAlmostEqual(controller.percent, 48.0, places=6)
        self.assertEqual(est.influence_values[STATUS], 0.0)  # current state
        self.assertEqual(est.influence_values[CADENCE], 1.0)  # Urgent default
        self.assertIsNotNone(controller.last_anchor)
        # Default Home Assistant retention: only two 5-day windows are queried.
        self.assertEqual(len(hass.services.calls), 2)
        self.assertEqual(
            hass.services.calls[0]["start_time"],
            (NOW - timedelta(days=10)).isoformat(),
        )

    def test_changed_sensor_set_keeps_calibration_and_reseeds_rates(self) -> None:
        hass = make_hass()
        original = BatteryEstimatorController(hass, make_entry())
        asyncio.run(original.async_setup())
        original.estimator.min_raw = 17.35
        asyncio.run(original.async_shutdown())

        hass2 = make_hass()
        hass2.services.has_history = True
        hass2.recorder_instance.keep_days = 10

        def iso(delta_hours: float) -> str:
            return (NOW + timedelta(hours=delta_hours)).isoformat()

        hass2.services.history_response = {
            "history": {
                BATTERY: [
                    {"start": iso(-3), "state": "60"},
                    {"start": iso(-2), "state": "55"},
                ],
                CHARGING: [{"start": iso(-4), "state": "off"}],
                STATUS: [{"start": iso(-4), "state": "Live tracking"}],
                SIGNAL: [{"start": iso(-4), "state": "20"}],
            }
        }
        entry = FakeConfigEntry(
            {
                "battery_entity": BATTERY,
                "charging_entity": CHARGING,
                "influencing_entities": [STATUS, SIGNAL],
                "import_history": True,
            }
        )
        changed = BatteryEstimatorController(hass2, entry)
        asyncio.run(changed.async_setup())
        self.assertEqual(changed.estimator.min_raw, 17.35)
        self.assertGreater(len(changed.estimator.observations), 0)
        self.assertEqual(len(hass2.services.calls), 2)

    def test_history_import_uses_recorder_retention(self) -> None:
        for keep_days, expected_calls in ((10, 2), (30, 6), (60, 6)):
            with self.subTest(keep_days=keep_days):
                hass = make_hass()
                hass.services.has_history = True
                hass.recorder_instance.keep_days = keep_days
                controller = BatteryEstimatorController(
                    hass, make_entry(import_history=True)
                )
                asyncio.run(controller.async_setup())
                self.assertEqual(len(hass.services.calls), expected_calls)
                self.assertEqual(
                    hass.services.calls[0]["start_time"],
                    (NOW - timedelta(days=min(30, keep_days))).isoformat(),
                )
                self.assertEqual(
                    hass.services.calls[-1]["end_time"], NOW.isoformat()
                )

    def test_history_import_falls_back_to_30_days_without_retention(self) -> None:
        hass = make_hass()
        hass.services.has_history = True
        del hass.recorder_instance
        controller = BatteryEstimatorController(hass, make_entry(import_history=True))
        asyncio.run(controller.async_setup())
        self.assertEqual(len(hass.services.calls), 6)
        self.assertEqual(
            hass.services.calls[0]["start_time"],
            (NOW - timedelta(days=30)).isoformat(),
        )

    def test_empty_saved_calibration_reimports_history(self) -> None:
        hass = make_hass()
        hass.states.set(BATTERY, "48")
        hass.services.has_history = True
        hass.recorder_instance.keep_days = 10

        def iso(delta_hours: float) -> str:
            return (NOW + timedelta(hours=delta_hours)).isoformat()

        hass.services.history_response = {
            "history": {
                BATTERY: [
                    {"start": iso(-3), "state": "60"},
                    {"start": iso(-2), "state": "20"},
                    {"start": iso(-1), "state": "0"},
                ],
                CHARGING: [{"start": iso(-4), "state": "off"}],
                STATUS: [{"start": iso(-4), "state": "Not tracking"}],
                CADENCE: [{"start": iso(-4), "state": "Urgent"}],
                SIGNAL: [{"start": iso(-4), "state": "20"}],
            }
        }
        FakeStore.saved["battery_estimator.state.entry1"] = {
            "min_raw": 0.0,
            "top_reserve": 0.0,
            "post100_hours": 6.0,
            "step": 1.0,
            "r_charge": 23.0,
            "influences": [STATUS, CADENCE, SIGNAL],
            "base_rate": 0.3,
            "influence_rates": {
                STATUS: 7.2,
                CADENCE: 0.2,
                SIGNAL: 0.3,
            },
            "shutdowns": [],
            "observations": [],
            "last_refit": None,
        }
        controller = BatteryEstimatorController(hass, make_entry(import_history=True))
        asyncio.run(controller.async_setup())
        self.assertAlmostEqual(controller.min_level, 20.0, places=6)
        self.assertEqual(len(hass.services.calls), 2)

    def test_learned_calibration_skips_history_on_same_model(self) -> None:
        hass = make_hass()
        hass.services.has_history = True
        FakeStore.saved["battery_estimator.state.entry1"] = {
            "min_raw": 17.35,
            "top_reserve": 4.49,
            "post100_hours": 6.0,
            "step": 1.0,
            "r_charge": 23.0,
            "influences": [STATUS, CADENCE, SIGNAL],
            "base_rate": 0.3,
            "influence_rates": {
                STATUS: 7.2,
                CADENCE: 0.2,
                SIGNAL: 0.3,
            },
            "shutdowns": [17.35],
            "observations": [],
            "last_refit": None,
        }
        controller = BatteryEstimatorController(hass, make_entry(import_history=True))
        asyncio.run(controller.async_setup())
        self.assertEqual(controller.min_level, 17.35)
        self.assertEqual(controller.max_level, 104.49)
        self.assertEqual(hass.services.calls, [])

    def test_history_import_internal_fallback(self) -> None:
        hass = make_hass()
        hass.states.set(BATTERY, "48")
        hass.services.has_history = False

        class FakeRecorder:
            keep_days = 10

            async def async_add_executor_job(self, func):
                return func()

        class FakeHistoryState:
            def __init__(self, state: str, at: datetime) -> None:
                self.state = state
                self.last_changed = at

        def fake_get_significant_states(
            _hass, start, end, entities, *_args
        ):
            self.assertIn(BATTERY, entities)
            return {
                BATTERY: [
                    FakeHistoryState("60", NOW - timedelta(hours=3)),
                    FakeHistoryState("20", NOW - timedelta(hours=2)),
                    FakeHistoryState("0", NOW - timedelta(hours=1)),
                ]
            }

        hass.recorder_instance = FakeRecorder()
        history = types.ModuleType(
            "homeassistant.components.recorder.history"
        )
        history.get_significant_states = fake_get_significant_states
        recorder = types.ModuleType("homeassistant.components.recorder")
        recorder.__path__ = []
        recorder.get_instance = lambda _hass: _hass.recorder_instance
        recorder.history = history
        components = types.ModuleType("homeassistant.components")
        components.__path__ = []
        components.recorder = recorder
        names = {
            "homeassistant.components": components,
            "homeassistant.components.recorder": recorder,
            "homeassistant.components.recorder.history": history,
        }
        old = {name: sys.modules.get(name) for name in names}
        sys.modules.update(names)
        try:
            entry = FakeConfigEntry(
                {
                    "battery_entity": BATTERY,
                    "charging_entity": CHARGING,
                    "influencing_entities": [],
                    "import_history": True,
                }
            )
            controller = BatteryEstimatorController(hass, entry)
            asyncio.run(controller.async_setup())
        finally:
            for name, module in old.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module
        self.assertAlmostEqual(controller.min_level, 20.0, places=6)
        self.assertEqual(hass.services.calls, [])

    def test_history_import_failure_is_not_fatal(self) -> None:
        class BrokenServices(FakeServices):
            def has_service(self, domain, service):
                return True

            async def async_call(self, *args, **kwargs):
                raise RuntimeError("recorder not ready")

        hass = make_hass()
        hass.services = BrokenServices()
        controller = BatteryEstimatorController(hass, make_entry(import_history=True))
        asyncio.run(controller.async_setup())
        self.assertAlmostEqual(controller.percent, 70.0, places=6)


if __name__ == "__main__":
    unittest.main()
