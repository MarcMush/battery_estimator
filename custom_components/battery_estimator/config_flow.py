"""Config flow for Battery Estimator."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)

from .const import (
    COMPANION_SUFFIXES,
    CONF_BATTERY_ENTITY,
    CONF_CHARGING_ENTITY,
    CONF_HALF_LIFE_DAYS,
    CONF_IMPORT_HISTORY,
    CONF_LIVE_TRACKING_ENTITY,
    CONF_SIGNAL_ENTITY,
    CONF_TRACKING_MODE_ENTITY,
    CONF_TRACKING_STATUS_ENTITY,
    CONF_UPDATE_INTERVAL,
    CONF_USE_FIND,
    CONF_USE_SIGNAL,
    DEFAULT_HALF_LIFE_DAYS,
    DEFAULT_IMPORT_HISTORY,
    DEFAULT_UPDATE_INTERVAL,
    DEFAULT_USE_FIND,
    DEFAULT_USE_SIGNAL,
    DOMAIN,
    MAX_UPDATE_INTERVAL,
    MIN_UPDATE_INTERVAL,
)

COMPANION_KEYS = tuple(COMPANION_SUFFIXES)

PREFERRED_DOMAINS = {
    CONF_CHARGING_ENTITY: ("binary_sensor", "sensor"),
    CONF_TRACKING_STATUS_ENTITY: ("sensor", "binary_sensor"),
    CONF_TRACKING_MODE_ENTITY: ("sensor", "select"),
    CONF_LIVE_TRACKING_ENTITY: ("binary_sensor", "sensor"),
    CONF_SIGNAL_ENTITY: ("sensor",),
}


def _object_id(entity_id: str) -> str:
    return entity_id.split(".", 1)[-1]


def _prefix_from_battery(battery_entity: str) -> str:
    object_id = _object_id(battery_entity)
    for suffix in (
        "_battery_level",
        "_battery_percentage",
        "_battery",
        "_level",
    ):
        if object_id.endswith(suffix):
            return object_id[: -len(suffix)]
    return object_id


@callback
def discover_companions(
    hass: HomeAssistant, battery_entity: str
) -> dict[str, str | None]:
    """Find companion entities on the same device (or with matching suffixes)."""
    ent_reg = er.async_get(hass)
    battery_entry = ent_reg.async_get(battery_entity)
    candidates: list[str] = []
    if battery_entry is not None and battery_entry.device_id:
        for entry in er.async_entries_for_device(
            ent_reg, battery_entry.device_id, include_disabled_entities=True
        ):
            if entry.entity_id != battery_entity:
                candidates.append(entry.entity_id)

    prefix = _prefix_from_battery(battery_entity)
    if not candidates:
        # Fallback: scan registry and states for matching object-id suffixes.
        seen = {entry.entity_id for entry in ent_reg.entities.values()}
        for entity_id in set(seen) | set(hass.states.async_entity_ids()):
            if entity_id == battery_entity:
                continue
            object_id = _object_id(entity_id)
            if prefix and (object_id.startswith(prefix + "_") or object_id == prefix):
                candidates.append(entity_id)

    found: dict[str, str | None] = {}
    for key in COMPANION_KEYS:
        suffixes = COMPANION_SUFFIXES[key]
        preferred = PREFERRED_DOMAINS.get(key, ())
        matches: list[tuple[int, int, str]] = []
        for entity_id in set(candidates):
            domain = entity_id.split(".", 1)[0]
            object_id = _object_id(entity_id)
            for index, suffix in enumerate(suffixes):
                if object_id == suffix or object_id.endswith("_" + suffix):
                    domain_rank = (
                        preferred.index(domain) if domain in preferred else len(preferred)
                    )
                    matches.append((domain_rank, index, entity_id))
                    break
        matches.sort()
        found[key] = matches[0][2] if matches else None
    return found


class BatteryEstimatorConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Battery Estimator."""

    VERSION = 1

    def __init__(self) -> None:
        self._battery_entity: str | None = None
        self._suggested: dict[str, str | None] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the raw battery sensor."""
        if user_input is not None:
            self._battery_entity = user_input[CONF_BATTERY_ENTITY]
            await self.async_set_unique_id(self._battery_entity)
            self._abort_if_unique_id_configured()
            self._suggested = discover_companions(self.hass, self._battery_entity)
            return await self.async_step_companions()

        schema = vol.Schema(
            {
                vol.Required(CONF_BATTERY_ENTITY): EntitySelector(
                    EntitySelectorConfig(domain="sensor")
                )
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_companions(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm optional tracking/charging/signal entities."""
        assert self._battery_entity is not None
        if user_input is not None:
            data: dict[str, Any] = {
                CONF_BATTERY_ENTITY: self._battery_entity,
                CONF_IMPORT_HISTORY: bool(
                    user_input.get(CONF_IMPORT_HISTORY, DEFAULT_IMPORT_HISTORY)
                ),
            }
            for key in COMPANION_KEYS:
                value = user_input.get(key)
                if value:
                    data[key] = value
            state = self.hass.states.get(self._battery_entity)
            title = state.name if state is not None else self._battery_entity
            return self.async_create_entry(title=str(title), data=data)

        fields: dict[Any, Any] = {}
        for key in COMPANION_KEYS:
            suggested = self._suggested.get(key)
            if suggested:
                fields[
                    vol.Optional(key, description={"suggested_value": suggested})
                ] = EntitySelector(EntitySelectorConfig())
            else:
                fields[vol.Optional(key)] = EntitySelector(EntitySelectorConfig())
        fields[
            vol.Optional(CONF_IMPORT_HISTORY, default=DEFAULT_IMPORT_HISTORY)
        ] = BooleanSelector()
        return self.async_show_form(
            step_id="companions",
            data_schema=vol.Schema(fields),
            description_placeholders={
                "battery_entity": self._battery_entity,
            },
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        return BatteryEstimatorOptionsFlow()


class BatteryEstimatorOptionsFlow(config_entries.OptionsFlow):
    """Tune update interval and learning options."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        options = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_UPDATE_INTERVAL,
                    default=int(
                        options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_UPDATE_INTERVAL,
                        max=MAX_UPDATE_INTERVAL,
                        step=10,
                        unit_of_measurement="seconds",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    CONF_USE_SIGNAL,
                    default=bool(options.get(CONF_USE_SIGNAL, DEFAULT_USE_SIGNAL)),
                ): BooleanSelector(),
                vol.Optional(
                    CONF_USE_FIND,
                    default=bool(options.get(CONF_USE_FIND, DEFAULT_USE_FIND)),
                ): BooleanSelector(),
                vol.Optional(
                    CONF_HALF_LIFE_DAYS,
                    default=float(
                        options.get(CONF_HALF_LIFE_DAYS, DEFAULT_HALF_LIFE_DAYS)
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=60,
                        step=1,
                        unit_of_measurement="days",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
