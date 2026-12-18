"""Switch entities for E.ON Next EV Smart Charging."""

from __future__ import annotations

import logging

import aiohttp
from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import ATTRIBUTION, MUTATION_BOOST_CHARGE, MUTATION_SMART_CONTROL
from .coordinator import EonNextEVCoordinator, _ev_device
from .energy import EonNextConfigEntry, offer
from .fleet import FleetBoostCharge, FleetSmartCharging, async_setup_fleet

_LOGGER = logging.getLogger(__name__)

# Changes from this platform are sent to E.ON one at a time
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EonNextConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up E.ON Next EV switch entities."""
    coordinator: EonNextEVCoordinator = entry.runtime_data.ev
    if coordinator.has_ev:
        async_add_entities(
            offer(
                entry.runtime_data,
                [
                    EonNextEVBoostChargeSwitch(coordinator),
                    EonNextEVSmartControlSwitch(coordinator),
                ],
            )
        )
        # Each car's own controls (accounts with two or more cars)
        async_setup_fleet(
            entry,
            async_add_entities,
            lambda car, cars: [
                FleetSmartCharging(coordinator, car, cars),
                FleetBoostCharge(coordinator, car, cars),
            ],
        )


class EonNextEVBoostChargeSwitch(CoordinatorEntity[EonNextEVCoordinator], SwitchEntity):
    """Switch that triggers (or cancels) an immediate boost charge.

    ON  = Start a boost charge right now at full charger power.
    OFF = Cancel an active boost and return to smart schedule.
    """

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_name = "Boost Charge"
    _attr_icon = "mdi:battery-charging-100"
    _attr_device_class = SwitchDeviceClass.SWITCH

    # Sources that indicate a boost/manual dispatch is active.
    # "bump-charge" confirmed from live API response.
    BOOST_SOURCES = frozenset({"bump-charge", "boost"})

    def __init__(self, coordinator: EonNextEVCoordinator) -> None:
        """Initialise the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.account_number}_boost_charge"
        self._attr_device_info = coordinator.device_info
        # Optimistic state: held between mutation and next coordinator refresh
        self._optimistic_on: bool | None = None

    @property
    def is_on(self) -> bool | None:
        """Return True when a boost charge is active.

        Uses optimistic state immediately after a mutation, then falls back to
        API data once the coordinator refreshes.
        """
        if self._optimistic_on is not None:
            return self._optimistic_on

        if not self.coordinator.data:
            return None

        dispatches = self.coordinator.data.get("plannedDispatches") or []
        return any(
            ((d.get("meta") or {}).get("source") or "").lower() in self.BOOST_SOURCES
            for d in dispatches
        )

    @property
    def assumed_state(self) -> bool:
        """Tell HA we use optimistic state so it renders correctly."""
        return self._optimistic_on is not None

    def _handle_coordinator_update(self) -> None:
        """Clear optimistic state when fresh data arrives."""
        self._optimistic_on = None
        super()._handle_coordinator_update()

    async def async_turn_on(self, **kwargs) -> None:
        """Start a boost charge."""
        self._optimistic_on = True
        self.async_write_ha_state()
        await self._send("BOOST")

    async def async_turn_off(self, **kwargs) -> None:
        """Cancel an active boost charge."""
        self._optimistic_on = False
        self.async_write_ha_state()
        await self._send("CANCEL")

    def _rollback(self) -> None:
        """Drop the optimistic state so the switch shows E.ON's view again."""
        self._optimistic_on = None
        self.async_write_ha_state()

    async def _send(self, action: str) -> None:
        # Raise rather than log, so the UI and any automation calling the
        # service see that E.ON didn't take the change
        verb = "start" if action == "BOOST" else "cancel"
        # Held from finding the car to sending: another car can't be chosen
        # in between
        async with self.coordinator.command_lock:
            try:
                device_id = await _linked_device_id(
                    self.coordinator, f"{verb} the boost charge"
                )
            except HomeAssistantError:
                self._rollback()
                raise
            try:
                await self.coordinator.async_graphql_mutation(
                    MUTATION_BOOST_CHARGE,
                    {"deviceId": device_id, "action": action},
                )
            except (HomeAssistantError, aiohttp.ClientError, TimeoutError) as err:
                self._rollback()
                raise HomeAssistantError(
                    f"Couldn't {verb} the boost charge: {err}"
                ) from err
        await self.coordinator.async_request_refresh()


