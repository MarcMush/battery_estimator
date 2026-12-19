"""Config flow for Battery Estimator."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)

from .const import (
    CHARGING_SUFFIXES,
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
    MAX_UPDATE_INTERVAL,
    MIN_UPDATE_INTERVAL,
    PHONE_HOME_CADENCE_SUFFIXES,
    SIGNAL_STRENGTH_SUFFIXES,
    TRACKING_MODE_SUFFIXES,
    TRACKING_STATUS_SUFFIXES,
)

PREFERRED_DOMAINS = {
    CONF_CHARGING_ENTITY: ("binary_sensor", "sensor"),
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


def _match_entity(
    candidates: list[str],
    suffixes: tuple[str, ...],
    preferred_domains: tuple[str, ...] = (),
) -> str | None:
    matches: list[tuple[int, int, str]] = []
    for entity_id in set(candidates):
        domain = entity_id.split(".", 1)[0]
        object_id = _object_id(entity_id)
        for index, suffix in enumerate(suffixes):
            if object_id == suffix or object_id.endswith("_" + suffix):
                domain_rank = (
                    preferred_domains.index(domain)
                    if domain in preferred_domains
                    else len(preferred_domains)
                )
                matches.append((domain_rank, index, entity_id))
                break
    matches.sort()
    return matches[0][2] if matches else None


def _is_pitpat_tracker(
    hass: HomeAssistant, battery_entity: str, candidates: list[str]
) -> bool:
    """Return True when the source device or entity names look like PitPat."""
    ent_reg = er.async_get(hass)
    battery_entry = ent_reg.async_get(battery_entity)
    if battery_entry is not None and battery_entry.device_id:
        device = dr.async_get(hass).async_get(battery_entry.device_id)
        if device is not None:
            manufacturer = str(getattr(device, "manufacturer", "") or "").lower()
            if "pitpat" in manufacturer:
                return True
            for identifier in getattr(device, "identifiers", ()) or ():
                try:
                    identifier_domain = str(identifier[0]).lower()
                except (IndexError, TypeError):
                    continue
                if "pitpat" in identifier_domain:
                    return True
            return False
    # Fallback for setups without a device registry: these names are specific
    # to PitPat integrations.
    pitpat_names = (
        "live_tracking_status",
        "live_tracking_mode",
        "phone_home_cadence",
        "gps_mode",
    )
    return any(_object_id(entity).endswith(pitpat_names) for entity in candidates)


@callback
def legacy_influences(config: dict[str, Any]) -> list[str]:
    """Map the old fixed companion fields to the new influence list."""
    tracking = next(
        (config.get(key) for key in LEGACY_TRACKING_KEYS if config.get(key)),
        None,
    )
    signal = (
        config.get(LEGACY_SIGNAL_KEY)
        if config.get(LEGACY_USE_SIGNAL_KEY, True)
        else None
    )
    return [entity for entity in (tracking, signal) if entity]


@callback
def discover_companions(
    hass: HomeAssistant, battery_entity: str
) -> dict[str, Any]:
    """Find the charging sensor and default discharge sensors."""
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

    charging = _match_entity(
        candidates,
        CHARGING_SUFFIXES,
        PREFERRED_DOMAINS[CONF_CHARGING_ENTITY],
    )
    influences: list[str] = []
    if _is_pitpat_tracker(hass, battery_entity, candidates):
        tracking = _match_entity(
            candidates,
            TRACKING_STATUS_SUFFIXES,
            ("sensor", "binary_sensor"),
        ) or _match_entity(
            candidates,
            TRACKING_MODE_SUFFIXES,
            ("sensor", "select"),
        )
        cadence = _match_entity(
            candidates,
            PHONE_HOME_CADENCE_SUFFIXES,
            ("select", "sensor"),
        )
        signal = _match_entity(candidates, SIGNAL_STRENGTH_SUFFIXES, ("sensor",))
        influences = [
            entity for entity in (tracking, cadence, signal) if entity
        ]

    return {
        CONF_CHARGING_ENTITY: charging,
        CONF_INFLUENCING_ENTITIES: influences,
    }


def _current_influences(config_entry: config_entries.ConfigEntry) -> list[str]:
    options = config_entry.options
    data = config_entry.data
    if CONF_INFLUENCING_ENTITIES in options:
        value = options[CONF_INFLUENCING_ENTITIES]
    elif CONF_INFLUENCING_ENTITIES in data:
        value = data[CONF_INFLUENCING_ENTITIES]
    else:
        value = legacy_influences({**data, **options})
    if isinstance(value, str):
        return [value] if value else []
    return [str(entity) for entity in (value or []) if entity]


class BatteryEstimatorConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Battery Estimator."""

    VERSION = 1

    def __init__(self) -> None:
        self._battery_entity: str | None = None
        self._suggested: dict[str, Any] = {}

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
        """Choose the charging sensor and discharge-influence sensors."""
        assert self._battery_entity is not None
        if user_input is not None:
            data: dict[str, Any] = {
                CONF_BATTERY_ENTITY: self._battery_entity,
                CONF_IMPORT_HISTORY: bool(
                    user_input.get(CONF_IMPORT_HISTORY, DEFAULT_IMPORT_HISTORY)
                ),
            }
            charging = user_input.get(CONF_CHARGING_ENTITY)
            if charging:
                data[CONF_CHARGING_ENTITY] = charging
            influences = user_input.get(CONF_INFLUENCING_ENTITIES) or []
            if isinstance(influences, str):
                influences = [influences]
            if influences:
                data[CONF_INFLUENCING_ENTITIES] = [
                    str(entity) for entity in influences if entity
                ]
            state = self.hass.states.get(self._battery_entity)
            title = state.name if state is not None else self._battery_entity
            return self.async_create_entry(title=str(title), data=data)

        fields: dict[Any, Any] = {}
        suggested_charging = self._suggested.get(CONF_CHARGING_ENTITY)
        if suggested_charging:
            fields[
                vol.Optional(
                    CONF_CHARGING_ENTITY,
                    description={"suggested_value": suggested_charging},
                )
            ] = EntitySelector(EntitySelectorConfig())
        else:
            fields[vol.Optional(CONF_CHARGING_ENTITY)] = EntitySelector(
                EntitySelectorConfig()
            )
        suggested_influences = self._suggested.get(CONF_INFLUENCING_ENTITIES) or []
        if suggested_influences:
            fields[
                vol.Optional(
                    CONF_INFLUENCING_ENTITIES,
                    description={"suggested_value": suggested_influences},
                )
            ] = EntitySelector(EntitySelectorConfig(multiple=True))
        else:
            fields[vol.Optional(CONF_INFLUENCING_ENTITIES)] = EntitySelector(
                EntitySelectorConfig(multiple=True)
            )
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
    """Tune update interval, discharge sensors and learning options."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        current_influences = _current_influences(self.config_entry)
        if user_input is not None:
            data = dict(user_input)
            influences = data.get(CONF_INFLUENCING_ENTITIES) or []
            if isinstance(influences, str):
                influences = [influences]
            data[CONF_INFLUENCING_ENTITIES] = [
                str(entity) for entity in influences if entity
            ]
            return self.async_create_entry(title="", data=data)

        options = self.config_entry.options
        fields: dict[Any, Any] = {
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
        if current_influences:
            fields[
                vol.Optional(
                    CONF_INFLUENCING_ENTITIES,
                    description={"suggested_value": current_influences},
                )
            ] = EntitySelector(EntitySelectorConfig(multiple=True))
        else:
            fields[vol.Optional(CONF_INFLUENCING_ENTITIES)] = EntitySelector(
                EntitySelectorConfig(multiple=True)
            )
        return self.async_show_form(
            step_id="init", data_schema=vol.Schema(fields)
        )
