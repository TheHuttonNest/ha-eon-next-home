"""per-car controls for every EV on the E.ON Next account.

Each control writes to one car only, by its own E.ON device ID, using the same
E.ON calls as the integration's built-in controls (setDevicePreferences,
updateDeviceSmartControl, updateBoostCharge). Nothing here runs on its own:
a write only happens when the entity is changed by a person or automation.
"""

from __future__ import annotations

import logging
from datetime import time
from typing import Any

import aiohttp
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.components.time import TimeEntity
from homeassistant.const import PERCENTAGE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import ATTRIBUTION, DEFAULT_READY_BY, DEFAULT_TARGET_SOC, DOMAIN
from .coordinator import EonNextEVCoordinator, _schedules_of, describe_preferences

_LOGGER = logging.getLogger(__name__)

MUTATION_SMART_CONTROL = """
mutation UpdateSmartControl($deviceId: ID!, $action: SmartControlAction!) {
  updateDeviceSmartControl(input: { deviceId: $deviceId, action: $action }) {
    id
  }
}
"""

MUTATION_BOOST_CHARGE = """
mutation BoostCharge($deviceId: String!, $action: UpdateBoostChargeAction!) {
  updateBoostCharge(input: { deviceId: $deviceId, action: $action }) {
    __typename
  }
}
"""


def fleet_cars(coordinator: EonNextEVCoordinator) -> list[dict[str, Any]]:
    return (coordinator.data or {}).get("ev_fleet") or []


def _find(devices: list[dict[str, Any]] | None, car_id: str) -> dict[str, Any] | None:
    return next((d for d in devices or [] if d.get("id") == car_id), None)


async def async_set_car_preferences(
    coordinator: EonNextEVCoordinator,
    car_id: str,
    target_soc: int | None = None,
    ready_by: str | None = None,
) -> None:
    """Write one car's target and/or ready-by time, then confirm E.ON kept them."""
    async with coordinator._prefs_lock:  # noqa: SLF001
        coordinator._prefs_version += 1  # noqa: SLF001
        coordinator._prefs_writing += 1  # noqa: SLF001
        try:
            now = await coordinator._async_read_preferences()  # noqa: SLF001
            car = _find(now.get("devices"), car_id)
            if car is None:
                raise HomeAssistantError(
                    "E.ON Next no longer lists this car; nothing was changed"
                )
            current = describe_preferences(_schedules_of(car))
            target = int(
                target_soc
                if target_soc is not None
                else current["target_charge"] or DEFAULT_TARGET_SOC
            )
            when = (ready_by or current["ready_by"] or DEFAULT_READY_BY)[:5]
            await coordinator.async_set_preferences(when, target, car_id)
            back = await coordinator._async_read_preferences()  # noqa: SLF001
            kept = describe_preferences(_schedules_of(_find(back.get("devices"), car_id) or {}))
            if kept["target_charge"] != target or kept["ready_by"] != when:
                raise HomeAssistantError(
                    f"E.ON Next didn't keep {target}% by {when}; it holds "
                    f"{kept['target_charge']}% by {kept['ready_by']}"
                )
        finally:
            coordinator._prefs_writing -= 1  # noqa: SLF001
    coordinator._start_busy()  # noqa: SLF001
    await coordinator.async_request_refresh()


class _FleetEntity(CoordinatorEntity[EonNextEVCoordinator]):
    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True

    def __init__(self, coordinator: EonNextEVCoordinator, car: dict[str, Any], key: str) -> None:
        super().__init__(coordinator)
        self._car_id = car["id"]
        self._attr_unique_id = f"{coordinator.account_number}_fleet_{self._car_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{coordinator.account_number}_fleet_{self._car_id}")},
        )

    def _car(self) -> dict[str, Any] | None:
        return _find(fleet_cars(self.coordinator), self._car_id)

    @property
    def available(self) -> bool:
        return super().available and self._car() is not None

    def _prefs(self) -> dict[str, Any]:
        return describe_preferences(_schedules_of(self._car() or {}))