class EonNextEVSmartControlSwitch(
    CoordinatorEntity[EonNextEVCoordinator], SwitchEntity
):
    """Switch for E.ON's smart control of the EV (the app's pause/resume).

    ON  = E.ON plans and controls charging (normal).
    OFF = smart control suspended: E.ON stops planning and leaves the car alone,
          e.g. while away or to charge on your own terms. Turn back on to resume.
    """

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_name = "Smart Charging"
    _attr_icon = "mdi:ev-station"
    _attr_device_class = SwitchDeviceClass.SWITCH

    def __init__(self, coordinator: EonNextEVCoordinator) -> None:
        """Initialise the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.account_number}_smart_control"
        self._attr_device_info = coordinator.device_info
        # Optimistic state: held between mutation and next coordinator refresh
        self._optimistic_on: bool | None = None

    def _suspended(self) -> bool | None:
        ev = _ev_device(self.coordinator.data)
        value = (ev.get("status") or {}).get("isSuspended")
        return value if isinstance(value, bool) else None

    @property
    def is_on(self) -> bool | None:
        """Return True while E.ON's smart control is active (not suspended)."""
        if self._optimistic_on is not None:
            return self._optimistic_on
        suspended = self._suspended()
        return None if suspended is None else not suspended

    @property
    def assumed_state(self) -> bool:
        """Tell HA we use optimistic state so it renders correctly."""
        return self._optimistic_on is not None

    def _handle_coordinator_update(self) -> None:
        """Clear optimistic state when fresh data arrives."""
        self._optimistic_on = None
        super()._handle_coordinator_update()

    async def async_turn_on(self, **kwargs) -> None:
        """Resume smart control."""
        await self._send(True)

    async def async_turn_off(self, **kwargs) -> None:
        """Suspend smart control."""
        await self._send(False)

    async def _send(self, on: bool) -> None:
        # Raise rather than log, so the UI and any automation calling the
        # service see that E.ON didn't take the change
        verb = "resume" if on else "suspend"
        # Held from finding the car to sending: another car can't be chosen
        # in between
        async with self.coordinator.command_lock:
            device_id = await _linked_device_id(
                self.coordinator, f"{verb} smart charging"
            )
            self._optimistic_on = on
            self.async_write_ha_state()
            try:
                await self.coordinator.async_graphql_mutation(
                    MUTATION_SMART_CONTROL,
                    {"deviceId": device_id, "action": "UNSUSPEND" if on else "SUSPEND"},
                )
            except (HomeAssistantError, aiohttp.ClientError, TimeoutError) as err:
                self._optimistic_on = None
                self.async_write_ha_state()
                raise HomeAssistantError(
                    f"Couldn't {verb} E.ON smart charging: {err}"
                ) from err
        await self.coordinator.async_request_refresh()


async def _linked_device_id(coordinator: EonNextEVCoordinator, what: str) -> str:
    """The car E.ON reports as linked right now, read fresh rather than polled.

    With two cars on one account, the car seen at the last poll may not be the
    one linked now, and a command sent to it would act on the other car. what
    completes the error messages, e.g. "suspend smart charging".
    """
    try:
        device_id = await coordinator.async_linked_vehicle_id()
    except (HomeAssistantError, aiohttp.ClientError, TimeoutError) as err:
        raise HomeAssistantError(
            f"Couldn't {what}: couldn't check which car E.ON Next is linked to: {err}"
        ) from err
    if not device_id:
        raise HomeAssistantError(f"Can't {what}: E.ON Next has no car linked")
    return device_id
