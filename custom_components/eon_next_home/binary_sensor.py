"""Binary sensor entities for E.ON Next EV Smart Charging."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import ATTRIBUTION, DOMAIN
from .coordinator import EonNextEVCoordinator
from .energy import EonNextData, EonNextTariffCoordinator
from .energy_entity import EonNextTariffEntity


@dataclass(frozen=True, kw_only=True)
class EonNextEVBinarySensorDescription(BinarySensorEntityDescription):
    """Binary sensor description with a value extractor callable."""

    value_fn: Callable[[dict[str, Any]], bool | None] = lambda _: None


BINARY_SENSOR_DESCRIPTIONS: tuple[EonNextEVBinarySensorDescription, ...] = (
    EonNextEVBinarySensorDescription(
        key="charger_connected",
        name="Charger Online",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        # True when the Ohme charger has an active OCPP connection to E.ON Next's servers
        value_fn=lambda d: (d.get("ocppConnection") or {}).get("isConnected"),
    ),
    EonNextEVBinarySensorDescription(
        key="smart_charging_scheduled",
        name="Smart Charging Scheduled",
        icon="mdi:calendar-clock",
        # True when there are upcoming planned dispatch windows
        value_fn=lambda d: bool(d.get("plannedDispatches")),
    ),
    EonNextEVBinarySensorDescription(
        key="device_live",
        name="Smart Charge Device Active",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        # True when Kraken reports the device as Live
        value_fn=lambda d: (
            (d.get("registeredKrakenflexDevice") or {}).get("status", "").upper() == "LIVE"
        ),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up E.ON Next EV and energy binary sensor entities."""
    data: EonNextData = hass.data[DOMAIN][entry.entry_id]
    entities: list[BinarySensorEntity] = [
        EonNextEVBinarySensor(data.ev, description)
        for description in BINARY_SENSOR_DESCRIPTIONS
    ]
    entities.append(EonNextSlotActiveBinarySensor(data.ev))
    electricity = (data.tariffs.data or {}).get("electricity")
    if electricity and electricity.is_time_of_use:
        entities.append(EonNextOffPeakBinarySensor(data.tariffs))
    async_add_entities(entities)


class EonNextEVBinarySensor(CoordinatorEntity[EonNextEVCoordinator], BinarySensorEntity):
    """A binary sensor backed by coordinator data."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    entity_description: EonNextEVBinarySensorDescription

    def __init__(
        self,
        coordinator: EonNextEVCoordinator,
        description: EonNextEVBinarySensorDescription,
    ) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.account_number}_{description.key}"
        self._attr_device_info = coordinator.device_info

    @property
    def is_on(self) -> bool | None:
        """Return True if the condition is active."""
        if not self.coordinator.data:
            return None
        try:
            return self.entity_description.value_fn(self.coordinator.data)
        except (KeyError, TypeError):
            return None


class EonNextSlotActiveBinarySensor(CoordinatorEntity[EonNextEVCoordinator], BinarySensorEntity):
    """On only while 'now' is inside one of E.ON's planned dispatch slots.

    The coordinator polls every few minutes, so this also schedules a refresh at
    each slot boundary so it switches on time.
    """

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_icon = "mdi:flash-clock"
    _attr_name = "Smart Charge Slot Active"

    def __init__(self, coordinator: EonNextEVCoordinator) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.account_number}_slot_active"
        self._attr_device_info = coordinator.device_info
        self._unsub_boundary: CALLBACK_TYPE | None = None

    def _slots(self) -> list[tuple[Any, Any]]:
        slots = []
        for d in (self.coordinator.data or {}).get("plannedDispatches") or []:
            start = dt_util.parse_datetime(d.get("start") or "")
            end = dt_util.parse_datetime(d.get("end") or "")
            if start and end:
                slots.append((start, end))
        return sorted(slots)

    @property
    def is_on(self) -> bool | None:
        """Return True if now is inside a planned slot."""
        if not self.coordinator.data:
            return None
        now = dt_util.utcnow()
        return any(start <= now < end for start, end in self._slots())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The current slot's end and the next slot's start."""
        now = dt_util.utcnow()
        slots = self._slots()
        current = next(((s, e) for s, e in slots if s <= now < e), None)
        upcoming = next((s for s, _ in slots if s > now), None)
        return {
            "current_slot_end": current[1].isoformat() if current else None,
            "next_slot_start": upcoming.isoformat() if upcoming else None,
        }

    def _schedule_next_boundary(self) -> None:
        if self._unsub_boundary:
            self._unsub_boundary()
            self._unsub_boundary = None
        now = dt_util.utcnow()
        times = [t for pair in self._slots() for t in pair if t > now]
        if times and self.hass:
            self._unsub_boundary = async_track_point_in_utc_time(self.hass, self._boundary_hit, min(times))

    @callback
    def _boundary_hit(self, _now: Any) -> None:
        self._unsub_boundary = None
        self.async_write_ha_state()
        self._schedule_next_boundary()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._schedule_next_boundary()
        super()._handle_coordinator_update()

    async def async_added_to_hass(self) -> None:
        """Schedule the first boundary once added."""
        await super().async_added_to_hass()
        self._schedule_next_boundary()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel any pending boundary callback."""
        if self._unsub_boundary:
            self._unsub_boundary()
            self._unsub_boundary = None
        await super().async_will_remove_from_hass()


class EonNextOffPeakBinarySensor(EonNextTariffEntity, BinarySensorEntity):
    """On while the electricity rate is the tariff's cheapest (e.g. Next Drive 00:00–06:00)."""

    _attr_icon = "mdi:clock-time-twelve-outline"

    def __init__(self, coordinator: EonNextTariffCoordinator) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator, "electricity", "off_peak")
        self._attr_name = "Electricity Off-Peak"

    @property
    def is_on(self) -> bool | None:
        """Return True during the cheapest rate window."""
        tariff = self.tariff
        if not tariff or tariff.off_peak_rate is None:
            return None
        rate = tariff.rate_at(dt_util.utcnow())
        return None if rate is None else rate <= tariff.off_peak_rate
