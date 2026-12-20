# Battery Estimator

A generic Home Assistant custom integration that corrects a coarse, load-dependent battery gauge. It was built and tuned with a PitPat GPS dog tracker, but it works with any battery sensor that reports a rough percentage and optional companion entities.

## What it does

- **New readings are truth.** When the tracker reports a new battery level, the estimate snaps to that level (calibrated).
- **Smooth between readings.** Between reports, the estimate moves at a learned rate. The rate is a base idle rate plus one learned extra rate for each selected discharge sensor. For a PitPat tracker, the defaults are tracking status, phone home cadence and signal strength, so fast drain while tracking, different phone home cadence and stronger signal are visible.
- **Flexible inputs.** At setup, choose the charging sensor and any number of sensors that affect battery drain. Select as many or as few as you want, including none. Calibration still uses the battery sensor and the learned empty and full points.
- **Charges past raw 100%.** When raw 100% is reached while charging, the estimate keeps rising at the same rate as before raw 100% while the hidden reserve fills, then stops at the learned maximum.
- **Handles slow charge sessions.** It measures the charge speed below raw 100% in the current session. If that session is slower than usual (for example a misaligned wireless charger), the estimate keeps rising at that same slower rate after raw 100% too.
- **Learns the real empty and full points.**
  - Empty: the raw level when the device shuts down (raw 0) becomes `min_raw`.
  - Full: the extra charge time after raw 100% and the energy used after unplugging at raw 100% become the top reserve and post-100 charge time.
- **Re-learns rates daily.** A small weighted EM fit recalculates the base rate and the extra rate for each selected sensor once per day from recent anchors, with a 14-day half-life and priors. It runs in plain Python and needs very little CPU.

## Installation

1. Add `https://github.com/MarcMush/battery_estimator` to HACS as a custom repository, or copy `custom_components/battery_estimator` to your Home Assistant `config/custom_components/` folder.
2. Restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration → Battery Estimator**.
4. Select the raw battery sensor (for example `sensor.tracker_battery_level`).
5. In the next step, check the inputs:
   - **Charging sensor** (optional). This is needed to learn the top reserve and the post-100 charge time.
   - **Sensors that affect battery drain** (optional). Select any number of entities, or leave the list empty.
   For a PitPat tracker, the integration preselects:
   - the **tracking status** sensor (`..._tracking_status` or `..._live_tracking_status`)
   - the **phone home cadence** or **GPS mode** select (`..._phone_home_cadence` or `..._gps_mode`), which maps Economy, Standard and Urgent to different drain levels
   - the **signal strength** sensor

   You do not need the separate tracking mode sensor or the live tracking binary sensor. Tracking status already covers Not tracking, Waiting for connection, Listening for satellites and Tracking/Live tracking. Leave those two sensors out unless you want them.
6. Keep **Import recent Recorder history** enabled to learn calibration and rates immediately. The import uses up to the last 30 days, limited by your Recorder retention. Home Assistant keeps 10 days by default; set `purge_keep_days` to 30 (and restart Home Assistant) if you want a full 30-day import. This uses the public `recorder.get_history` action. If saved calibration is still empty, setup imports history again to fill it. If Recorder is unavailable or has less history, the integration still works and learns from the available data.

## Result

Five sensors appear, attached to the tracker device:

- `sensor.estimated_battery`: corrected battery percent, `0` to `100` (one decimal). It uses the learned minimum and maximum, so raw `min_raw` maps to `0%` and raw `100 + top reserve` maps to `100%`.
  - Attribute `unadjusted_percent`: the smoothed raw-equivalent estimate, from `min_raw` up to `100 + top reserve`, without min/max correction.
  - Attribute `extended_percent`: percent of the raw span. It goes above `100` while charging past raw 100%, up to `max_extended_percent`.
  - Other attributes show the raw level, learned `min_raw`, learned max raw level, top reserve, post-100 charge time, learned base rate, learned extra rate for each selected sensor, current value of each influence (0 to 1), signed `current_rate_per_hour`, raw discharge and charge rates, `charge_speed_factor`, and time to empty/full.
