"""Home Assistant glue for the battery estimator.

The controller listens to the configured source entities, feeds them into the
pure-Python estimator, ticks the prediction once per update interval, and saves
the learned calibration and rates in Home Assistant's storage.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import partial
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_BATTERY_ENTITY,
    CONF_CHARGING_ENTITY,
    CONF_HALF_LIFE_DAYS,
    CONF_IMPORT_HISTORY,
    CONF_INFLUENCING_ENTITIES,
    CONF_UPDATE_INTERVAL,
    DEFAULT_HALF_LIFE_DAYS,
    DEFAULT_IMPORT_HISTORY,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    LEGACY_SIGNAL_KEY,
    LEGACY_TRACKING_KEYS,
    LEGACY_USE_SIGNAL_KEY,
    MAX_IMPORT_DAYS,
    MAX_UPDATE_INTERVAL,
    MIN_UPDATE_INTERVAL,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
)
from .engine import BatteryEstimator, clamp

_LOGGER = logging.getLogger(__name__)

# Starting extra rates in percent points per hour. The daily fit replaces
# these when the history has enough variation.
TRACKING_PRIOR = 7.2
CADENCE_PRIOR = 0.2
SIGNAL_PRIOR = 0.3
GENERIC_INFLUENCE_PRIOR = 0.5


def _to_float(value: Any) -> float | None:
    """Convert a Home Assistant state to float, or return None."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _is_truthy(value: Any) -> bool:
    """Interpret common binary-sensor states."""
    return str(value).strip().lower() in (
        "on",
        "true",
        "charging",
        "1",
        "yes",
    )


def _object_id(entity_id: str) -> str:
    return entity_id.split(".", 1)[-1]


def normalize_signal(value: float | None) -> float | None:
    """Normalize signal strength to 0..100.

    Accepts 0..100 percentages, 0..4/5 bars, or negative dBm-like values.
    """
    if value is None:
        return None
    if value < 0:
        # Rough dBm mapping: -120 dBm -> 0, -50 dBm -> 100.
        return clamp((value + 120.0) / 70.0 * 100.0, 0.0, 100.0)
    if value <= 5.0:
        return clamp(value * 25.0, 0.0, 100.0)
    return clamp(value, 0.0, 100.0)


def influence_prior(entity_id: str) -> float:
    """Return the starting extra discharge rate for one selected sensor."""
    object_id = _object_id(entity_id)
    if "signal" in object_id:
        return SIGNAL_PRIOR
    if "cadence" in object_id or object_id.endswith("gps_mode"):
        return CADENCE_PRIOR
    if "track" in object_id or "live" in object_id:
        return TRACKING_PRIOR
    return GENERIC_INFLUENCE_PRIOR


def map_influence_state(entity_id: str, state: Any) -> float | None:
    """Map a selected sensor state to an influence value from 0 to 1.

    Known tracking labels use a load level; phone home cadence uses Economy,
    Standard and Urgent levels; signal strength uses the 40..60 range. Other
    sensors count as 1 when on or above zero, and 0 when off or idle.
    """
    if state is None:
        return None
    text = str(state).strip().lower()
    if text in ("", "unavailable", "unknown"):
        return None
    if text in ("economy", "eco"):
        return 0.0
    if text == "standard":
        return 0.5
    if text == "urgent":
        return 1.0
    if (
        "not track" in text
        or "idle" in text
        or text
        in (
            "off",
            "none",
            "false",
            "no",
            "0",
            "0.0",
            "disabled",
            "standby",
            "sleeping",
            "not_home",
            "closed",
            "inactive",
        )
    ):
        return 0.0
    if "wait" in text:
        return 0.25
    if "listen" in text or "satellite" in text:
        return 0.75
    if "track" in text or "walk" in text or "find" in text or "live" in text:
        return 1.0
    value = _to_float(text)
    if value is not None:
        if "signal" in _object_id(entity_id):
            signal = normalize_signal(value)
            if signal is None:
                return None
            return clamp((signal - 40.0) / 20.0, 0.0, 1.0)
        return 1.0 if value > 0 else 0.0
    if text in ("on", "true", "yes", "home", "open", "active", "charging"):
        return 1.0
    if text in ("off", "false", "no", "closed", "not_home", "inactive"):
        return 0.0
    return 1.0


