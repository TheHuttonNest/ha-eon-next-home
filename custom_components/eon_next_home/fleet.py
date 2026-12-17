"""Each car's own device and controls, for accounts with two or more EVs.

E.ON Next can hold several cars on one account and smart-charges whichever is
plugged in. The integration's original EV entities follow one car (the first
E.ON lists); with two or more cars, each also gets its own device here.

Each control writes to one car only, by its own E.ON device ID, using the same
E.ON calls as the integration's original controls (setDevicePreferences,
updateDeviceSmartControl, updateBoostCharge). Nothing here runs on its own: a
write only happens when the entity is changed by a person or automation.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import time
from typing import Any

import aiohttp
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.components.time import TimeEntity
from homeassistant.const import PERCENTAGE
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    ATTRIBUTION,
    DOMAIN,
    MUTATION_BOOST_CHARGE,
    MUTATION_SMART_CONTROL,
)
from .coordinator import (
    EonNextEVCoordinator,
    _schedules_of,
    describe_preferences,
    fleet_cars,
)
from .energy import EonNextConfigEntry, offer

# Per-car devices only appear once the account has this many cars: with one,
# the original EV entities already cover it
MIN_CARS = 2

type CarList = list[dict[str, Any]]


def car_label(car: dict[str, Any], cars: CarList) -> str:
    """The car's make and model; numbered when another car has the same ones.

    Numbered in order of device ID, not the order E.ON lists the cars in: that
    order can change (a car added, or the followed car moved to the front), and
    a car's number shouldn't move to another car when it does.
    """
    base = " ".join(x for x in (car.get("make"), car.get("model")) if x) or "EV"
    same = sorted(
        str(c.get("id"))
        for c in cars
        if (" ".join(x for x in (c.get("make"), c.get("model")) if x) or "EV") == base
    )
    if len(same) < MIN_CARS or str(car.get("id")) not in same:
        return base
    return f"{base} {same.index(str(car.get('id'))) + 1}"


def fleet_device_info(account: str, car: dict[str, Any], cars: CarList) -> DeviceInfo:
    """The full device of one car, the same from every entity on it.

    Every entity passes the name, make and model, so the device is named
    whichever platform loads first (entity IDs are made from its name).
    """
    return DeviceInfo(
        identifiers={(DOMAIN, f"{account}_fleet_{car['id']}")},
        name=f"E.ON {car_label(car, cars)}",
        manufacturer=car.get("make") or "E.ON Next",
        model=car.get("model"),
    )


@callback
def async_setup_fleet(
    entry: EonNextConfigEntry,
    add: AddEntitiesCallback,
    per_car: Callable[[dict[str, Any], CarList], Sequence[Entity]],
    account_wide: Callable[[], Sequence[Entity]] | None = None,
) -> None:
    """Add a platform's per-car entities now and for any car added later.

    Nothing is added until E.ON lists at least MIN_CARS cars. After every poll
    a car not yet seen gets its entities, so a second car added in the E.ON
    Next app appears without reloading the integration.
    """
    data = entry.runtime_data
    coordinator = data.ev
    added: set[str] = set()
    account_added = False

    @callback
    def _add_new() -> None:
        nonlocal account_added
        cars = fleet_cars(coordinator.data)
        if len(cars) < MIN_CARS:
            return
        new: list[Entity] = []
        if account_wide is not None and not account_added:
            account_added = True
            new += account_wide()
        for car in cars:
            if car["id"] not in added:
                added.add(car["id"])
                new += per_car(car, cars)
        if new:
            add(offer(data, new))

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))


class _FleetEntity(CoordinatorEntity[EonNextEVCoordinator]):
    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EonNextEVCoordinator,
        car: dict[str, Any],
        cars: CarList,
        key: str,
    ) -> None:
        super().__init__(coordinator)
        self._car_id = car["id"]
        account = coordinator.account_number
        self._attr_unique_id = f"{account}_fleet_{self._car_id}_{key}"
        self._attr_device_info = fleet_device_info(account, car, cars)

    def _car(self) -> dict[str, Any] | None:
        return next(
            (c for c in fleet_cars(self.coordinator.data) if c["id"] == self._car_id),
            None,
        )

    @property
    def available(self) -> bool:
        return super().available and self._car() is not None

    def _prefs(self) -> dict[str, Any]:
        return describe_preferences(_schedules_of(self._car() or {}))


class FleetTargetCharge(_FleetEntity, NumberEntity):
    """One car's target charge."""

    _attr_name = "Target Charge"
    _attr_native_min_value = 10
    _attr_native_max_value = 100
    _attr_native_step = 5
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:battery-charging-80"

    def __init__(
        self, coordinator: EonNextEVCoordinator, car: dict[str, Any], cars: CarList
    ) -> None:
        super().__init__(coordinator, car, cars, "target_charge")

    @property
    def native_value(self) -> float | None:
        return self._prefs()["target_charge"]

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_device_preferences(
            self._car_id, target_soc=int(value)
        )


class FleetReadyBy(_FleetEntity, TimeEntity):
    """One car's ready-by time."""

    _attr_name = "Ready By"
    _attr_icon = "mdi:clock-check-outline"

    def __init__(
        self, coordinator: EonNextEVCoordinator, car: dict[str, Any], cars: CarList
    ) -> None:
        super().__init__(coordinator, car, cars, "ready_by")

    @property
    def native_value(self) -> time | None:
        value = self._prefs()["ready_by"]
        try:
            return time.fromisoformat(value) if value else None
        except ValueError:
            return None

    async def async_set_value(self, value: time) -> None:
        await self.coordinator.async_set_device_preferences(
            self._car_id, ready_by=value.strftime("%H:%M")
        )


class _FleetSwitch(_FleetEntity, SwitchEntity):
    _attr_device_class = SwitchDeviceClass.SWITCH

    def __init__(
        self,
        coordinator: EonNextEVCoordinator,
        car: dict[str, Any],
        cars: CarList,
        key: str,
    ) -> None:
        super().__init__(coordinator, car, cars, key)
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

    def __init__(
        self, coordinator: EonNextEVCoordinator, car: dict[str, Any], cars: CarList
    ) -> None:
        super().__init__(coordinator, car, cars, "smart_charging")

    @property
    def is_on(self) -> bool | None:
        if self._optimistic_on is not None:
            return self._optimistic_on
        suspended = ((self._car() or {}).get("status") or {}).get("isSuspended")
        return None if not isinstance(suspended, bool) else not suspended

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._mutate(
            MUTATION_SMART_CONTROL, "UNSUSPEND", True, "resume smart charging"
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._mutate(
            MUTATION_SMART_CONTROL, "SUSPEND", False, "suspend smart charging"
        )


class FleetBoostCharge(_FleetSwitch):
    """ON = charge this car now at full power; OFF = cancel the boost."""

    _attr_name = "Boost Charge"
    _attr_icon = "mdi:battery-charging-100"

    def __init__(
        self, coordinator: EonNextEVCoordinator, car: dict[str, Any], cars: CarList
    ) -> None:
        super().__init__(coordinator, car, cars, "boost_charge")

    @property
    def is_on(self) -> bool | None:
        if self._optimistic_on is not None:
            return self._optimistic_on
        car = self._car()
        if car is None:
            return None
        return any(
            (s.get("type") or "").upper() == "BOOST" for s in car.get("plan") or []
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._mutate(
            MUTATION_BOOST_CHARGE, "BOOST", True, "start the boost charge"
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._mutate(
            MUTATION_BOOST_CHARGE, "CANCEL", False, "cancel the boost charge"
        )
