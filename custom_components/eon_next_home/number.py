"""Number entities for E.ON Next EV Smart Charging (target SoC slider)."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import ATTRIBUTION
from .coordinator import EonNextEVCoordinator
from .energy import EonNextConfigEntry, offer
from .fleet import FleetTargetCharge, async_setup_fleet

_LOGGER = logging.getLogger(__name__)

# Changes from this platform are sent to E.ON one at a time
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EonNextConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up E.ON Next EV number entities."""
    coordinator: EonNextEVCoordinator = entry.runtime_data.ev
    if coordinator.has_ev:
        async_add_entities(offer(entry.runtime_data, [EonNextEVSocNumber(coordinator)]))
        # Each car's own control (accounts with two or more cars)
        async_setup_fleet(
            entry,
            async_add_entities,
            lambda car, cars: [FleetTargetCharge(coordinator, car, cars)],
        )


class EonNextEVSocNumber(CoordinatorEntity[EonNextEVCoordinator], NumberEntity):
    """Slider for the EV autopilot target state-of-charge."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_name = "Target Charge"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 10
    _attr_native_max_value = 100
    _attr_native_step = 5
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:battery-charging-80"

    def __init__(self, coordinator: EonNextEVCoordinator) -> None:
        """Initialise the number entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.account_number}_target_soc"
        self._attr_device_info = coordinator.device_info

    @property
    def native_value(self) -> float | None:
        """Return the current target SoC."""
        prefs: dict[str, Any] = (self.coordinator.data or {}).get(
            "vehicleChargingPreferences"
        ) or {}
        val = prefs.get("weekdayTargetSoc")
        try:
            return float(val) if val is not None else None
        except (TypeError, ValueError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        """Write the new target SoC to E.ON Next and confirm it was kept.

        The ready-by time E.ON holds is read fresh and sent back unchanged.
        """
        target_soc = int(value)
        _LOGGER.debug("Setting target SoC to %s%%", target_soc)
        await self.coordinator.async_set_charge_preferences(target_soc=target_soc)
        # E.ON re-plans after a change; pick the new slots up
        await self.coordinator.async_request_refresh()