def _recorder_instance(hass: HomeAssistant) -> Any:
    """Return the Recorder instance, if Recorder is loaded."""
    try:
        from homeassistant.components.recorder import get_instance  # noqa: PLC0415
    except ImportError:
        try:
            from homeassistant.helpers.recorder import get_instance  # noqa: PLC0415
        except ImportError:
            return None
    try:
        return get_instance(hass)
    except (KeyError, AttributeError):
        return None


def _recorder_keep_days(hass: HomeAssistant) -> int | None:
    """Return the configured Recorder retention in days, if available."""
    instance = _recorder_instance(hass)
    if instance is None:
        return None
    keep_days = getattr(instance, "keep_days", None)
    if isinstance(keep_days, bool) or not isinstance(keep_days, (int, float)):
        return None
    keep_days = int(keep_days)
    return keep_days if keep_days > 0 else None


class BatteryEstimatorController:
    """Drive one BatteryEstimator instance from Home Assistant state changes."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.config: dict[str, Any] = {**entry.data, **entry.options}
        self.battery_entity: str = self.config[CONF_BATTERY_ENTITY]
        self.charging_entity: str | None = (
            self.config.get(CONF_CHARGING_ENTITY) or None
        )

        raw_influences = self.config.get(CONF_INFLUENCING_ENTITIES)
        if raw_influences is None:
            # Migrate the old fixed companion fields to one tracking sensor
            # plus signal strength.
            tracking = next(
                (
                    self.config.get(key)
                    for key in LEGACY_TRACKING_KEYS
                    if self.config.get(key)
                ),
                None,
            )
            signal = (
                self.config.get(LEGACY_SIGNAL_KEY)
                if self.config.get(LEGACY_USE_SIGNAL_KEY, True)
                else None
            )
            raw_influences = [entity for entity in (tracking, signal) if entity]
        if isinstance(raw_influences, str):
            raw_influences = [raw_influences]
        self.influencing_entities = tuple(
            dict.fromkeys(
                str(entity) for entity in (raw_influences or []) if entity
            )
        )
        self._source_entities = tuple(
            dict.fromkeys(
                entity
                for entity in (
                    self.battery_entity,
                    self.charging_entity,
                    *self.influencing_entities,
                )
                if entity
            )
        )
        self._influence_priors = {
            entity: influence_prior(entity)
            for entity in self.influencing_entities
        }

        self.update_interval_seconds = int(
            clamp(
                float(
                    self.config.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
                ),
                MIN_UPDATE_INTERVAL,
                MAX_UPDATE_INTERVAL,
            )
        )
        self.half_life_days = float(
            self.config.get(CONF_HALF_LIFE_DAYS, DEFAULT_HALF_LIFE_DAYS)
        )
        self.estimator = BatteryEstimator(
            influences=self.influencing_entities,
            influence_priors=self._influence_priors,
            half_life_days=self.half_life_days,
        )

        self._store = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_PREFIX}.{entry.entry_id}"
        )
        self._unsubs: list[Callable[[], None]] = []
        self._listeners: list[Callable[[], None]] = []
        self._tick_count = 0
        self._save_every_ticks = max(
            1, round(3600 / self.update_interval_seconds)
        )
        self.last_anchor: datetime | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def async_setup(self) -> None:
        """Load state, optionally import history, then attach listeners."""
        stored = await self._store.async_load()
        import_enabled = bool(
            self.config.get(CONF_IMPORT_HISTORY, DEFAULT_IMPORT_HISTORY)
        )
        _LOGGER.info(
            "Battery Estimator setup: battery=%s stored=%s import=%s "
            "influences=%s",
            self.battery_entity,
            isinstance(stored, dict),
            import_enabled,
            self.influencing_entities,
        )
        if isinstance(stored, dict):
            model_changed = stored.get("influences") != list(
                self.influencing_entities
            )
            self.estimator.restore_state(stored)
            calibration_empty = (
                not self.estimator.shutdowns
                and self.estimator.min_raw <= 0.0
                and self.estimator.top_reserve <= 0.0
            )
            if import_enabled and (model_changed or calibration_empty):
                # Keep learned calibration when only the sensor set changed.
                # If calibration was never saved, seed it from history too.
                await self._async_import_history(
                    MAX_IMPORT_DAYS,
                    rates_only=not calibration_empty,
                )
        elif import_enabled:
            await self._async_import_history(MAX_IMPORT_DAYS)
        else:
            _LOGGER.warning(
                "History import is disabled in the config entry; learned "
                "limits stay at defaults until learned live"
            )

        now = dt_util.utcnow()
        self._initialise_from_states(now)
        self._attach_listeners()
        self._notify()
        _LOGGER.info(
            "Battery Estimator ready: raw=%s percent=%s min_raw=%.2f "
            "max_raw=%.2f shutdowns=%s",
            self.estimator.raw,
            self.estimator.percent(),
            self.estimator.min_raw,
            self.estimator.raw_max + self.estimator.top_reserve,
            self.estimator.shutdowns,
        )

    async def async_shutdown(self) -> None:
        """Detach listeners and flush learned state."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        await self._store.async_save(self.estimator.export_state())

    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a callback fired after the estimate changes."""
        self._listeners.append(listener)

        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    def _notify(self) -> None:
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:  # noqa: BLE001 - keep the model alive
                _LOGGER.exception("Error notifying battery estimate listener")

    def _schedule_save(self) -> None:
        # Debounce writes: this keeps flash writes low on weak hardware while
        # shutdown still flushes the exact state immediately.
        self._store.async_delay_save(self.estimator.export_state, 300)

    # ------------------------------------------------------------------
    # State inputs
    # ------------------------------------------------------------------
    def _initialise_from_states(self, now: datetime) -> None:
        """Reset live state and anchor to the current HA entity states."""
        est = self.estimator
        est.reset_runtime()
        self.last_anchor = None

        # Activity inputs first, then charging, then the battery reading.
        for entity_id in self.influencing_entities:
            state = self.hass.states.get(entity_id)
            value = map_influence_state(
                entity_id, state.state if state is not None else None
            )
            if value is not None:
                est.set_influence(entity_id, value, now)

        if self.charging_entity:
            state = self.hass.states.get(self.charging_entity)
            if state and state.state not in ("unavailable", "unknown", ""):
                est.set_charging(_is_truthy(state.state), now)

        state = self.hass.states.get(self.battery_entity)
        raw = _to_float(state.state) if state else None
        if raw is not None:
            est.set_raw(raw, now)
            self.last_anchor = now
        else:
            # Keep the clock running even without a first battery value.
            est.last_time = now

    def _attach_listeners(self) -> None:
        self._unsubs.append(
            async_track_state_change_event(
                self.hass, list(self._source_entities), self._async_state_changed
            )
        )
        self._unsubs.append(
            async_track_time_interval(
                self.hass,
                self._async_tick,
                timedelta(seconds=self.update_interval_seconds),
            )
        )

    @callback
    def _async_state_changed(self, event: Event) -> None:
        entity_id = event.data.get("entity_id")
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        if entity_id is None or new_state is None:
            return
        state = new_state.state
        if state in ("unavailable", "unknown", ""):
            return
        if old_state is not None and old_state.state == state:
            return
        timestamp = event.time_fired or dt_util.utcnow()
        if not self._apply_entity_state(self.estimator, entity_id, state, timestamp):
            return
        if entity_id == self.battery_entity:
            self.last_anchor = timestamp
        self._notify()
        if entity_id in (self.battery_entity, self.charging_entity):
            self._schedule_save()

    def _apply_entity_state(
        self,
        est: BatteryEstimator,
        entity_id: str,
        state: str,
        timestamp: datetime,
    ) -> bool:
        """Apply one entity state to an estimator."""
        if entity_id == self.battery_entity:
            value = _to_float(state)
            if value is None:
                return False
            est.set_raw(value, timestamp)
            return True
        if self.charging_entity and entity_id == self.charging_entity:
            est.set_charging(_is_truthy(state), timestamp)
            return True
        if entity_id in self.influencing_entities:
            value = map_influence_state(entity_id, state)
            if value is None:
                return False
            est.set_influence(entity_id, value, timestamp)
            return True
        return False

    @callback
    def _async_tick(self, now: datetime) -> None:
        self.estimator.tick(now or dt_util.utcnow())
        self._tick_count += 1
        self._notify()
        if self._tick_count % self._save_every_ticks == 0:
            self._schedule_save()

    # ------------------------------------------------------------------
    # Optional Recorder history import
    # ------------------------------------------------------------------
    async def _async_fetch_recorder_internal(
        self, entities: list[str], start: datetime, end: datetime
    ) -> list[tuple[datetime, int, str, str]]:
        """Read Recorder history without the recorder.get_history action."""
        instance = _recorder_instance(self.hass)
        if instance is None or not hasattr(instance, "async_add_executor_job"):
            return []
        try:
            from homeassistant.components.recorder.history import (  # noqa: PLC0415
                get_significant_states,
            )
        except ImportError:
            try:
                from homeassistant.components.recorder.history.modern import (  # noqa: PLC0415
                    get_significant_states,
                )
            except ImportError:
                return []
        try:
            states = await instance.async_add_executor_job(
                partial(
                    get_significant_states,
                    self.hass,
                    start - timedelta(microseconds=1),
                    end,
                    entities,
                    None,
                    True,
                    True,
                    False,
                    True,
                )
            )
        except Exception as err:  # noqa: BLE001 - optional feature
            _LOGGER.warning("Internal Recorder history query failed: %s", err)
            return []
        events: list[tuple[datetime, int, str, str]] = []
        for entity_id, items in (states or {}).items():
            if entity_id not in entities:
                continue
            order = entities.index(entity_id)
            for item in items or []:
                if isinstance(item, dict):
                    state_value = item.get("state")
                    stamp = item.get("last_changed") or item.get("last_updated")
                else:
                    state_value = getattr(item, "state", None)
                    stamp = getattr(item, "last_changed", None) or getattr(
                        item, "last_updated", None
                    )
                if state_value is None or stamp is None:
                    continue
                if isinstance(stamp, datetime):
                    timestamp = stamp
                else:
                    try:
                        timestamp = datetime.fromisoformat(
                            str(stamp).replace("Z", "+00:00")
                        )
                    except ValueError:
                        continue
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                events.append(
                    (timestamp, order, entity_id, str(state_value))
                )
        return events

    async def _async_import_history(
        self, days: int, *, rates_only: bool = False
    ) -> None:
        """Seed calibration and rates from recent Recorder history.

        Uses the public recorder.get_history action when it exists, with a
        direct Recorder history fallback. Any failure is non-fatal: the
        estimator simply learns from live data instead.
        """
        if days <= 0:
            return
        keep_days = _recorder_keep_days(self.hass)
        if keep_days is not None:
            days = min(days, keep_days)
        entities = list(self._source_entities)
        if not entities:
            return

        end = dt_util.utcnow()
        start = end - timedelta(days=days)
        # Recorder limits each run to 1000 records per entity. Five-day
        # windows stay well below that even with frequent battery reports.
        window = timedelta(days=min(5, max(1, days)))
        events: list[tuple[datetime, int, str, str]] = []
        has_service = self.hass.services.has_service(
            "recorder", "get_history"
        )
        _LOGGER.info(
            "Importing Recorder history: days=%s keep_days=%s service=%s "
            "entities=%s",
            days,
            keep_days,
            has_service,
            entities,
        )

        if has_service:
            cursor = start
            while cursor < end:
                window_end = min(end, cursor + window)
                try:
                    response = await self.hass.services.async_call(
                        "recorder",
                        "get_history",
                        {
                            "entity_id": entities,
                            "start_time": cursor.isoformat(),
                            "end_time": window_end.isoformat(),
                            "allow_truncation": True,
                        },
                        blocking=True,
                        return_response=True,
                    )
                except Exception as err:  # noqa: BLE001 - optional feature
                    _LOGGER.warning(
                        "Recorder history window %s to %s failed: %s",
                        cursor.isoformat(),
                        window_end.isoformat(),
                        err,
                    )
                    cursor = window_end
                    continue
                history = (response or {}).get("history", response or {})
                for entity_id, segments in (history or {}).items():
                    if entity_id not in entities:
                        continue
                    order = entities.index(entity_id)
                    for segment in segments or []:
                        start_value = segment.get("start")
                        state_value = segment.get("state")
                        if start_value is None or state_value is None:
                            continue
                        try:
                            timestamp = datetime.fromisoformat(
                                str(start_value).replace("Z", "+00:00")
                            )
                        except ValueError:
                            continue
                        events.append(
                            (timestamp, order, entity_id, str(state_value))
                        )
                cursor = window_end
        else:
            _LOGGER.debug(
                "recorder.get_history action is not available; using "
                "direct Recorder history"
            )

        if not events:
            _LOGGER.info(
                "No events from recorder.get_history; trying direct "
                "Recorder history"
            )
            events = await self._async_fetch_recorder_internal(
                entities, start, end
            )
        if not events:
            _LOGGER.warning(
                "History import found no events: entities=%s days=%s "
                "service=%s",
                entities,
                days,
                has_service,
            )
            return

        events.sort(key=lambda item: (item[0], item[1]))
        counts: dict[str, int] = {}
        zero_readings = 0
        last_battery: str | None = None
        for _timestamp, _order, entity_id, state in events:
            counts[entity_id] = counts.get(entity_id, 0) + 1
            if entity_id == self.battery_entity:
                last_battery = state
                try:
                    if float(state) <= 0.01:
                        zero_readings += 1
                except ValueError:
                    pass
        _LOGGER.info(
            "Replaying %s history events: counts=%s zero_battery=%s "
            "last_battery=%s",
            len(events),
            counts,
            zero_readings,
            last_battery,
        )
        temp = BatteryEstimator(
            influences=self.influencing_entities,
            influence_priors=self._influence_priors,
            half_life_days=self.half_life_days,
        )
        last_seen: dict[str, str] = {}
        try:
            for timestamp, _order, entity_id, state in events:
                if last_seen.get(entity_id) == state:
                    continue
                if state in ("unavailable", "unknown", ""):
                    continue
                if self._apply_entity_state(temp, entity_id, state, timestamp):
                    last_seen[entity_id] = state
            temp.refit_rates(end)
        except Exception as err:  # noqa: BLE001 - optional feature
            _LOGGER.warning(
                "Recorder history replay failed: %s", err, exc_info=True
            )
            return

        est = self.estimator
        if rates_only:
            est.base_rate = temp.base_rate
            est.influence_rates = dict(temp.influence_rates)
            est.observations = list(temp.observations)
            est.last_refit = temp.last_refit
        else:
            est.restore_state(temp.export_state())
        learned = {"base": round(est.base_rate, 3)}
        learned.update(
            {entity: round(est.influence_rates[entity], 3) for entity in est.influences}
        )
        _LOGGER.info(
            "Imported %s history events: min_raw=%.2f top_reserve=%.2f "
            "post100=%.1fh rates=%s shutdowns=%s",
            len(events),
            est.min_raw,
            est.top_reserve,
            est.post100_hours,
            learned,
            est.shutdowns,
        )
        if (
            not rates_only
            and est.min_raw <= 0.0
            and est.top_reserve <= 0.0
            and not est.shutdowns
        ):
            _LOGGER.warning(
                "History import finished but learned limits are still empty: "
                "battery_events=%s zero_battery=%s last_battery=%s",
                counts.get(self.battery_entity, 0),
                zero_readings,
                last_battery,
            )

    # ------------------------------------------------------------------
    # Entity data
    # ------------------------------------------------------------------
    @property
    def available(self) -> bool:
        return self.estimator.percent() is not None

    @property
    def percent(self) -> float | None:
        return self.estimator.percent()

    @property
    def unadjusted_percent(self) -> float | None:
        return self.estimator.unadjusted_percent()

    @property
    def charging(self) -> bool:
        return self.estimator.is_charging()

    @property
    def min_level(self) -> float:
        """Raw battery level that means empty."""
        return self.estimator.min_raw

    @property
    def max_level(self) -> float:
        """Raw-equivalent battery level when truly full."""
        return self.estimator.raw_max + self.estimator.top_reserve

    @property
    def discharge_rate(self) -> float:
        """Current predicted raw-gauge discharge rate in points per hour."""
        return self.estimator.discharge_rate()

    @property
    def rate(self) -> float | None:
        """Signed corrected battery rate in percent points per hour."""
        return self.estimator.signed_rate()

    @property
    def attributes(self) -> dict[str, Any]:
        est = self.estimator
        snapshot = est.snapshot()
        pct = snapshot["percent"]
        ext = snapshot["extended_percent"]
        max_extended = round(100.0 * est.capacity / est.base_span, 1)
        attrs: dict[str, Any] = {
            "raw_level": round(est.raw, 2) if est.raw is not None else None,
            "unadjusted_percent": snapshot["unadjusted_percent"],
            "extended_percent": ext,
            "learned_min_raw_level": round(est.min_raw, 2),
            "learned_max_raw_level": round(est.raw_max + est.top_reserve, 2),
            "learned_top_reserve": round(est.top_reserve, 2),
            "max_extended_percent": max_extended,
            "charge_beyond_raw_full_hours": (
                round(est.post100_elapsed, 2) if est.post100_started else 0.0
            ),
            "charge_speed_factor": round(est.session_charge_factor, 2),
            "learned_post100_hours": round(est.post100_hours, 2),
            "raw_step": round(est.step, 4),
            "learned_base_rate_per_hour": round(est.base_rate, 3),
            "learned_influence_rates_per_hour": {
                entity: round(est.influence_rates[entity], 3)
                for entity in est.influences
            },
            "influence_values": {
                entity: round(est.influence_values[entity], 2)
                for entity in est.influences
            },
            "current_rate_per_hour": snapshot["signed_rate"],
            "current_discharge_rate_per_hour": snapshot["rate_now"],
            "current_charge_rate_per_hour": round(est.r_charge, 2),
            "charging": snapshot["charging"],
            "observations": snapshot["observations"],
            "shutdown_samples": snapshot["shutdown_samples"],
            "last_anchor": (
                self.last_anchor.isoformat() if self.last_anchor else None
            ),
        }
        if pct is not None:
            if est.is_charging():
                attrs["time_to_full_hours"] = round(
                    est.time_to_full_hours() or 0.0, 2
                )
            else:
                rate = est.discharge_rate()
                attrs["time_to_empty_hours_at_current_rate"] = round(
                    (est.s or 0.0) / rate, 2
                )
        return attrs