class FleetTargetCharge(_FleetEntity, NumberEntity):
    _attr_name = "Target Charge"
    _attr_native_min_value = 10
    _attr_native_max_value = 100
    _attr_native_step = 5
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:battery-charging-80"

    def __init__(self, coordinator: EonNextEVCoordinator, car: dict[str, Any]) -> None:
        super().__init__(coordinator, car, "target_charge")

    @property
    def native_value(self) -> float | None:
        return self._prefs()["target_charge"]

    async def async_set_native_value(self, value: float) -> None:
        await async_set_car_preferences(self.coordinator, self._car_id, target_soc=int(value))


class FleetReadyBy(_FleetEntity, TimeEntity):
    _attr_name = "Ready By"
    _attr_icon = "mdi:clock-check-outline"

    def __init__(self, coordinator: EonNextEVCoordinator, car: dict[str, Any]) -> None:
        super().__init__(coordinator, car, "ready_by")

    @property
    def native_value(self) -> time | None:
        value = self._prefs()["ready_by"]
        try:
            return time.fromisoformat(value) if value else None
        except ValueError:
            return None

    async def async_set_value(self, value: time) -> None:
        await async_set_car_preferences(
            self.coordinator, self._car_id, ready_by=value.strftime("%H:%M")
        )


class _FleetSwitch(_FleetEntity, SwitchEntity):
    _attr_device_class = SwitchDeviceClass.SWITCH

    def __init__(self, coordinator: EonNextEVCoordinator, car: dict[str, Any], key: str) -> None:
        super().__init__(coordinator, car, key)
        self._optimistic_on: bool | None = None

    @property
    def assumed_state(self) -> bool:
        return self._optimistic_on is not None

    def _handle_coordinator_update(self) -> None:
        self._optimistic_on = None
        super()._handle_coordinator_update()

    async def _mutate(self, query: str, action: str, on: bool, what: str) -> None:
        self._optimistic_on = on
        self.async_write_ha_state()
        try:
            await self.coordinator.async_graphql_mutation(
                query, {"deviceId": self._car_id, "action": action}
            )
        except (HomeAssistantError, aiohttp.ClientError, TimeoutError) as err:
            self._optimistic_on = None
            self.async_write_ha_state()
            raise HomeAssistantError(f"Couldn't {what}: {err}") from err
        await self.coordinator.async_request_refresh()


class FleetSmartCharging(_FleetSwitch):
    """ON = E.ON plans this car's charging; OFF = suspended for this car."""

    _attr_name = "Smart Charging"
    _attr_icon = "mdi:ev-station"

    def __init__(self, coordinator: EonNextEVCoordinator, car: dict[str, Any]) -> None:
        super().__init__(coordinator, car, "smart_charging")

    @property
    def is_on(self) -> bool | None:
        if self._optimistic_on is not None:
            return self._optimistic_on
        suspended = ((self._car() or {}).get("status") or {}).get("isSuspended")
        return None if not isinstance(suspended, bool) else not suspended

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._mutate(MUTATION_SMART_CONTROL, "UNSUSPEND", True, "resume smart charging")

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._mutate(MUTATION_SMART_CONTROL, "SUSPEND", False, "suspend smart charging")


class FleetBoostCharge(_FleetSwitch):
    """ON = charge this car now at full power; OFF = cancel the boost."""

    _attr_name = "Boost Charge"
    _attr_icon = "mdi:battery-charging-100"

    def __init__(self, coordinator: EonNextEVCoordinator, car: dict[str, Any]) -> None:
        super().__init__(coordinator, car, "boost_charge")

    @property
    def is_on(self) -> bool | None:
        if self._optimistic_on is not None:
            return self._optimistic_on
        car = self._car()
        if car is None:
            return None
        return any((s.get("type") or "").upper() == "BOOST" for s in car.get("plan") or [])

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._mutate(MUTATION_BOOST_CHARGE, "BOOST", True, "start the boost charge")

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._mutate(MUTATION_BOOST_CHARGE, "CANCEL", False, "cancel the boost charge")


def fleet_entities(platform: str, coordinator: EonNextEVCoordinator) -> list[Any]:
    """The per-car entities for one platform ('number', 'time' or 'switch')."""
    cars = fleet_cars(coordinator)
    if platform == "number":
        return [FleetTargetCharge(coordinator, c) for c in cars]
    if platform == "time":
        return [FleetReadyBy(coordinator, c) for c in cars]
    if platform == "switch":
        return [FleetSmartCharging(coordinator, c) for c in cars] + [
            FleetBoostCharge(coordinator, c) for c in cars
        ]
    return []
