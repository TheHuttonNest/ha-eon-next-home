"""Select entity for E.ON Next EV Smart Charging (which car the entities follow).

E.ON can have more than one car registered for smart charging on an account.
The integration's EV entities follow one of them. Automatic, the default,
follows the car E.ON can smart charge now; choosing a car pins it instead.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import ATTRIBUTION
from .coordinator import EonNextEVCoordinator
from .energy import EonNextConfigEntry, offer

# Changes from this platform are sent to E.ON one at a time
PARALLEL_UPDATES = 1

# The option that follows the car E.ON can smart charge now, rather than one car
AUTOMATIC = "Automatic"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EonNextConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the E.ON Next EV select entity."""
    coordinator: EonNextEVCoordinator = entry.runtime_data.ev
    if coordinator.has_ev:
        async_add_entities(
            offer(entry.runtime_data, [EonNextEVVehicleSelect(coordinator)])
        )


def vehicle_options(vehicles: list[dict[str, Any]]) -> dict[str, str]:
    """Option label -> device ID, one per car.

    A car is labelled with its name. Cars with the same name (or none), or
    a car named like the Automatic option, are told apart by the end of
    their device ID. Any label that still matches another
    (two IDs that end alike, or another car actually called "Tesla (1234)") gets
    the whole ID instead, and failing that its place among the IDs in order.
    Labels depend only on the cars, not the order E.ON lists them in.
    """
    names = [v.get("name") or "Vehicle" for v in vehicles]
    ids = [str(v.get("id")) for v in vehicles]
    labels = [
        name
        if names.count(name) == 1 and name != AUTOMATIC
        else f"{name} ({vehicle_id[-4:]})"
        for name, vehicle_id in zip(names, ids, strict=True)
    ]
    labels = [
        label if labels.count(label) == 1 else f"{name} ({vehicle_id})"
        for label, name, vehicle_id in zip(labels, names, ids, strict=True)
    ]
    ranked = sorted(ids)
    labels = [
        label
        if labels.count(label) == 1
        else f"{label} #{ranked.index(vehicle_id) + 1}"
        for label, vehicle_id in zip(labels, ids, strict=True)
    ]
    return {
        label: vehicle.get("id")
        for label, vehicle in zip(labels, vehicles, strict=True)
    }


class EonNextEVVehicleSelect(CoordinatorEntity[EonNextEVCoordinator], SelectEntity):
    """Which of the account's cars the EV entities read and write."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_name = "Vehicle Choice"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:car-multiple"

    def __init__(self, coordinator: EonNextEVCoordinator) -> None:
        """Initialise the select entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.account_number}_vehicle_choice"
        self._attr_device_info = coordinator.device_info

    @property
    def _options(self) -> dict[str, str]:
        return vehicle_options(self.coordinator.ev_vehicles)

    @property
    def _chosen(self) -> bool:
        """A car is pinned, and E.ON still lists it (else it's Automatic)."""
        chosen = self.coordinator.chosen_vehicle_id
        return chosen is not None and chosen in self._options.values()

    @property
    def options(self) -> list[str]:
        """Automatic, then the account's cars ordered by device ID.

        The coordinator lists the car in use first, so its order changes with
        every choice; a fixed order keeps select_next and select_first working.
        """
        cars = [label for label, _ in sorted(self._options.items(), key=_by_id)]
        return [AUTOMATIC, *cars] if cars else []

    @property
    def current_option(self) -> str | None:
        """The car pinned, else Automatic (None with no car)."""
        if not self._options:
            return None
        return self._following if self._chosen else AUTOMATIC

    @property
    def _following(self) -> str | None:
        in_use = self.coordinator.ev_device_id
        return next(
            (label for label, vid in self._options.items() if vid == in_use), None
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Each car's device ID, the car followed now, and whether it's pinned."""
        return {
            "vehicle_ids": self._options,
            "following": self._following,
            "chosen": self._chosen,
        }

    async def async_select_option(self, option: str) -> None:
        """Follow this car from now on, or the car E.ON can smart charge."""
        if option == AUTOMATIC:
            await self.coordinator.async_follow_automatically()
            return
        vehicle_id = self._options.get(option)
        if vehicle_id is None:
            raise ServiceValidationError(f"No car called {option!r}; nothing changed")
        await self.coordinator.async_choose_vehicle(vehicle_id)


def _by_id(option: tuple[str, str]) -> str:
    return option[1]
