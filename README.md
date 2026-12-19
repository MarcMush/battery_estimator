# Battery Estimator

A generic Home Assistant custom integration that corrects a coarse, load-dependent battery gauge. It was built and tuned with a PitPat GPS dog tracker, but it works with any battery sensor that reports a rough percentage and optional companion entities.

## What it does

- **New readings are truth.** When the tracker reports a new battery level, the estimate snaps to that level (calibrated).
- **Smooth between readings.** Between reports, the estimate moves at a learned rate. The rate depends on tracking load, signal strength and Find my dog mode, so fast drain while tracking is visible.
- **Charges past raw 100%.** When raw 100% is reached while charging, the estimate keeps rising toward 100% while the charger tops up the hidden reserve.
- **Handles slow charge sessions.** It measures the charge speed below raw 100% in the current session. If that session is slower than usual (for example a misaligned wireless charger), the post-100 top-off is stretched by the same factor. The learned typical top-off time is stored in normal-speed hours.
- **Learns the real empty and full points.**
  - Empty: the raw level when the device shuts down (raw 0) becomes `min_raw`.
  - Full: the extra charge time after raw 100% and the energy used after unplugging at raw 100% become the top reserve and post-100 charge time.
- **Re-learns rates daily.** A small weighted EM fit recalculates the discharge weights once per day from recent anchors, with a 14-day half-life and priors. It runs in plain Python and needs very little CPU.

## Installation

1. Add `https://github.com/MarcMush/battery_estimator` to HACS as a custom repository, or copy `custom_components/battery_estimator` to your Home Assistant `config/custom_components/` folder.
2. Restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration → Battery Estimator**.
4. Select the raw battery sensor (for example `sensor.tracker_battery_level`).
5. In the next step, check the automatically found companion entities:
   - charging sensor
   - tracking status sensor
   - tracking mode sensor
   - live tracking binary sensor
   - signal strength sensor
6. Keep **Import recent Recorder history** enabled to learn calibration and rates immediately. The import uses up to the last 30 days, limited by your Recorder retention. Home Assistant keeps 10 days by default; set `purge_keep_days` to 30 (and restart Home Assistant) if you want a full 30-day import. This uses the public `recorder.get_history` action. If Recorder is unavailable or has less history, the integration still works and learns from the available data.

## Result

A new sensor appears, normally `sensor.estimated_battery`, attached to the tracker device.

- State: corrected battery percent, `0` to `100` (one decimal).
- Attribute `extended_percent`: percent of the raw span. It goes above `100` while charging past raw 100%, up to `max_extended_percent`.
- Other attributes show the raw level, learned `min_raw`, top reserve, post-100 charge time, learned rates, current discharge rate, `charge_speed_factor`, tracking load, signal, and time to empty/full.

## Options

Open the integration → **Configure** to change:

- update interval (30 to 600 seconds, default 60)
- use signal strength in the discharge model
- learn a separate Find my dog rate
- half-life for daily rate recalculation (days)

## Data findings from a 31-day development history

- Raw resolution is `100 / 98 ≈ 1.02` points.
- Idle drain at low signal (20–40): about `0.36–0.43 %/h`.
- Idle drain when signal reads 60–80: about `0.8–0.94 %/h`. In this history that mostly happened after Dec 14, so signal and time changed together. The data cannot prove that signal causes the extra drain. The model learns both idle rates, and the `use_signal` option can turn signal off so one idle rate is learned from recent data.
- Live tracking: about `7.2 %/h` total (raw intervals: median about `6.1 %/h`, mean about `7.8 %/h`).
- Find my dog: about `+0.2 %/h` extra.
- Charging below raw 100%: `17.0` to `26.7 %/h`, average about `23 %/h`. The last charge (Dec 16–17) was slow at about `17.0 %/h`; an early charge on Nov 27 was also slow at about `17.4 %/h`.
- Raw 100% was followed by `1.8` to `8.4` hours of continued charging (median about `6.2 h`).
- Shutdowns occurred at raw `17.35%` (twice) and `32.65%` (once, under Find my dog/tracking load).
- The replay of the CSV ends with about `min_raw = 17.35`, `top_reserve = 4.6`, `post100_hours = 6.16`, and all raw-0 shutdowns are reported as `0%`.

## Limits

- A shutdown under heavy load can happen earlier than the resting empty point. The estimator uses the deepest recent shutdown as the empty anchor, so one early shutdown does not lower the anchor permanently.
- The top reserve and post-100 charge time are learned at the end of a complete charge cycle. Before the first full cycle they start at zero, so the gauge behaves like the calibrated raw percentage.
- Learning the top reserve and top-off time needs a charging sensor so unplugging at raw 100% is visible. Without a charging sensor, rising raw readings infer charging and the gauge still anchors below raw 100%, but it cannot learn the extra charge past raw 100%.
- The integration is generic: it maps common tracking labels and normalizes signal values (percent, 0–5 bars, or negative dBm). If your tracker uses other labels, adjust `map_tracking_load` in `coordinator.py`.

## AI disclosure

This integration and its documentation were generated with AI assistance. Review the code before you rely on it.

## License

MIT License. See [LICENSE](LICENSE).

## Development checks

```bash
python3 -m unittest discover -s tests -v
python3 tools/replay_history.py your_history.csv --verbose
```

The history CSV is not included in this repository. The pure estimator has no Home Assistant dependency. The controller tests use small fake HA modules because Home Assistant is not installed in this workspace.
