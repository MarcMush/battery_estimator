#!/usr/bin/env python3
"""Replay a Home Assistant history CSV through the battery estimator.

Usage:
    python3 tools/replay_history.py "history(1).csv"
    python3 tools/replay_history.py "history(1).csv" --verbose
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import csv
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "custom_components" / "battery_estimator"))

from engine import BatteryEstimator  # noqa: E402

PRIORS = {"status": 7.2, "cadence": 0.2, "signal": 0.3}


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def load_csv(path: Path) -> dict[str, list[tuple[datetime, str]]]:
    rows: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            entity = row["entity_id"]
            short = entity.split(".")[-1]
            rows[short].append((parse_time(row["last_changed"]), row["state"]))
    for values in rows.values():
        values.sort()
    return rows


def find_entity(rows: dict[str, list], suffix: str) -> list[tuple[datetime, str]]:
    for name, values in rows.items():
        if name == suffix or name.endswith("_" + suffix):
            return values
    return []


def clamp(value: float, low: float, high: float) -> float:
    return low if value < low else high if value > high else value


def tracking_load(state: str) -> float:
    text = state.lower()
    if "not track" in text or "idle" in text or text in ("off", "none"):
        return 0.0
    if "wait" in text:
        return 0.25
    if "listen" in text or "satellite" in text:
        return 0.75
    if "track" in text or "live" in text or "walk" in text or "find" in text:
        return 1.0
    return 0.0


def cadence_level(state: str) -> float | None:
    text = state.strip().lower()
    if text in ("economy", "eco"):
        return 0.0
    if text == "standard":
        return 0.5
    if text == "urgent":
        return 1.0
    return None


def signal_level(state: str) -> float | None:
    try:
        value = float(state)
    except (TypeError, ValueError):
        return None
    if value < 0:
        normalized = clamp((value + 120.0) / 70.0 * 100.0, 0.0, 100.0)
    elif value <= 5.0:
        normalized = clamp(value * 25.0, 0.0, 100.0)
    else:
        normalized = clamp(value, 0.0, 100.0)
    return clamp((normalized - 40.0) / 20.0, 0.0, 1.0)


def build_events(rows: dict[str, list]) -> list[tuple[datetime, int, str, object]]:
    events: list[tuple[datetime, int, str, object]] = []

    for timestamp, state in find_entity(rows, "battery_level"):
        try:
            value = float(state)
        except (TypeError, ValueError):
            continue
        events.append((timestamp, 0, "battery", value))

    for timestamp, state in find_entity(rows, "charging_status") or find_entity(rows, "charging"):
        if state in ("on", "off"):
            events.append((timestamp, 1, "charging", state == "on"))

    statuses = find_entity(rows, "live_tracking_status") or find_entity(rows, "tracking_status")
    if not statuses:
        statuses = find_entity(rows, "live_tracking_mode") or find_entity(rows, "tracking_mode")
    for timestamp, state in statuses:
        if state not in ("unavailable", "unknown", ""):
            events.append((timestamp, 2, "status", tracking_load(state)))

    cadences = find_entity(rows, "phone_home_cadence") or find_entity(rows, "gps_mode")
    for timestamp, state in cadences:
        level = cadence_level(state)
        if level is not None:
            events.append((timestamp, 3, "cadence", level))

    for timestamp, state in find_entity(rows, "signal_strength"):
        level = signal_level(state)
        if level is not None:
            events.append((timestamp, 4, "signal", level))

    events.sort(key=lambda item: (item[0], item[1]))
    if events and not cadences:
        # The development history stayed in Urgent cadence.
        events.insert(0, (events[0][0], -1, "cadence", 1.0))
    return events


def replay(events, *, min_raw=0.0, top_reserve=0.0, post100_hours=6.0,
           use_signal=True, tick_seconds=60):
    influences = ["status", "cadence"]
    if use_signal:
        influences.append("signal")
    estimator = BatteryEstimator(
        min_raw=min_raw,
        top_reserve=top_reserve,
        post100_hours=post100_hours,
        influences=influences,
        influence_priors={key: PRIORS[key] for key in influences},
    )
    samples = []
    if not events:
        return estimator, samples

    start = events[0][0]
    current = start
    index = 0
    step = timedelta(seconds=tick_seconds)

    def apply(event):
        timestamp, _priority, kind, value = event
        if kind == "battery":
            estimator.set_raw(value, timestamp)
        elif kind == "charging":
            estimator.set_charging(value, timestamp)
        elif kind in estimator.influence_values:
            estimator.set_influence(kind, value, timestamp)

    end = events[-1][0] + timedelta(minutes=1)
    while current <= end:
        while index < len(events) and events[index][0] <= current:
            apply(events[index])
            index += 1
        estimator.tick(current)
        samples.append(
            (
                current,
                estimator.raw,
                estimator.percent(),
                estimator.extended_percent(),
                estimator.snapshot(),
            )
        )
        current += step
    return estimator, samples


def evaluate(events, samples, verbose=False):
    estimator = samples[-1][-1] if samples else None
    batteries = [(e[0], e[3]) for e in events if e[2] == "battery"]
    print(f"Raw battery readings : {len(batteries)}")
    print(f"Replay final state   : {json.dumps(estimator, default=str)}")
    if not batteries:
        return

    # Sample key events by looking up the estimator snapshot just after them.
    sample_by_time = {}
    for timestamp, _raw, pct, ext, est in samples:
        sample_by_time[timestamp] = (pct, ext, est)

    # Show a few representative points.
    if verbose:
        print("\nRaw -> corrected around charge, plateau and shutdown:")
        for timestamp, raw in batteries:
            near = min(sample_by_time, key=lambda t: abs((t - timestamp).total_seconds())) if sample_by_time else None
            if near is None:
                continue
            pct, ext, est = sample_by_time[near]
            print(
                f"{timestamp.strftime('%m-%d %H:%M')} raw={raw:6.2f} "
                f"corrected={pct:6.2f} extended={ext:6.2f} "
                f"min={est['min_raw']:5.2f} top={est['top_reserve']:4.2f} "
                f"post100={est['post100_hours']:4.1f} h"
            )

    # Basic anchor checks: raw zero points and full-charge tail.
    zeros = [t for t, raw in batteries if raw <= 0.01]
    for timestamp in zeros:
        nearest = min(sample_by_time, key=lambda t: abs((t - timestamp).total_seconds()))
        pct = sample_by_time[nearest][0]
        print(f"Shutdown {timestamp.strftime('%m-%d %H:%M')}: corrected={pct:.2f}% (want ~0)")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("csv_path", type=Path)
    parser.add_argument("--min-raw", type=float, default=0.0)
    parser.add_argument("--top-reserve", type=float, default=0.0)
    parser.add_argument("--post100-hours", type=float, default=6.0)
    parser.add_argument("--no-signal", action="store_true")
    parser.add_argument("--tick-seconds", type=int, default=60)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    rows = load_csv(args.csv_path)
    print("Entities:", ", ".join(sorted(rows)))
    events = build_events(rows)
    estimator, samples = replay(
        events,
        min_raw=args.min_raw,
        top_reserve=args.top_reserve,
        post100_hours=args.post100_hours,
        use_signal=not args.no_signal,
        tick_seconds=args.tick_seconds,
    )
    evaluate(events, samples, args.verbose)


if __name__ == "__main__":
    main()
