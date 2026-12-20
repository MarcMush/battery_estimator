"""Tests for the pure-Python battery estimator."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "custom_components" / "battery_estimator"))
sys.path.insert(0, str(ROOT / "tools"))

from engine import BatteryEstimator  # noqa: E402

UTC = timezone.utc
T0 = datetime(2026, 1, 1, tzinfo=UTC)


class EstimatorTests(unittest.TestCase):
    def make_estimator(self, **kwargs) -> BatteryEstimator:
        defaults = dict(
            min_raw=20.0,
            top_reserve=0.0,
            post100_hours=6.0,
            charge=20.0,
            influences=("tracking",),
            influence_priors={"tracking": 6.5},
            base_rate=0.5,
        )
        defaults.update(kwargs)
        estimator = BatteryEstimator(**defaults)
        estimator.set_raw(80.0, T0)
        return estimator

    def test_tracking_drains_faster_than_idle(self) -> None:
        idle = self.make_estimator()
        active = self.make_estimator()
        active.set_influence("tracking", 1.0, T0)
        for minutes in range(1, 31):
            now = T0 + timedelta(minutes=minutes)
            idle.tick(now)
            active.tick(now)
        self.assertIsNotNone(idle.percent())
        idle_drop = 60.0 - idle.s
        active_drop = 60.0 - active.s
        self.assertGreater(active_drop, idle_drop * 5)
        self.assertLess(idle_drop, 0.5)
        self.assertGreater(active_drop, 2.0)

    def test_unadjusted_and_corrected_percent(self) -> None:
        estimator = self.make_estimator(min_raw=20.0, top_reserve=5.0)
        # raw=80 gives s=60, capacity=85.
        self.assertAlmostEqual(estimator.unadjusted_percent(), 80.0, places=6)
        self.assertAlmostEqual(estimator.percent(), 60.0 / 85.0 * 100.0, places=6)
        estimator.tick(T0 + timedelta(hours=2))
        expected_raw = 80.0 - estimator.discharge_rate() * 2.0
        self.assertAlmostEqual(
            estimator.unadjusted_percent(), expected_raw, places=6
        )
        self.assertAlmostEqual(
            estimator.percent(),
            (expected_raw - 20.0) / 85.0 * 100.0,
            places=6,
        )

        empty = BatteryEstimator(min_raw=20.0)
        self.assertIsNone(empty.unadjusted_percent())
        self.assertIsNone(empty.signed_rate())

    def test_signed_rate_is_negative_discharging_positive_charging(self) -> None:
        estimator = self.make_estimator()
        capacity = estimator.capacity
        self.assertAlmostEqual(
            estimator.signed_rate(), -0.5 * 100.0 / capacity, places=6
        )
        estimator.set_influence("tracking", 1.0, T0)
        self.assertAlmostEqual(
            estimator.signed_rate(), -7.0 * 100.0 / capacity, places=6
        )
        now = T0 + timedelta(minutes=1)
        estimator.set_charging(True, now)
        self.assertAlmostEqual(
            estimator.signed_rate(), 20.0 * 100.0 / capacity, places=6
        )

    def test_unadjusted_percent_reaches_max_when_charging_past_100(self) -> None:
        estimator = self.make_estimator(
            min_raw=20.0,
            top_reserve=4.5,
            charge=20.0,
            influences=(),
        )
        now = T0 + timedelta(minutes=1)
        estimator.set_charging(True, now)
        now += timedelta(hours=1)
        estimator.set_raw(100.0, now)
        self.assertAlmostEqual(estimator.unadjusted_percent(), 100.0, places=6)
        # The hidden top reserve fills at the same 20 raw points per hour.
        estimator.tick(now + timedelta(minutes=6))
        self.assertAlmostEqual(estimator.unadjusted_percent(), 102.0, places=6)
        estimator.tick(now + timedelta(hours=2))
        self.assertAlmostEqual(estimator.unadjusted_percent(), 104.5, places=6)
        self.assertAlmostEqual(estimator.percent(), 100.0, places=6)
        estimator.tick(now + timedelta(hours=3))
        self.assertAlmostEqual(estimator.unadjusted_percent(), 104.5, places=6)

    def test_signed_rate_uses_charge_rate_after_raw_full(self) -> None:
        estimator = self.make_estimator(
            min_raw=20.0,
            top_reserve=5.0,
            post100_hours=5.0,
            influences=(),
        )
        now = T0 + timedelta(minutes=1)
        estimator.set_charging(True, now)
        estimator.set_raw(100.0, now + timedelta(minutes=1))
        self.assertAlmostEqual(
            estimator.signed_rate(), 20.0 * 100.0 / 85.0, places=6
        )
        estimator.tick(now + timedelta(minutes=16))
        self.assertAlmostEqual(estimator.signed_rate(), 0.0, places=6)

    def test_new_reading_is_taken_as_truth(self) -> None:
        estimator = self.make_estimator()
        estimator.set_influence("tracking", 1.0, T0)
        estimator.tick(T0 + timedelta(hours=1))
        self.assertLess(estimator.s, 75.0)
        # A fresh raw reading snaps the estimate back to the calibrated value.
        estimator.set_raw(70.0, T0 + timedelta(hours=1))
        expected = (70.0 - 20.0) / (100.0 - 20.0) * 100.0
        self.assertAlmostEqual(estimator.percent(), expected, places=6)

    def test_charge_and_unplug_do_not_jump(self) -> None:
        estimator = self.make_estimator()
        now = T0
        estimator.set_raw(50.0, now)
        before = estimator.percent()
        self.assertAlmostEqual(before, (50.0 - 20.0) / 80.0 * 100.0, places=6)
        now += timedelta(minutes=1)
        estimator.set_charging(True, now)
        now += timedelta(minutes=1)
        estimator.set_raw(51.02, now)
        charging = estimator.percent()
        self.assertGreater(charging, before)
        # One raw step forward is about 1.25 corrected points, not a jump.
        self.assertAlmostEqual(charging - before, 1.02 / 80.0 * 100.0, delta=0.6)
        now += timedelta(minutes=1)
        estimator.set_charging(False, now)
        now += timedelta(minutes=1)
        estimator.set_raw(50.0, now)
        self.assertAlmostEqual(estimator.percent(), before, delta=0.3)

    def test_learns_empty_anchor_from_shutdown(self) -> None:
        estimator = self.make_estimator(min_raw=0.0)
        now = T0 + timedelta(minutes=5)
        estimator.set_raw(20.0, now)
        estimator.set_raw(0.0, now + timedelta(minutes=1))
        self.assertEqual(estimator.min_raw, 20.0)
        self.assertEqual(estimator.percent(), 0.0)
        self.assertEqual(estimator.shutdowns, [20.0])

        # A two-step collapse under load (33 -> 1 -> 0) is still recorded.
        now += timedelta(hours=10)
        estimator.set_charging(True, now)
        estimator.set_raw(33.0, now + timedelta(minutes=1))
        estimator.set_charging(False, now + timedelta(hours=1))
        estimator.set_raw(1.02, now + timedelta(hours=1, minutes=1))
        estimator.set_raw(0.0, now + timedelta(hours=1, minutes=2))
        self.assertEqual(estimator.shutdowns, [20.0, 33.0])
        # The deepest shutdown gives the resting empty anchor.
        self.assertEqual(estimator.min_raw, 20.0)

    def test_charge_past_raw_100_and_top_reserve(self) -> None:
        estimator = self.make_estimator(top_reserve=5.0, post100_hours=6.0)
        now = T0 + timedelta(hours=1)
        estimator.set_charging(True, now)
        # Charging from 10% to raw 100% over 4.5 hours.
        for hour in range(1, 10):
            now += timedelta(minutes=30)
            raw = min(100.0, 10.0 + (100.0 - 10.0) * hour / 9.0)
            estimator.set_raw(raw, now)
        self.assertEqual(estimator.raw, 100.0)
        base = estimator.base_span
        capacity = estimator.capacity
        self.assertAlmostEqual(capacity, base + 5.0)
        # At raw 100 the normalised value is below 100 because charging goes on.
        self.assertLess(estimator.percent(), 100.0)
        self.assertGreater(estimator.percent(), 90.0)
        self.assertAlmostEqual(estimator.extended_percent(), 100.0, places=6)

        # Charging past raw 100 keeps raising both values at the same charge
        # rate until the learned top reserve is full.
        before = estimator.percent()
        for _ in range(12):
            now += timedelta(minutes=30)
            estimator.set_raw(100.0, now)
            estimator.tick(now)
        after = estimator.percent()
        self.assertGreater(after, before)
        self.assertGreater(estimator.extended_percent(), 100.0)
        self.assertAlmostEqual(after, 100.0, delta=0.1)

        # Finish the post-100 charge, then sit idle at raw 100 for 12 hours.
        full_percent = estimator.percent()
        self.assertAlmostEqual(full_percent, 100.0, delta=0.1)
        now += timedelta(minutes=1)
        estimator.set_charging(False, now)
        for _ in range(24):
            now += timedelta(minutes=30)
            estimator.tick(now)
        # The hidden reserve is consumed first, then the raw-100 floor holds.
        self.assertLess(estimator.percent(), full_percent)
        floor = 100.0 * base / capacity
        self.assertGreaterEqual(estimator.percent(), floor - 1e-6)
        self.assertGreaterEqual(estimator.s, base)
        # First raw drop anchors just below the floor, without a big jump.
        pct_before = estimator.percent()
        estimator.set_raw(100.0 - 100.0 / 98.0, now + timedelta(minutes=1))
        pct_after = estimator.percent()
        self.assertLessEqual(pct_after, pct_before)
        self.assertLess(pct_before - pct_after, 3.0)
        self.assertAlmostEqual(estimator.top_reserve, 5.0, delta=1.0)

    def test_slow_charge_session_scales_post100_progress(self) -> None:
        def charge_at(rate_per_hour: float):
            est = self.make_estimator(top_reserve=10.0, post100_hours=4.0)
            now = T0 + timedelta(minutes=1)
            est.set_raw(40.0, now)
            now += timedelta(minutes=1)
            est.set_charging(True, now)
            raw = 40.0
            step = rate_per_hour * 0.5
            while raw + step < 99.5:
                raw += step
                now += timedelta(minutes=30)
                est.set_raw(raw, now)
            now += timedelta(hours=(100.0 - raw) / rate_per_hour)
            est.set_raw(100.0, now)
            return est, now

        normal, normal_now = charge_at(20.0)
        slow, slow_now = charge_at(10.0)
        self.assertAlmostEqual(normal.session_charge_factor, 1.0, delta=0.05)
        self.assertAlmostEqual(slow.session_charge_factor, 0.5, delta=0.05)

        # After 0.5 hours of top-off, the normal session has filled the
        # 10-point reserve, but the slow session has filled only half.
        for est, now in ((normal, normal_now), (slow, slow_now)):
            est.set_raw(100.0, now + timedelta(hours=0.5))
            est.tick(now + timedelta(hours=0.5))
        self.assertAlmostEqual(normal.percent(), 100.0, delta=0.1)
        self.assertLess(slow.percent(), normal.percent())
        self.assertAlmostEqual(normal.time_to_full_hours(), 0.0, delta=0.01)
        self.assertAlmostEqual(slow.time_to_full_hours(), 0.5, delta=0.05)

        # The slow session keeps its measured rate until the reserve is full.
        slow.set_raw(100.0, slow_now + timedelta(hours=1.0))
        slow.tick(slow_now + timedelta(hours=1.0))
        self.assertAlmostEqual(slow.percent(), 100.0, delta=0.1)
        self.assertAlmostEqual(slow.time_to_full_hours(), 0.0, delta=0.01)

    def test_no_charging_sensor_infers_and_clears_post100_state(self) -> None:
        estimator = BatteryEstimator(
            min_raw=20.0,
            top_reserve=0.0,
            charge=20.0,
            influences=("tracking",),
            influence_priors={"tracking": 6.5},
            base_rate=0.5,
        )
        estimator.set_raw(40.0, T0)
        estimator.set_raw(50.0, T0 + timedelta(minutes=30))
        self.assertTrue(estimator.is_charging())
        estimator.set_raw(100.0, T0 + timedelta(hours=3))
        self.assertTrue(estimator.post100_started)
        self.assertAlmostEqual(estimator.session_charge_factor, 1.0, delta=0.05)

        # A falling gauge ends inferred charging without leaving stale state.
        estimator.set_raw(98.98, T0 + timedelta(hours=4))
        self.assertFalse(estimator.is_charging())
        self.assertFalse(estimator.post100_started)
        self.assertEqual(estimator.session_charge_factor, 1.0)

        # The next inferred charge cycle starts and reaches raw full cleanly.
        estimator.set_raw(60.0, T0 + timedelta(hours=10))
        estimator.set_raw(70.0, T0 + timedelta(hours=10, minutes=30))
        estimator.set_raw(100.0, T0 + timedelta(hours=12))
        self.assertTrue(estimator.post100_started)
        self.assertTrue(estimator.at_raw_full())
        self.assertAlmostEqual(estimator.percent(), 100.0, delta=0.1)
        self.assertEqual(estimator.time_to_full_hours(), 0.0)

    def test_rate_refit_recovers_synthetic_rates(self) -> None:
        estimator = BatteryEstimator(
            min_raw=15.0,
            influences=("tracking", "signal"),
            influence_priors={"tracking": 3.0, "signal": 0.5},
            base_rate=0.5,
            half_life_days=14.0,
        )
        base_time = T0 - timedelta(days=1)
        for index in range(60):
            timestamp = base_time + timedelta(minutes=index * 10)
            estimator.observations.append((timestamp, [1.0, 1.0, 0.0], 6.4))
            estimator.observations.append((timestamp, [1.0, 0.0, 0.0], 0.4))
            estimator.observations.append((timestamp, [1.0, 0.0, 1.0], 0.9))
        estimator.refit_rates(T0)
        self.assertAlmostEqual(estimator.base_rate, 0.4, delta=0.12)
        self.assertAlmostEqual(estimator.influence_rates["tracking"], 6.0, delta=0.6)
        self.assertAlmostEqual(estimator.influence_rates["signal"], 0.5, delta=0.2)

        # Prediction uses the learned rates.
        estimator.set_influence("tracking", 0.0, T0)
        estimator.set_influence("signal", 0.0, T0)
        low = estimator.discharge_rate()
        estimator.set_influence("signal", 1.0, T0)
        high = estimator.discharge_rate()
        estimator.set_influence("tracking", 1.0, T0)
        tracking = estimator.discharge_rate()
        self.assertLess(low, high)
        self.assertGreater(tracking, high + 4.0)

    def test_any_number_of_influences_adds_drain(self) -> None:
        estimator = self.make_estimator(
            influences=("tracking", "cadence"),
            influence_priors={"tracking": 6.5, "cadence": 0.2},
        )
        estimator.set_influence("tracking", 1.0, T0)
        estimator.set_influence("cadence", 1.0, T0)
        urgent = estimator.discharge_rate()
        estimator.set_influence("cadence", 0.5, T0)
        standard = estimator.discharge_rate()
        estimator.set_influence("cadence", 0.0, T0)
        economy = estimator.discharge_rate()
        self.assertAlmostEqual(urgent - standard, 0.1, places=6)
        self.assertAlmostEqual(standard - economy, 0.1, places=6)

        # Unknown keys are ignored and the base rate remains when no sensor is active.
        estimator.set_influence("unknown", 1.0, T0)
        estimator.set_influence("tracking", 0.0, T0)
        self.assertAlmostEqual(estimator.discharge_rate(), 0.5, places=6)

        bare = self.make_estimator(influences=())
        self.assertAlmostEqual(bare.discharge_rate(), 0.5, places=6)

    def test_restore_resets_rates_when_sensor_set_changes(self) -> None:
        estimator = self.make_estimator(
            influences=("tracking", "cadence"),
            influence_priors={"tracking": 6.5, "cadence": 0.2},
        )
        estimator.base_rate = 0.4
        estimator.influence_rates["cadence"] = 0.3
        estimator.min_raw = 17.35
        estimator.observations.append((T0, [1.0, 1.0, 1.0], 6.0))
        stored = estimator.export_state()

        same = BatteryEstimator(
            influences=("tracking", "cadence"),
            influence_priors={"tracking": 6.5, "cadence": 0.2},
        )
        same.restore_state(stored)
        self.assertEqual(same.min_raw, 17.35)
        self.assertAlmostEqual(same.base_rate, 0.4, places=6)
        self.assertAlmostEqual(same.influence_rates["cadence"], 0.3, places=6)
        self.assertEqual(len(same.observations), 1)

        changed = BatteryEstimator(
            influences=("tracking",),
            influence_priors={"tracking": 6.5},
            base_rate=0.3,
        )
        changed.restore_state(stored)
        self.assertEqual(changed.min_raw, 17.35)
        self.assertAlmostEqual(changed.base_rate, 0.3, places=6)
        self.assertEqual(changed.influence_rates, {"tracking": 6.5})
        self.assertEqual(changed.observations, [])


class ReplayTests(unittest.TestCase):
    def test_replay_attached_history(self) -> None:
        csv_path = ROOT / "history(1).csv"
        if not csv_path.exists():
            self.skipTest("attached history file is not present")
        from replay_history import build_events, load_csv, replay  # noqa: PLC0415

        events = build_events(load_csv(csv_path))
        estimator, samples = replay(events)
        snapshot = estimator.snapshot()
        self.assertAlmostEqual(snapshot["min_raw"], 17.35, delta=0.5)
        self.assertGreater(snapshot["top_reserve"], 2.0)
        self.assertLess(snapshot["top_reserve"], 8.0)
        self.assertGreater(snapshot["post100_hours"], 4.0)
        self.assertLess(snapshot["post100_hours"], 8.0)
        self.assertAlmostEqual(snapshot["step"], 100.0 / 98.0, delta=0.02)
        self.assertGreaterEqual(snapshot["observations"], 500)
        self.assertGreater(snapshot["base_rate"], 0.05)
        self.assertLess(snapshot["base_rate"], 0.5)
        self.assertGreater(snapshot["influence_rates"]["status"], 5.0)
        self.assertGreater(snapshot["influence_rates"]["signal"], 0.1)
        self.assertGreaterEqual(snapshot["shutdown_samples"], 3)

        # Every raw zero reading is reported as 0%.
        zero_samples = [
            pct
            for _timestamp, raw, pct, _ext, _snap in samples
            if raw is not None and raw <= 0.01
        ]
        self.assertTrue(zero_samples)
        self.assertTrue(all(pct is not None and pct < 0.01 for pct in zero_samples))


if __name__ == "__main__":
    unittest.main()
