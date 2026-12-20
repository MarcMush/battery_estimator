"""Sensor platform for Battery Estimator."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_BATTERY_ENTITY, DOMAIN
from .coordinator import BatteryEstimatorController


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the estimated battery and calibration sensors."""
    controller: BatteryEstimatorController = hass.data[DOMAIN][entry.entry_id]
    device_info = _device_info(hass, entry, controller)
    async_add_entities(
        [
            BatteryEstimatorSensor(controller, device_info),
            BatteryEstimatorUnadjustedSensor(controller, device_info),
            BatteryEstimatorMinSensor(controller, device_info),
            BatteryEstimatorMaxSensor(controller, device_info),
            BatteryEstimatorRateSensor(controller, device_info),
        ]
    )


def _device_info(
    hass: HomeAssistant,
    entry: ConfigEntry,
    controller: BatteryEstimatorController,
) -> DeviceInfo:
    """Attach the estimate to the source device when possible."""
    battery_entity = controller.config[CONF_BATTERY_ENTITY]
    entity_entry = er.async_get(hass).async_get(battery_entity)
    if entity_entry is not None and entity_entry.device_id:
        device = dr.async_get(hass).async_get(entity_entry.device_id)
        if device is not None and device.identifiers:
            return DeviceInfo(
                identifiers=set(device.identifiers),
                name=device.name_by_user or device.name,
                manufacturer=device.manufacturer,
                model=device.model,
            )
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title,
        manufacturer="Battery Estimator",
        model="Estimated battery",
    )


class _BatteryEstimateEntity(SensorEntity):
    """Shared controller listener for battery estimate entities."""

    _attr_should_poll = False
    _attr_has_entity_name = False

    def __init__(
        self,
        controller: BatteryEstimatorController,
        device_info: DeviceInfo,
        *,
        name: str,
        unique_suffix: str = "",
    ) -> None:
        self._controller = controller
        self._attr_name = name
        self._attr_unique_id = (
            f"{controller.config[CONF_BATTERY_ENTITY]}_battery_estimate"
            f"{unique_suffix}"
        )
        self._attr_device_info = device_info

    async def async_added_to_hass(self) -> None:
        """Subscribe to controller updates."""
        self.async_on_remove(
            self._controller.async_add_listener(self.async_write_ha_state)
        )


def _battery_icon(percent: float | None, charging: bool) -> str:
    """Return a battery icon for a percentage and charging state."""
    if charging:
        return "mdi:battery-charging"
    if percent is None:
        return "mdi:battery-unknown"
    if percent >= 95:
        return "mdi:battery"
    if percent < 10:
        return "mdi:battery-outline"
    bucket = int(percent // 10) * 10
    return f"mdi:battery-{max(10, min(90, bucket))}"


class BatteryEstimatorSensor(_BatteryEstimateEntity):
    """Corrected battery percentage."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_suggested_display_precision = 1

    def __init__(
        self,
        controller: BatteryEstimatorController,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(
            controller,
            device_info,
            name="Estimated battery",
        )

    @property
    def available(self) -> bool:
        return self._controller.available

    @property
    def native_value(self) -> float | None:
        percent = self._controller.percent
        return round(percent, 1) if percent is not None else None

    @property
    def icon(self) -> str:
        return _battery_icon(self._controller.percent, self._controller.charging)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._controller.attributes


class BatteryEstimatorUnadjustedSensor(_BatteryEstimateEntity):
    """Estimated battery on the raw 0..100 scale, without min/max correction."""

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_suggested_display_precision = 1

    def __init__(
        self,
        controller: BatteryEstimatorController,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(
            controller,
            device_info,
            name="Estimated battery unadjusted",
            unique_suffix="_unadjusted",
        )

    @property
    def available(self) -> bool:
        return self._controller.available

    @property
    def native_value(self) -> float | None:
        percent = self._controller.unadjusted_percent
        return round(percent, 1) if percent is not None else None

    @property
    def icon(self) -> str:
        return _battery_icon(
            self._controller.unadjusted_percent, self._controller.charging
        )


class _BatteryEstimatorLimitSensor(_BatteryEstimateEntity):
    """Learned raw battery limit in percent."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_suggested_display_precision = 2


class BatteryEstimatorMinSensor(_BatteryEstimatorLimitSensor):
    """Raw level that means the battery is empty."""

    def __init__(
        self,
        controller: BatteryEstimatorController,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(
            controller,
            device_info,
            name="Estimated battery minimum",
            unique_suffix="_min",
        )

    @property
    def native_value(self) -> float | None:
        return round(self._controller.min_level, 2)


class BatteryEstimatorMaxSensor(_BatteryEstimatorLimitSensor):
    """Raw-equivalent level when the battery is truly full."""

    def __init__(
        self,
        controller: BatteryEstimatorController,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(
            controller,
            device_info,
            name="Estimated battery maximum",
            unique_suffix="_max",
        )

    @property
    def native_value(self) -> float | None:
        return round(self._controller.max_level, 2)


class BatteryEstimatorRateSensor(_BatteryEstimateEntity):
    """Signed estimated battery rate in percent points per hour."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "%/h"
    _attr_suggested_display_precision = 2

    def __init__(
        self,
        controller: BatteryEstimatorController,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(
            controller,
            device_info,
            name="Estimated battery rate",
            # Keep the old unique suffix to preserve existing entity history.
            unique_suffix="_discharge_rate",
        )

    @property
    def available(self) -> bool:
        return self._controller.available

    @property
    def native_value(self) -> float | None:
        rate = self._controller.rate
        return round(rate, 2) if rate is not None else None
