"""Pure-Python battery estimator for coarse, load-dependent battery gauges.

No Home Assistant imports live here so the model can be replayed and tested
with plain Python on a laptop or on a weak CPU.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


def clamp(value: float, low: float, high: float) -> float:
    """Clamp value into [low, high]."""
    return low if value < low else high if value > high else value


# Percent points per hour.
DEFAULT_BASE_RATE = 0.30
DEFAULT_INFLUENCE_RATE = 0.5
PRIOR_HOURS = 1.0

# A "step" is one raw gauge increment (1% for coarse gauges).
DEFAULT_STEP = 1.0
MAX_OBSERVATIONS = 2500
MAX_SHUTDOWNS = 10


class BatteryEstimator:
    """Estimate usable state of charge from a coarse, load-dependent gauge.

    The estimator works in "raw-equivalent percent points" (``s``):

    * ``s = 0`` is the learned empty point (``min_raw`` in raw sensor units).
    * ``s = base_span`` corresponds to raw ``raw_max`` (100%).
    * ``s = capacity = base_span + top_reserve`` is the true full point after
      charging continues past raw 100%.

    The public ``percent`` value maps this to 0..100% of usable capacity.
    ``extended_percent`` maps raw 0..100 onto 0..100% before the top reserve,
    so it climbs above 100% while charging continues past raw 100%.
    """

    def __init__(
        self,
        *,
        min_raw: float = 0.0,
        top_reserve: float = 0.0,
        post100_hours: float = 6.0,
        charge: float = 23.0,
        influences: tuple[str, ...] | list[str] = (),
        influence_priors: dict[str, float] | None = None,
        base_rate: float = DEFAULT_BASE_RATE,
        half_life_days: float = 14.0,
        raw_max: float = 100.0,
        step: float = DEFAULT_STEP,
    ) -> None:
        self.min_raw = clamp(float(min_raw), 0.0, 95.0)
        self.top_reserve = clamp(float(top_reserve), 0.0, 25.0)
        self.post100_hours = clamp(float(post100_hours), 0.25, 24.0)
        self.raw_max = float(raw_max)
        self.step = clamp(float(step), 0.05, 10.0)
        self.half_life_days = half_life_days

        # Discharge model: one base rate plus one learned extra rate for each
        # configured influence sensor. Sensor values are 0..1.
        self.influences = tuple(dict.fromkeys(str(key) for key in influences))
        self.base_prior = clamp(float(base_rate), 0.02, 5.0)
        self.base_rate = self.base_prior
        priors = influence_priors or {}
        self.influence_priors = {
            key: clamp(
                float(priors.get(key, DEFAULT_INFLUENCE_RATE)), 0.0, 50.0
            )
            for key in self.influences
        }
        self.influence_rates = dict(self.influence_priors)
        self.r_charge = clamp(float(charge), 1.0, 100.0)

        self.shutdowns: list[float] = []

        # Current inputs.
        self.raw: float | None = None
        self.charging: bool | None = None  # None means no charging sensor
        self.inferred_charging = False
        self.influence_values = {key: 0.0 for key in self.influences}

        # Estimate.
        self.s: float | None = None
        self.last_time: datetime | None = None
        self.post100_started = False
        self.full_start_time: datetime | None = None
        self.post100_elapsed = 0.0
        self.post100_last_on: datetime | None = None
        self.plateau_candidate = False
        self.plateau_energy = 0.0
        self.zero_origin_raw: float | None = None

        # Learning state.
        self.observations: list[tuple[datetime, list[float], float]] = []
        self.last_refit: datetime | None = None
        self.pending = [0.0] * (1 + len(self.influences))
        self.pending_dt = 0.0
        self.pending_valid = False
        self.session_start_raw: float | None = None
        self.session_start_time: datetime | None = None
        # Current charging session speed relative to the typical charge rate.
        # 1.0 = typical, 0.5 = half speed (for example poor wireless alignment).
        self.session_charge_factor = 1.0
        # Measured speed of the current charging session, in raw points per
        # hour. It is kept for the post-100 top-off so the estimate keeps the
        # same rate as before raw 100%.
        self.session_charge_rate: float | None = None

    # ------------------------------------------------------------------
    # Read-only properties / helpers
    # ------------------------------------------------------------------
    @property
    def base_span(self) -> float:
        """Usable raw span from empty threshold to raw 100%."""
        return max(1.0, self.raw_max - self.min_raw)

    @property
    def capacity(self) -> float:
        """Total usable capacity including post-100 top reserve."""
        return self.base_span + max(0.0, self.top_reserve)

    def is_charging(self) -> bool:
        if self.charging is not None:
            return self.charging
        return self.inferred_charging

    def at_raw_full(self, raw: float | None = None) -> bool:
        """Return True when a raw value is at the gauge's full plateau."""
        value = self.raw if raw is None else raw
        return value is not None and value >= self.raw_max - self.step / 2.0

    def percent(self) -> float | None:
        """Usable state of charge, clamped to 0..100%."""
        if self.s is None:
            return None
        return clamp(100.0 * self.s / self.capacity, 0.0, 100.0)

    def unadjusted_percent(self) -> float | None:
        """Estimated raw-equivalent level, up to 100% plus the top reserve."""
        if self.s is None:
            return None
        max_raw = self.raw_max + max(0.0, self.top_reserve)
        return clamp(self.s + self.min_raw, 0.0, max_raw)

    def extended_percent(self) -> float | None:
        """Raw-equivalent SOC; can exceed 100% while charging past raw 100%."""
        if self.s is None:
            return None
        return 100.0 * self.s / self.base_span

    def _post100_charge_rate(self) -> float:
        """Charge rate in raw points per hour for the post-100 top-off."""
        if self.session_charge_rate is not None:
            return self.session_charge_rate
        return self.r_charge

    def time_to_full_hours(self) -> float | None:
        """Estimated charging time left at the current charging speed."""
        if self.s is None or not self.is_charging():
            return None
        if self.at_raw_full() and self.post100_started:
            rate = self._post100_charge_rate()
        else:
            rate = self.r_charge
        return max(0.0, (self.capacity - self.s) / max(rate, 0.1))

    def discharge_rate(self) -> float:
        """Return predicted raw-gauge discharge rate in points per hour."""
        total = self.base_rate
        for key in self.influences:
            total += self.influence_rates[key] * clamp(
                self.influence_values.get(key, 0.0), 0.0, 1.0
            )
        return max(0.02, total)

    def signed_rate(self) -> float | None:
        """Return corrected battery change in percent points per hour.

        Positive while charging and negative while discharging.
        """
        if self.s is None:
            return None
        scale = 100.0 / self.capacity
        if not self.is_charging():
            return -self.discharge_rate() * scale
        if self.s >= self.capacity:
            return 0.0
        if self.at_raw_full() and self.post100_started:
            return self._post100_charge_rate() * scale
        return self.r_charge * scale

    def rate_feature(self, hours: float) -> list[float]:
        """Exposure vector for a time slice of length ``hours``."""
        return [hours] + [
            clamp(self.influence_values.get(key, 0.0), 0.0, 1.0) * hours
            for key in self.influences
        ]

    def snapshot(self) -> dict:
        """Small diagnostic dictionary for sensors and logs."""
        pct = self.percent()
        unadjusted = self.unadjusted_percent()
        ext = self.extended_percent()
        signed_rate = self.signed_rate()
        return {
            "percent": round(pct, 2) if pct is not None else None,
            "unadjusted_percent": (
                round(unadjusted, 2) if unadjusted is not None else None
            ),
            "extended_percent": round(ext, 2) if ext is not None else None,
            "raw": self.raw,
            "min_raw": round(self.min_raw, 2),
            "top_reserve": round(self.top_reserve, 2),
            "post100_hours": round(self.post100_hours, 2),
            "base_rate": round(self.base_rate, 3),
            "influence_rates": {
                key: round(rate, 3)
                for key, rate in self.influence_rates.items()
            },
            "influence_values": {
                key: round(value, 2)
                for key, value in self.influence_values.items()
            },
            "charge_rate": round(self.r_charge, 2),
            "charge_speed_factor": round(self.session_charge_factor, 2),
            "step": round(self.step, 4),
            "charging": self.is_charging(),
            "rate_now": round(self.discharge_rate(), 3),
            "signed_rate": (
                round(signed_rate, 3) if signed_rate is not None else None
            ),
            "observations": len(self.observations),
            "shutdown_samples": len(self.shutdowns),
        }

    # ------------------------------------------------------------------
    # Persistence of learned state (runtime state is rebuilt by the host)
    # ------------------------------------------------------------------
    def export_state(self) -> dict[str, object]:
        """Return learned state for storage or copying."""
        return {
            "min_raw": self.min_raw,
            "top_reserve": self.top_reserve,
            "post100_hours": self.post100_hours,
            "step": self.step,
            "r_charge": self.r_charge,
            "influences": list(self.influences),
            "base_rate": self.base_rate,
            "influence_rates": dict(self.influence_rates),
            "shutdowns": list(self.shutdowns),
            "observations": [
                [timestamp.isoformat(), [round(v, 6) for v in feature], round(drop, 6)]
                for timestamp, feature, drop in self.observations
            ],
            "last_refit": self.last_refit.isoformat() if self.last_refit else None,
        }

    def restore_state(self, data: dict) -> None:
        """Restore learned state, keeping defaults for invalid fields."""
        def number(key: str, default: float, low: float, high: float) -> float:
            try:
                return clamp(float(data.get(key, default)), low, high)
            except (TypeError, ValueError):
                return default

        self.min_raw = number("min_raw", self.min_raw, 0.0, 95.0)
        self.top_reserve = number("top_reserve", self.top_reserve, 0.0, 25.0)
        self.post100_hours = number(
            "post100_hours", self.post100_hours, 0.25, 24.0
        )
        self.step = number("step", self.step, 0.05, 10.0)
        self.r_charge = number("r_charge", self.r_charge, 1.0, 100.0)

        same_model = (
            isinstance(data.get("influences"), list)
            and tuple(data["influences"]) == self.influences
        )
        self.observations = []
        self.last_refit = None
        if same_model:
            self.base_rate = number("base_rate", self.base_prior, 0.02, 5.0)
            stored_rates = data.get("influence_rates")
            if isinstance(stored_rates, dict):
                for key in self.influences:
                    if key not in stored_rates:
                        continue
                    try:
                        self.influence_rates[key] = clamp(
                            float(stored_rates[key]), 0.0, 50.0
                        )
                    except (TypeError, ValueError):
                        continue
        else:
            # The selected sensors changed. Keep calibration and charging
            # learning, but learn the discharge model again for the new set.
            self.base_rate = self.base_prior
            self.influence_rates = dict(self.influence_priors)

        shutdowns = data.get("shutdowns")
        if isinstance(shutdowns, list):
            restored_shutdowns: list[float] = []
            for item in shutdowns:
                try:
                    restored_shutdowns.append(clamp(float(item), 0.0, 100.0))
                except (TypeError, ValueError):
                    continue
            self.shutdowns = restored_shutdowns[-MAX_SHUTDOWNS:]

        observations = data.get("observations")
        if same_model and isinstance(observations, list):
            expected = 1 + len(self.influences)
            restored: list[tuple[datetime, list[float], float]] = []
            for item in observations:
                try:
                    timestamp = datetime.fromisoformat(str(item[0]))
                    feature = [float(v) for v in item[1]]
                    drop = float(item[2])
                except (TypeError, ValueError, IndexError):
                    continue
                if len(feature) == expected and timestamp.tzinfo is not None:
                    restored.append((timestamp, feature, drop))
            self.observations = restored[-MAX_OBSERVATIONS:]

            refit = data.get("last_refit")
            if refit:
                try:
                    timestamp = datetime.fromisoformat(str(refit))
                except ValueError:
                    timestamp = None
                if timestamp is not None and timestamp.tzinfo is not None:
                    self.last_refit = timestamp

    def reset_runtime(self) -> None:
        """Reset live inputs and predictions, keeping learned calibration."""
        self.raw = None
        self.charging = None
        self.inferred_charging = False
        self.influence_values = {key: 0.0 for key in self.influences}
        self.s = None
        self.last_time = None
        self._clear_post100()
        self.zero_origin_raw = None
        self.pending = [0.0] * (1 + len(self.influences))
        self.pending_dt = 0.0
        self.pending_valid = False
        self._clear_charge_session()
        self.session_charge_factor = 1.0
        self.session_charge_rate = None

    # ------------------------------------------------------------------
    # Time advance / prediction
    # ------------------------------------------------------------------
    def _advance(self, now: datetime) -> None:
        if self.last_time is None:
            self.last_time = now
            return
        hours = (now - self.last_time).total_seconds() / 3600.0
        if hours <= 0:
            return
        self.last_time = now
        if self.s is None:
            return

        if not self.is_charging():
            if self.pending_valid:
                feature = self.rate_feature(hours)
                for i, value in enumerate(feature):
                    self.pending[i] += value
                self.pending_dt += hours
            rate = self.discharge_rate()
            self.s = max(0.0, self.s - rate * hours)
            at_full = self.at_raw_full()
            if at_full:
                # A raw 100% reading means the usable level is at least the
                # raw span. The hidden top reserve is consumed first, then the
                # estimate waits at this floor until the raw gauge drops.
                self.s = max(self.s, self.base_span)
            if at_full and self.plateau_candidate:
                self.plateau_energy += rate * hours
        else:
            if self.at_raw_full() and self.post100_started:
                self.post100_elapsed += hours
                self.post100_last_on = now
                # Keep the same charge rate as before raw 100% while the
                # hidden top reserve fills, capped at the learned maximum.
                self.s = clamp(
                    self.s + self._post100_charge_rate() * hours,
                    self.base_span,
                    self.capacity,
                )
            else:
                self.s = clamp(
                    self.s + self.r_charge * hours, 0.0, self.base_span
                )

    def tick(self, now: datetime) -> None:
        """Advance the prediction to ``now`` and run a due daily refit."""
        self._advance(now)
        self._maybe_refit(now)

    # ------------------------------------------------------------------
    # Inputs
    # ------------------------------------------------------------------
    def set_charging(self, on: bool, now: datetime) -> None:
        """Set charging status from a sensor (or from charge inference)."""
        self._advance(now)
        on = bool(on)
        was = self.is_charging()
        self.charging = on
        if on and not was:
            self._begin_charge(now)
        elif (not on) and was:
            self._end_charge(now)
        elif on and self.post100_started and self.at_raw_full():
            self.post100_last_on = now

    def _begin_charge(
        self, now: datetime, *, raw: float | None = None
    ) -> None:
        target_raw = self.raw if raw is None else raw
        self.zero_origin_raw = None
        self._reset_pending(valid=False)
        self.plateau_candidate = False
        self.plateau_energy = 0.0
        self._clear_charge_session()
        if self.at_raw_full(target_raw):
            if not self.post100_started:
                self._start_post100(now)
                self.session_charge_factor = 1.0
                self.session_charge_rate = None
            self.post100_last_on = now
        else:
            self._clear_post100()
            self.session_charge_factor = 1.0
            if target_raw is not None:
                self._start_charge_session(target_raw, now)

    def _end_charge(self, now: datetime, *, allow_plateau: bool = True) -> None:
        self._reset_pending(valid=True)
        if allow_plateau and self.post100_started and self.at_raw_full():
            self.plateau_candidate = True
            self.plateau_energy = 0.0
            return
        if self.raw is not None and not self.at_raw_full():
            self._complete_charge_session(self.raw, now, reached_full=False)
        else:
            self._clear_charge_session()
        self._clear_post100()
        self.session_charge_factor = 1.0

    def _start_charge_session(self, raw: float, now: datetime) -> None:
        self.session_start_raw = raw
        self.session_start_time = now
        self.session_charge_factor = 1.0
        self.session_charge_rate = None

    def _clear_charge_session(self) -> None:
        self.session_start_raw = None
        self.session_start_time = None

    def _complete_charge_session(
        self, raw: float, now: datetime, *, reached_full: bool
    ) -> None:
        start_raw = self.session_start_raw
        start_time = self.session_start_time
        self._clear_charge_session()
        if start_raw is None or start_time is None:
            if reached_full:
                self.session_charge_factor = 1.0
            return
        hours = (now - start_time).total_seconds() / 3600.0
        gain = raw - start_raw
        if hours < 0.25 or gain < 3.0:
            if reached_full:
                self.session_charge_factor = 1.0
                self.session_charge_rate = None
            return
        rate = clamp(gain / hours, 1.0, 100.0)
        if reached_full:
            self.session_charge_factor = clamp(
                rate / max(self.r_charge, 1.0), 0.4, 1.6
            )
            self.session_charge_rate = rate
        self.r_charge = clamp(0.7 * self.r_charge + 0.3 * rate, 1.0, 100.0)

    def _start_post100(self, now: datetime) -> None:
        self._clear_charge_session()
        self.post100_started = True
        self.full_start_time = now
        self.post100_elapsed = 0.0
        self.post100_last_on = now
        if self.s is not None:
            self.s = max(self.s, self.base_span)

    def _clear_post100(self) -> None:
        self.post100_started = False
        self.full_start_time = None
        self.post100_elapsed = 0.0
        self.post100_last_on = None
        self.plateau_candidate = False
        self.plateau_energy = 0.0
        self.session_charge_rate = None

    def set_influence(self, key: str, value: float, now: datetime) -> None:
        """Set one configured discharge influence to 0..1."""
        self._advance(now)
        if key in self.influence_values:
            self.influence_values[key] = clamp(float(value), 0.0, 1.0)

    def set_raw(self, raw: float | None, now: datetime) -> None:
        """Feed a new raw battery reading (percent) and anchor the estimate."""
        self._advance(now)
        if raw is None:
            return
        raw = float(raw)
        old = self.raw

        if old is None:
            self.raw = raw
            self._initial_anchor(raw, now)
            self._reset_pending(
                valid=not self.is_charging() and not self.at_raw_full(raw)
            )
            return

        if abs(raw - old) < 1e-9:
            self._same_anchor(raw)
            return

        diff = raw - old
        if self.charging is None:
            # No charging sensor: infer charging from a rising gauge.
            if diff > 0.5 * self.step:
                if not self.inferred_charging:
                    self.inferred_charging = True
                    self._begin_charge(now, raw=raw)
                charging = True
            elif diff < -0.5 * self.step:
                if self.inferred_charging:
                    self.inferred_charging = False
                    self._end_charge(now, allow_plateau=False)
                charging = False
            else:
                charging = self.inferred_charging
        else:
            charging = self.charging

        # Remember the last meaningful raw value when the gauge collapses
        # toward zero (possibly in two steps, e.g. 33% -> 1% -> 0%).
        if (
            not charging
            and raw <= 1.5 * self.step
            and old > 2.0 * self.step
        ):
            self.zero_origin_raw = old

        # Gauge dropped to zero: device shut down (empty).
        if raw <= 0.01:
            if not charging:
                origin = self.zero_origin_raw
                if origin is None and old > 2.0 * self.step:
                    origin = old
                if origin is not None and origin <= 60.0:
                    self._add_shutdown(origin)
                self.zero_origin_raw = None
            self._clear_post100()
            self.session_charge_factor = 1.0
            if charging:
                self._start_charge_session(0.0, now)
            else:
                self._clear_charge_session()
            self.raw = raw
            self.s = 0.0
            self._reset_pending(valid=False)
            return

        if not charging:
            self._handle_discharge_reading(raw, old, now)
        else:
            self._handle_charge_reading(raw, old, now)

        self.raw = raw
        self._reset_pending(valid=not charging and not self.at_raw_full(raw))
        self._maybe_refit(now)

    def _handle_discharge_reading(
        self, raw: float, old: float, now: datetime
    ) -> None:
        diff = raw - old

        # Learn the quantization step from ordinary discharges.
        if diff < -0.05:
            drop = -diff
            if 0.05 < drop <= 6.0:
                self.step = clamp(0.9 * self.step + 0.1 * drop, 0.1, 5.0)

            # End of the raw-100 plateau after a full charge.
            if self.plateau_candidate and not self.at_raw_full(raw):
                self._finalize_post100(raw)

            # Learning observation for discharge rates. Exclude the first drop
            # after a full charge (top reserve bias) and large jumps.
            if (
                self.pending_valid
                and self.pending_dt >= 1.0 / 60.0
                and not self.at_raw_full(old)
                and not self.at_raw_full(raw)
                and 0.2 * self.step <= drop <= 6.0 * self.step
            ):
                self.observations.append((now, list(self.pending), drop))
                if len(self.observations) > MAX_OBSERVATIONS:
                    del self.observations[: len(self.observations) - MAX_OBSERVATIONS]

        if self.at_raw_full(raw):
            # Raw gauge is saturated. Keep the hidden top reserve if present.
            if self.s is None or self.s < self.base_span:
                self.s = self.base_span
            self.s = min(self.s, self.capacity)
            if self.top_reserve <= 0.0:
                self.s = min(self.s, self.base_span)
        else:
            self.s = clamp(raw - self.min_raw, 0.0, self.base_span)
            if self.plateau_candidate:
                self.plateau_candidate = False
                self.plateau_energy = 0.0

    def _handle_charge_reading(
        self, raw: float, old: float, now: datetime
    ) -> None:
        if self.at_raw_full(raw):
            if not self.post100_started:
                self._complete_charge_session(raw, now, reached_full=True)
                self._start_post100(now)
            self.s = self.base_span
            self.post100_last_on = now
            self.plateau_candidate = False
            self.plateau_energy = 0.0
            return

        if self.post100_started:
            # Gauge corrected below full while still charging.
            self._clear_post100()
            self._start_charge_session(raw, now)
        elif raw < old:
            # Gauge corrected downward while charging: restart speed timing.
            self._start_charge_session(raw, now)
        elif self.session_start_time is None:
            self._start_charge_session(old, now)
        # Use the same empty/full calibration as discharging below raw 100
        # so plugging or unplugging does not make the estimate jump.
        self.s = clamp(raw - self.min_raw, 0.0, self.base_span)

    # ------------------------------------------------------------------
    # Anchoring helpers
    # ------------------------------------------------------------------
    def _reset_pending(self, *, valid: bool) -> None:
        self.pending = [0.0] * (1 + len(self.influences))
        self.pending_dt = 0.0
        self.pending_valid = valid

    def _initial_anchor(self, raw: float, now: datetime) -> None:
        charging = self.is_charging()
        if raw <= 0.01:
            self.s = 0.0
            if charging:
                self._start_charge_session(0.0, now)
        elif charging:
            if self.at_raw_full(raw):
                self._start_post100(now)
                self.session_charge_factor = 1.0
                self.s = self.base_span
            else:
                self._start_charge_session(raw, now)
                self.s = clamp(raw - self.min_raw, 0.0, self.base_span)
        elif self.at_raw_full(raw):
            self.s = self.capacity
        else:
            self.s = clamp(raw - self.min_raw, 0.0, self.base_span)

    def _same_anchor(self, raw: float) -> None:
        if self.s is None:
            return
        if self.is_charging():
            if (
                self.at_raw_full(raw)
                and self.post100_started
                and self.s < self.base_span
            ):
                self.s = self.base_span
            return
        if self.at_raw_full(raw):
            if self.s < self.base_span:
                self.s = self.base_span
            if self.s > self.capacity:
                self.s = self.capacity

    def _add_shutdown(self, old_raw: float) -> None:
        """Record the last non-zero raw reading before shutdown."""
        self.shutdowns.append(old_raw)
        if len(self.shutdowns) > MAX_SHUTDOWNS:
            self.shutdowns = self.shutdowns[-MAX_SHUTDOWNS:]
        # The deepest recent discharge is the best empty anchor. A shutdown
        # under heavy load can happen early (voltage sag), so the minimum is
        # more useful than the mean.
        self.min_raw = clamp(min(self.shutdowns), 0.0, 50.0)

    def _finalize_post100(self, raw_after: float) -> None:
        """Learn top reserve and post-100 charge duration at plateau end."""
        z_after = clamp(raw_after - self.min_raw, 0.0, self.base_span)
        observed = self.plateau_energy - self.base_span + z_after
        observed = clamp(observed, 0.0, 20.0)
        if self.plateau_energy > 0.05:
            self.top_reserve = clamp(
                0.8 * self.top_reserve + 0.2 * observed, 0.0, 20.0
            )
        if self.full_start_time is not None and self.post100_last_on is not None:
            duration = (
                self.post100_last_on - self.full_start_time
            ).total_seconds() / 3600.0
            # Convert the observed top-off time to typical-speed hours, so a
            # slow session does not make future normal sessions look too long.
            duration *= self.session_charge_factor
            if duration >= 0.25:
                self.post100_hours = clamp(
                    0.8 * self.post100_hours + 0.2 * duration, 0.5, 16.0
                )
        self._clear_post100()
        self._clear_charge_session()
        self.session_charge_factor = 1.0

    # ------------------------------------------------------------------
    # Daily rate recalculation (EM for a piecewise-constant Poisson rate)
    # ------------------------------------------------------------------
    def refit_rates(self, now: datetime | None = None) -> None:
        """Recalculate discharge weights from recent observations."""
        if now is None:
            now = self.last_time or datetime.now(timezone.utc)
        cutoff = now - timedelta(days=self.half_life_days * 3.0)
        self.observations = [
            obs for obs in self.observations if obs[0] >= cutoff
        ]
        obs = self.observations
        if len(obs) < 5:
            self.last_refit = now
            return

        weights = []
        for timestamp, _feature, _drop in obs:
            age_days = max(
                0.0, (now - timestamp).total_seconds() / 86400.0
            )
            weights.append(0.5 ** (age_days / self.half_life_days))

        count = 1 + len(self.influences)
        rates = [self.base_rate] + [
            self.influence_rates[key] for key in self.influences
        ]
        priors = [self.base_prior] + [
            self.influence_priors[key] for key in self.influences
        ]
        for _ in range(20):
            numerator = [0.0] * count
            denominator = [0.0] * count
            for weight, (_timestamp, feature, drop) in zip(weights, obs):
                if len(feature) != count:
                    continue
                predicted = sum(a * b for a, b in zip(rates, feature))
                if predicted <= 1e-9:
                    predicted = 1e-9
                for j in range(count):
                    numerator[j] += weight * drop * (rates[j] * feature[j] / predicted)
                    denominator[j] += weight * feature[j]
            for j in range(count):
                denom = denominator[j] + PRIOR_HOURS
                if denom > 0:
                    rates[j] = max(
                        0.0,
                        (numerator[j] + PRIOR_HOURS * priors[j]) / denom,
                    )
            rates[0] = max(0.02, rates[0])

        self.base_rate = clamp(rates[0], 0.02, 5.0)
        for index, key in enumerate(self.influences, start=1):
            self.influence_rates[key] = clamp(rates[index], 0.0, 50.0)
        self.last_refit = now

    def _maybe_refit(self, now: datetime) -> None:
        if self.last_refit is None:
            if len(self.observations) >= 10:
                self.refit_rates(now)
        elif (
            (now - self.last_refit).total_seconds() >= 24.0 * 3600.0
            and self.observations
        ):
            self.refit_rates(now)
