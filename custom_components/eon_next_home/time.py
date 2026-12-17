"""Time entities for E.ON Next EV Smart Charging (ready-by time picker)."""

from __future__ import annotations

import logging
from datetime import time
from typing import Any

from homeassistant.components.time import TimeEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import ATTRIBUTION
from .coordinator import EonNextEVCoordinator
from .energy import EonNextConfigEntry, offer
from .fleet import FleetReadyBy, async_setup_fleet

_LOGGER = logging.getLogger(__name__)

# Changes from this platform are sent to E.ON one at a time
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EonNextConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up E.ON Next EV time entities."""
    coordinator: EonNextEVCoordinator = entry.runtime_data.ev
    if coordinator.has_ev:
        async_add_entities(
            offer(entry.runtime_data, [EonNextEVReadyByTime(coordinator)])
        )
        # Each car's own control (accounts with two or more cars)
        async_setup_fleet(
            entry,
            async_add_entities,
            lambda car, cars: [FleetReadyBy(coordinator, car, cars)],
        )


def _parse_time(value: str | None) -> time | None:
    """Parse an "HH:MM" or "HH:MM:SS" string from the API into a time object."""
    if not value:
        return None
    try:
        parts = value.split(":")
        return time(int(parts[0]), int(parts[1]))
    except (AttributeError, IndexError, ValueError):
        return None


class EonNextEVReadyByTime(CoordinatorEntity[EonNextEVCoordinator], TimeEntity):
    """Time picker for the EV autopilot ready-by time."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_name = "Ready By"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:clock-outline"

    def __init__(self, coordinator: EonNextEVCoordinator) -> None:
        """Initialise the time entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.account_number}_ready_by"
        self._attr_device_info = coordinator.device_info

    @property
    def native_value(self) -> time | None:
        """Return the current ready-by time."""
        prefs: dict[str, Any] = (self.coordinator.data or {}).get(
            "vehicleChargingPreferences"
        ) or {}
        return _parse_time(prefs.get("weekdayTargetTime"))

    async def async_set_value(self, value: time) -> None:
        """Write the new ready-by time to E.ON Next and confirm it was kept.

        The target charge E.ON holds is read fresh and sent back unchanged.
        """
        ready_by = value.strftime("%H:%M")
        _LOGGER.debug("Setting ready-by time to %s", ready_by)
        await self.coordinator.async_set_charge_preferences(ready_by=ready_by)
        # E.ON re-plans after a change; pick the new slots up
        await self.coordinator.async_request_refresh()