- `sensor.estimated_battery_unadjusted`: the same smoothed raw-equivalent estimate, without applying the learned min/max correction. It can go above `100` while charging past raw 100%, up to `100 + top reserve`.
- `sensor.estimated_battery_minimum`: raw battery level that means empty (`min_raw`), in percent. It is learned from shutdowns.
- `sensor.estimated_battery_maximum`: raw-equivalent battery level when truly full (`100 + top reserve`), in percent. It can be above `100` because charging continues past raw 100%.
- `sensor.estimated_battery_rate`: signed rate of the corrected battery estimate in `%/h`. Negative while discharging, positive while charging, and `0` when charging is complete. It uses the corrected percent scale and the active discharge sensors.

## Options

Open the integration → **Configure** to change:

- update interval (30 to 600 seconds, default 60)
- sensors that affect battery drain (any number, including none)
- half-life for daily rate recalculation (days)

When you change the selected discharge sensors, the integration keeps the learned empty point, top reserve and charge learning. It resets the discharge rates and fills them again from Recorder history when history import is enabled.

## Data findings from a 31-day development history

- Raw resolution is `100 / 98 ≈ 1.02` points.
- Idle drain at low signal (20–40): about `0.36–0.43 %/h`. The fit splits this into a base rate and an Urgent phone home cadence extra.
- Idle drain when signal reads 60–80: about `0.8–0.94 %/h`. In this history that mostly happened after Dec 14, so signal and time changed together. The data cannot prove that signal causes the extra drain. The model learns a signal extra rate, and removing the signal sensor from the discharge list removes that term.
- Live tracking: about `7.2 %/h` total (raw intervals: median about `6.1 %/h`, mean about `7.8 %/h`).
- Find my dog only added about `+0.2 %/h` on top of tracking in this history. That is small compared with tracking, so tracking status alone is used by default and tracking mode is not needed.
- Phone home cadence was always Urgent in this history, so the data cannot measure the difference between Economy, Standard and Urgent. The model starts with a small cadence extra (`0 %/h` for Economy, `0.10 %/h` for Standard and `0.20 %/h` for Urgent on top of the base rate) and learns it when cadence changes.
- Charging below raw 100%: `17.0` to `26.7 %/h`, average about `23 %/h`. The last charge (Dec 16–17) was slow at about `17.0 %/h`; an early charge on Nov 27 was also slow at about `17.4 %/h`.
- Raw 100% was followed by `1.8` to `8.4` hours of continued charging (median about `6.2 h`).
- Shutdowns occurred at raw `17.35%` (twice) and `32.65%` (once, under Find my dog/tracking load).
- The replay of the CSV ends with about `min_raw = 17.35`, `top_reserve = 4.5`, `post100_hours = 6.16`, base rate `0.26 %/h`, tracking status extra `6.31 %/h`, cadence extra `0.17 %/h`, signal extra `0.39 %/h`, and all raw-0 shutdowns are reported as `0%`.

## Limits

- A shutdown under heavy load can happen earlier than the resting empty point. The estimator uses the deepest recent shutdown as the empty anchor, so one early shutdown does not lower the anchor permanently.
- The top reserve and post-100 charge time are learned at the end of a complete charge cycle. Before the first full cycle they start at zero, so the gauge behaves like the calibrated raw percentage.
- Learning the top reserve and top-off time needs a charging sensor so unplugging at raw 100% is visible. Without a charging sensor, rising raw readings infer charging and the gauge still anchors below raw 100%, but it cannot learn the extra charge past raw 100%.
- The integration is generic: it maps common tracking labels, phone home cadence levels and signal values (percent, 0–5 bars, or negative dBm). For other selected sensors, on/true/home/open or a number above zero counts as active (1), and off/false/none/idle/closed or zero counts as inactive (0). A selected sensor adds its learned extra rate when active. If your sensor uses other labels, adjust `map_influence_state` and `influence_prior` in `coordinator.py`.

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
