"""Sensor entities for E.ON Next EV Smart Charging."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfPower
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .account import EonNextAccountCoordinator
from .const import ATTRIBUTION, DISPATCH_TYPE_SOURCES
from .coordinator import EonNextEVCoordinator, _ev_device, _reading, fleet_cars
from .energy import (
    CURRENCY,
    DayTotal,
    EonNextConfigEntry,
    EonNextConsumptionCoordinator,
    EonNextData,
    EonNextTariffCoordinator,
    FuelTariff,
    offer,
)
from .energy_entity import EonNextCheapRateEntity, EonNextTariffEntity
from .fleet import async_setup_fleet, car_label, fleet_device_info
from .history import EonNextChargingHistoryCoordinator
from .meter_info import EonNextMeterEntity, EonNextMeterInfoCoordinator, meter_fuels

# The coordinators fetch the data, so entity updates need no limit
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class EonNextEVSensorDescription(SensorEntityDescription):
    """Sensor description with a value extractor callable."""

    value_fn: Callable[[dict[str, Any]], Any] = lambda _: None
    attrs_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None


def _dispatches(data: dict) -> list[dict]:
    return data.get("plannedDispatches") or []


def _slot_kwh(delta: Any) -> float | None:
    """kWh for one slot, or None if the value is missing or not numeric."""
    try:
        return round(abs(float(delta)), 2)
    except (TypeError, ValueError):
        return None


def _dispatch_attrs(data: dict) -> dict[str, Any]:
    """Every planned dispatch slot, not just the first start and last end."""
    slots = [
        {
            "start": d.get("start"),
            "end": d.get("end"),
            "energy_kwh": _slot_kwh(d.get("delta")),
            "source": (d.get("meta") or {}).get("source"),
        }
        for d in _dispatches(data)
    ]
    return {"slot_count": len(slots), "slots": slots}


def _flex(data: dict) -> dict:
    return data.get("registeredKrakenflexDevice") or {}


def _device_state(data: dict) -> str | None:
    """Kraken's SmartFlexDeviceState for the EV, lower-cased (e.g. smart_control_capable)."""
    state = (_ev_device(data).get("status") or {}).get("currentState")
    return state.lower() if isinstance(state, str) and state else None


def _device_state_attrs(data: dict) -> dict[str, Any]:
    return {"suspended": (_ev_device(data).get("status") or {}).get("isSuspended")}


def _ev_status(data: dict) -> dict:
    return _ev_device(data).get("status") or {}


def _reading_at(data: dict) -> str | None:
    """When the car's charge was read: E.ON's figure can be hours old."""
    return (_ev_status(data).get("stateOfCharge") or {}).get("timestamp")


SENSOR_DESCRIPTIONS: tuple[EonNextEVSensorDescription, ...] = (
    # ── Live status ──────────────────────────────────────────────────────────
    EonNextEVSensorDescription(
        key="smart_charge_status",
        name="Smart Charge Status",
        icon="mdi:ev-station",
        value_fn=lambda d: _flex(d).get("status"),
    ),
    EonNextEVSensorDescription(
        # What E.ON's app shows: e.g. smart_control_capable (plugged in, nothing
        # scheduled), smart_control_in_progress, smart_control_not_available
        # (away or unplugged), lost_connection. Unknown if E.ON doesn't report it.
        key="smart_charge_state",
        name="Smart Charge State",
        icon="mdi:ev-plug-type2",
        value_fn=_device_state,
        attrs_fn=_device_state_attrs,
    ),
    EonNextEVSensorDescription(
        key="vehicle_name",
        name="Vehicle",
        icon="mdi:car-electric",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: _ev_device(d).get("name"),
        attrs_fn=lambda d: {"vehicle_id": _ev_device(d).get("id")},
    ),
    # ── Car battery ───────────────────────────────────────────────────────────
    EonNextEVSensorDescription(
        key="battery_level",
        name="Battery Level",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda d: _reading(_ev_status(d).get("stateOfCharge")),
        attrs_fn=lambda d: {"reading_at": _reading_at(d)},
    ),
    EonNextEVSensorDescription(
        key="battery_level_read_at",
        name="Battery Level Read At",
        icon="mdi:battery-clock-outline",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: datetime.fromisoformat(_reading_at(d)),
    ),
    # ── Next planned dispatch ─────────────────────────────────────────────────
    EonNextEVSensorDescription(
        key="next_dispatch_start",
        name="Smart Charge Window Start",
        icon="mdi:clock-start",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda d: (
            datetime.fromisoformat(disp[0]["start"])
            if (disp := _dispatches(d))
            else None
        ),
        attrs_fn=_dispatch_attrs,
    ),
    EonNextEVSensorDescription(
        key="next_dispatch_end",
        name="Smart Charge Window End",
        icon="mdi:clock-end",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda d: (
            datetime.fromisoformat(disp[-1]["end"])
            if (disp := _dispatches(d))
            else None
        ),
    ),
    EonNextEVSensorDescription(
        key="next_dispatch_kwh",
        name="Smart Charge Energy",
        icon="mdi:battery-charging",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda d: (
            round(sum(abs(float(x["delta"])) for x in disp if x.get("delta")), 2)
            if (disp := _dispatches(d))
            else None
        ),
    ),
    # ── Hardware info (diagnostic) ────────────────────────────────────────────
    EonNextEVSensorDescription(
        key="battery_capacity",
        name="Battery Capacity",
        icon="mdi:battery",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: (
            float(v) if (v := _flex(d).get("vehicleBatterySizeInKwh")) else None
        ),
    ),
    EonNextEVSensorDescription(
        key="charger_power",
        name="Charger Max Power",
        icon="mdi:lightning-bolt",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: (
            float(v) if (v := _flex(d).get("chargePointPowerInKw")) else None
        ),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EonNextConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up E.ON Next EV and energy sensor entities."""
    data: EonNextData = entry.runtime_data
    entities: list[SensorEntity] = []
    if data.ev.has_ev:
        entities += [
            EonNextEVSensor(data.ev, description) for description in SENSOR_DESCRIPTIONS
        ]
    if data.history is not None:
        entities += [
            EonNextLastSessionSensor(data.history, data.ev),
            EonNextCharged24hSensor(data.history, data.ev),
        ]
    for fuel in data.consumption.fuels:
        entities += [
            EonNextRateSensor(data.tariffs, fuel),
            EonNextStandingChargeSensor(data.tariffs, fuel),
            EonNextTariffEndsSensor(data.tariffs, fuel),
            EonNextDataUpToSensor(data.consumption, fuel),
            EonNextPreviousDayConsumptionSensor(data.consumption, fuel),
            EonNextPreviousDayCostSensor(data.consumption, fuel),
        ]
    if data.account is not None:
        entities += [
            EonNextAccountSensor(data.account, data.tariffs.device_info, description)
            for description in ACCOUNT_SENSOR_DESCRIPTIONS
        ]
    electricity = (data.tariffs.data or {}).get("electricity")
    if electricity and electricity.off_peak_rate is not None:
        # Only with a cheaper rate to fall back on, like Cheap Rate
        entities.append(EonNextEffectiveRateSensor(data.tariffs, data.ev))
    if electricity and data.ev.has_ev:
        entities.append(EonNextPlannedCostSensor(data.tariffs, data.ev))
    if data.meter_info is not None:
        fuels = meter_fuels(data.meter_info, data.consumption.fuels)
        for fuel in fuels:
            entities += [
                EonNextMeterStatusSensor(data.meter_info, fuel),
                EonNextMeterPointSensor(data.meter_info, fuel),
            ]
        if "electricity" in fuels:
            entities.append(EonNextReadingFrequencySensor(data.meter_info))
    async_add_entities(offer(data, entities))
    if data.ev.has_ev:
        # Each car's own device (accounts with two or more cars)
        async_setup_fleet(
            entry,
            async_add_entities,
            lambda car, cars: _per_car_sensors(data, car, cars),
            lambda: [EonNextChargingNowSensor(data.ev)],
        )


def _per_car_sensors(
    data: EonNextData, car: dict[str, Any], cars: list[dict[str, Any]]
) -> list[SensorEntity]:
    sensors: list[SensorEntity] = [
        EonNextFleetSensor(data.ev, car, cars, key) for key in FLEET_SENSOR_KEYS
    ]
    if data.history is not None:
        sensors.append(EonNextFleetSessionSensor(data.history, data.ev, car, cars))
    return sensors


class EonNextEVSensor(CoordinatorEntity[EonNextEVCoordinator], SensorEntity):
    """A sensor that reads its value from the coordinator data."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    entity_description: EonNextEVSensorDescription

    def __init__(
        self,
        coordinator: EonNextEVCoordinator,
        description: EonNextEVSensorDescription,
    ) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.account_number}_{description.key}"
        self._attr_device_info = coordinator.device_info

    @property
    def native_value(self) -> Any:
        """Return the current sensor value."""
        if not self.coordinator.data:
            return None
        try:
            return self.entity_description.value_fn(self.coordinator.data)
        except (KeyError, TypeError, ValueError):
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Extra attributes (the full slot list on the window-start sensor)."""
        fn = self.entity_description.attrs_fn
        if fn is None or not self.coordinator.data:
            return None
        try:
            return fn(self.coordinator.data)
        except (KeyError, TypeError, ValueError):
            return None


# ── Energy ─────────────────────────────────────────────────────────────────────


class EonNextRateSensor(EonNextTariffEntity, SensorEntity):
    """The unit rate that applies right now, in GBP/kWh."""

    _attr_icon = "mdi:currency-gbp"
    _attr_native_unit_of_measurement = f"{CURRENCY}/{UnitOfEnergy.KILO_WATT_HOUR}"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 4

    def __init__(self, coordinator: EonNextTariffCoordinator, fuel: str) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, fuel, "current_rate")
        self._attr_name = "Current Rate"

    @property
    def native_value(self) -> float | None:
        """Return the rate for the current time."""
        return self.tariff.rate_at(dt_util.utcnow()) if self.tariff else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Tariff details and the upcoming time-of-use windows."""
        tariff = self.tariff
        if not tariff:
            return None
        now = dt_util.utcnow()
        attrs: dict[str, Any] = {
            "tariff_name": tariff.display_name,
            "tariff_code": tariff.tariff_code,
            "product_code": tariff.product_code,
        }
        if tariff.windows:
            current = tariff.window_at(now)
            later = [
                w
                for w in tariff.upcoming(now)
                if w.start >= (current.end if current else now)
            ]
            attrs.update(
                {
                    "current_rate_ends": current.end.isoformat() if current else None,
                    "next_rate": later[0].rate if later else None,
                    "off_peak_rate": tariff.off_peak_rate,
                    "rates": [
                        {
                            "start": w.start.isoformat(),
                            "end": w.end.isoformat(),
                            "rate": w.rate,
                        }
                        for w in tariff.upcoming(now)
                    ],
                }
            )
        return attrs


class EonNextStandingChargeSensor(EonNextTariffEntity, SensorEntity):
    """The daily standing charge, in GBP/day."""

    _attr_icon = "mdi:cash-clock"
    _attr_native_unit_of_measurement = f"{CURRENCY}/day"
    _attr_suggested_display_precision = 4

    def __init__(self, coordinator: EonNextTariffCoordinator, fuel: str) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, fuel, "standing_charge")
        self._attr_name = "Standing Charge"

    @property
    def native_value(self) -> float | None:
        """Return the standing charge."""
        return self.tariff.standing_charge if self.tariff else None


class EonNextTariffEndsSensor(EonNextTariffEntity, SensorEntity):
    """When the fuel's tariff agreement ends (unknown for an open-ended tariff).

    Attribute renewed: E.ON already holds a follow-on agreement.
    """

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:calendar-end"

    def __init__(self, coordinator: EonNextTariffCoordinator, fuel: str) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, fuel, "tariff_ends")
        self._attr_name = "Tariff Ends"

    @property
    def native_value(self) -> datetime | None:
        """Return when the agreement ends."""
        return self.tariff.ends if self.tariff else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The tariff's name, its last day, and whether a follow-on agreement exists."""
        tariff = self.tariff
        last_day = tariff.last_day if tariff else None
        return {
            "tariff": tariff.display_name if tariff else None,
            "last_day": last_day.isoformat() if last_day else None,
            "renewed": tariff.renewed if tariff else None,
        }


class EonNextDataUpToSensor(
    CoordinatorEntity[EonNextConsumptionCoordinator], SensorEntity
):
    """The end of the latest half-hour E.ON Next has supplied a reading for."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:meter-electric"

    def __init__(self, coordinator: EonNextConsumptionCoordinator, fuel: str) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator)
        self.fuel = fuel
        self._attr_name = "Readings Up To"
        self._attr_unique_id = f"{coordinator.account_number}_{fuel}_readings_up_to"
        self._attr_device_info = coordinator.meter_device_info(fuel)
        if fuel == "gas":
            self._attr_icon = "mdi:meter-gas"

    @property
    def native_value(self) -> datetime | None:
        """Return when the latest reading ends."""
        return (self.coordinator.data or {}).get(self.fuel)


class EonNextMeterStatusSensor(EonNextMeterEntity, SensorEntity):
    """The smart meter's commissioning status, e.g. commissioned."""

    _attr_name = "Status"

    def __init__(self, coordinator: EonNextMeterInfoCoordinator, fuel: str) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, fuel, "status")
        self._attr_icon = "mdi:meter-gas" if fuel == "gas" else "mdi:meter-electric"

    @property
    def native_value(self) -> str | None:
        """Return the status, lower-cased, or None for a meter that isn't smart."""
        device = self.meter.device if self.meter else None
        return device.status.lower() if device and device.status else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Payment mode and, on the electricity meter, the home area network's devices."""
        meter = self.meter
        if meter is None:
            return None
        attrs: dict[str, Any] = {
            "smets_version": meter.smets,
            "payment_mode": meter.payment_mode.lower() if meter.payment_mode else None,
        }
        if self.fuel == "electricity" and self.coordinator.data:
            attrs["network_devices"] = [
                {
                    "type": d.type,
                    "status": d.status.lower() if d.status else None,
                    "manufacturer": d.manufacturer,
                    "model": d.model,
                    "firmware": d.firmware,
                }
                for d in self.coordinator.data.network
            ]
        return attrs


class EonNextMeterPointSensor(EonNextMeterEntity, SensorEntity):
    """The MPAN or MPRN, which identifies the supply."""

    _attr_icon = "mdi:identifier"

    def __init__(self, coordinator: EonNextMeterInfoCoordinator, fuel: str) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, fuel, "point")
        self._attr_name = "MPRN" if fuel == "gas" else "MPAN"

    @property
    def native_value(self) -> str | None:
        """Return the meter point number."""
        return self.meter.mpxn if self.meter else None


class EonNextReadingFrequencySensor(EonNextMeterEntity, SensorEntity):
    """How often E.ON Next collects smart meter data, e.g. half_hourly.

    An account setting, shown on the electricity meter.
    """

    _attr_icon = "mdi:timer-cog-outline"
    _attr_name = "Data Frequency"

    def __init__(self, coordinator: EonNextMeterInfoCoordinator) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, "electricity", "data_frequency")

    @property
    def native_value(self) -> str | None:
        """Return the frequency, lower-cased."""
        frequency = (
            self.coordinator.data.reading_frequency if self.coordinator.data else None
        )
        return frequency.lower() if frequency else None


class _EonNextPreviousDaySensor(
    CoordinatorEntity[EonNextConsumptionCoordinator], RestoreSensor
):
    """Base for a total over the latest whole day E.ON Next has readings for.

    Readings arrive 1-2 days late, so this is usually yesterday or the day
    before: the `date` attribute says which. The import runs in the
    background after a restart, so until it finishes the sensor shows the
    value and day it had before.
    """

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _restored_attrs = ("date", "start", "end")

    def __init__(
        self, coordinator: EonNextConsumptionCoordinator, fuel: str, kind: str
    ) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator)
        self.fuel = fuel
        self._attr_name = f"Previous Day {kind.capitalize()}"
        self._attr_unique_id = (
            f"{coordinator.account_number}_{fuel}_previous_day_{kind}"
        )
        self._attr_device_info = coordinator.meter_device_info(fuel)
        self._restored_value: float | None = None
        self._restored: dict[str, Any] | None = None

    async def async_added_to_hass(self) -> None:
        """Bring back the last value until the first import since starting finishes."""
        await super().async_added_to_hass()
        state = await self.async_get_last_state()
        data = await self.async_get_last_sensor_data()
        if state is None or data is None or "date" not in state.attributes:
            return
        self._restored_value = data.native_value
        self._restored = {k: state.attributes.get(k) for k in self._restored_attrs}

    @property
    def day(self) -> DayTotal | None:
        """The latest whole day of readings for this fuel."""
        return self.coordinator.previous_day.get(self.fuel)

    @property
    def native_value(self) -> float | None:
        """Return the day's total, or the restored one until there is one."""
        day = self.day
        return self._restored_value if day is None else self._value(day)

    def _value(self, day: DayTotal) -> float | None:
        raise NotImplementedError

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Which day the total is for."""
        day = self.day
        if day is None:
            return self._restored
        return {
            "date": day.day.isoformat(),
            "start": day.start.isoformat(),
            "end": day.end.isoformat(),
        }


class EonNextPreviousDayConsumptionSensor(_EonNextPreviousDaySensor):
    """kWh used on the latest whole day of readings."""

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: EonNextConsumptionCoordinator, fuel: str) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, fuel, "consumption")
        self._attr_icon = "mdi:meter-gas" if fuel == "gas" else "mdi:meter-electric"

    def _value(self, day: DayTotal) -> float | None:
        """Return the day's consumption."""
        return round(day.kwh, 3)


class EonNextPreviousDayCostSensor(_EonNextPreviousDaySensor):
    """What E.ON Next charged for the latest whole day, excluding the standing charge."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_icon = "mdi:cash"
    _attr_native_unit_of_measurement = CURRENCY
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: EonNextConsumptionCoordinator, fuel: str) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, fuel, "cost")

    def _value(self, day: DayTotal) -> float | None:
        """Return the day's cost, or None if E.ON Next didn't cost every half-hour."""
        return None if day.cost is None else round(day.cost, 4)


class _EonNextHistorySensor(
    CoordinatorEntity[EonNextChargingHistoryCoordinator], SensorEntity
):
    """Base for sensors fed by the charging history coordinator (EV device)."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2
    _key = ""

    def __init__(
        self,
        coordinator: EonNextChargingHistoryCoordinator,
        ev: EonNextEVCoordinator,
    ) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{ev.account_number}_{self._key}"
        self._attr_device_info = ev.device_info


class EonNextLastSessionSensor(_EonNextHistorySensor):
    """Energy added in the most recent finished charging session.

    E.ON only lists a session once it has ended, and records brief connections
    that added nothing (plugging in, a test start) as sessions too. Those would
    hide the real last charge, so the state is the latest session that added
    energy; every session is still in recent_sessions.
    """

    _attr_name = "Last Charging Session"
    _attr_icon = "mdi:ev-station"
    _key = "last_charging_session"
    # Up to ten sessions: useful to look at, not worth a copy per state change
    _unrecorded_attributes = frozenset({"recent_sessions"})

    def _sessions(self) -> list[dict[str, Any]]:
        return (self.coordinator.data or {}).get("sessions") or []

    def _latest(self) -> dict[str, Any]:
        sessions = self._sessions()
        return next(
            (s for s in sessions if s.get("energy_kwh")),
            sessions[0] if sessions else {},
        )

    @property
    def native_value(self) -> float | None:
        """Return the kWh added in the latest session that added any."""
        return self._latest().get("energy_kwh")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Start, end and state-of-charge figures, plus the recent sessions."""
        sessions = self._sessions()
        latest = self._latest()
        return {
            "start": latest.get("start"),
            "end": latest.get("end"),
            "soc_change": latest.get("soc_change"),
            "soc_final": latest.get("soc_final"),
            "recent_sessions": sessions,
        }


class EonNextCharged24hSensor(_EonNextHistorySensor):
    """Energy E.ON delivered in completed smart-charge slots over the last 24 h."""

    _attr_name = "Charged Last 24 Hours"
    _attr_icon = "mdi:battery-clock"
    _key = "charged_last_24h"
    _unrecorded_attributes = frozenset({"slots"})

    @property
    def native_value(self) -> float | None:
        """Return the kWh delivered in completed slots in the last 24 hours."""
        completed = (self.coordinator.data or {}).get("completed")
        return completed.get("total_kwh") if completed else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Every completed slot, with where the car was (at_home / away)."""
        completed = (self.coordinator.data or {}).get("completed") or {}
        return {"slots": completed.get("slots") or []}


class EonNextEffectiveRateSensor(EonNextCheapRateEntity, SensorEntity):
    """The electricity rate the whole home is actually paying right now.

    The same as the electricity Current Rate, except while one of E.ON's
    smart-charging slots is running: then it's the off-peak rate, which E.ON
    charges for the whole home on Next Drive Smart. Use it to price usage.
    """

    _attr_icon = "mdi:currency-gbp"
    _attr_native_unit_of_measurement = f"{CURRENCY}/{UnitOfEnergy.KILO_WATT_HOUR}"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 4

    def __init__(
        self, coordinator: EonNextTariffCoordinator, ev: EonNextEVCoordinator
    ) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, ev, "effective_rate")
        self._attr_name = "Effective Rate"

    @property
    def native_value(self) -> float | None:
        """Return the rate being charged now."""
        tariff = self.tariff
        if not tariff:
            return None
        if self.cheap_reason() == "smart_charge_slot":
            return tariff.off_peak_rate
        return tariff.rate_at(dt_util.utcnow())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Why the rate is what it is: "off_peak", "smart_charge_slot" or None."""
        return {"reason": self.cheap_reason()}


# ── Account ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, kw_only=True)
class EonNextAccountSensorDescription(SensorEntityDescription):
    """An account figure in pounds, read from the account coordinator's data."""

    device_class: SensorDeviceClass | None = SensorDeviceClass.MONETARY
    native_unit_of_measurement: str | None = CURRENCY
    suggested_display_precision: int | None = 2
    attr_keys: tuple[str, ...] = ()


ACCOUNT_SENSOR_DESCRIPTIONS: tuple[EonNextAccountSensorDescription, ...] = (
    EonNextAccountSensorDescription(
        key="balance",
        name="Account Balance",
        icon="mdi:scale-balance",
    ),
    EonNextAccountSensorDescription(
        key="projected_balance",
        name="Projected Balance",
        icon="mdi:chart-line",
    ),
    EonNextAccountSensorDescription(
        key="payment",
        name="Direct Debit",
        icon="mdi:bank-transfer-out",
        attr_keys=(
            "payment_frequency",
            "payment_every",
            "payment_day",
            "variable_payment",
            "payment_holiday",
            "suggested_payment",
        ),
    ),
)


class EonNextAccountSensor(CoordinatorEntity[EonNextAccountCoordinator], SensorEntity):
    """A balance or payment figure from the account, in pounds.

    Balances are positive in credit and negative in debit, as E.ON reports them.
    """

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    entity_description: EonNextAccountSensorDescription

    def __init__(
        self,
        coordinator: EonNextAccountCoordinator,
        device_info: Any,
        description: EonNextAccountSensorDescription,
    ) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.account_number}_{description.key}"
        self._attr_device_info = device_info

    @property
    def native_value(self) -> float | None:
        """Return the figure in pounds."""
        return (self.coordinator.data or {}).get(self.entity_description.key)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """The payment schedule's details, for the direct debit."""
        keys = self.entity_description.attr_keys
        if not keys:
            return None
        data = self.coordinator.data or {}
        return {key: data.get(key) for key in keys}


class EonNextPlannedCostSensor(EonNextCheapRateEntity, SensorEntity):
    """What E.ON's planned charging will cost, at the rates it will be billed at.

    Smart-charging slots are priced at the off-peak rate, which E.ON bills on
    Next Drive Smart while one runs (as Effective Rate does); other
    slots (boost, test) at the rate in force while they run. Only the car's
    charge is priced, not the rest of the home. Unknown if any slot can't be
    priced, rather than a total that leaves it out.
    """

    _attr_icon = "mdi:cash-clock"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = CURRENCY
    _attr_suggested_display_precision = 2

    def __init__(
        self, coordinator: EonNextTariffCoordinator, ev: EonNextEVCoordinator
    ) -> None:
        """Initialise the sensor."""
        super().__init__(coordinator, ev, "smart_charge_planned_cost")
        self._attr_name = "Smart Charge Planned Cost"
        # With the other Smart Charge sensors, on the car's device
        self._attr_device_info = ev.device_info

    @property
    def available(self) -> bool:
        """Unavailable while either the tariff or the plan can't be read."""
        return super().available and self._ev.last_update_success

    def _slots(self) -> list[dict[str, Any]] | None:
        tariff = self.tariff
        if not tariff or self._ev.data is None:
            return None
        return [_priced(tariff, d) for d in _dispatches(self._ev.data)]

    @property
    def native_value(self) -> float | None:
        """The planned slots' total cost; 0 with nothing planned."""
        slots = self._slots()
        if slots is None or any(s["cost"] is None for s in slots):
            return None
        return round(sum(s["cost"] for s in slots), 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Each slot with the rate it's priced at and its cost."""
        return {"slots": self._slots() or []}


def _priced(tariff: FuelTariff, dispatch: dict[str, Any]) -> dict[str, Any]:
    """One planned slot with its rate (GBP/kWh) and cost (GBP), None if unknown."""
    source = (dispatch.get("meta") or {}).get("source")
    start = dt_util.parse_datetime(
        dispatch.get("start") or ""
    )  # pragma: no mutate: parse_datetime("") and ("XXXX") are both None
    end = dt_util.parse_datetime(
        dispatch.get("end") or ""
    )  # pragma: no mutate: parse_datetime("") and ("XXXX") are both None
    kwh = _slot_kwh(dispatch.get("delta"))
    rate = None
    if start and end and start.tzinfo and end.tzinfo:
        if (
            source == DISPATCH_TYPE_SOURCES["SMART"]
            and tariff.off_peak_rate is not None
        ):
            rate = tariff.off_peak_rate
        else:
            rate = _average_rate(tariff, start, end)
    return {
        "start": dispatch.get("start"),
        "end": dispatch.get("end"),
        "energy_kwh": kwh,
        "source": source,
        "rate": rate,
        "cost": round(kwh * rate, 2) if kwh is not None and rate is not None else None,
    }


def _average_rate(tariff: FuelTariff, start: datetime, end: datetime) -> float | None:
    """The rate from start to end, weighted by time if it changes part-way.

    Assumes the car charges at a steady rate through the slot. None if the
    rate isn't known for any part of it.
    """
    if end <= start:
        return tariff.rate_at(start)
    cuts = sorted(
        {
            start,
            end,
            *(t for w in tariff.windows for t in (w.start, w.end) if start < t < end),
        }  # pragma: no mutate: start and end are in the set anyway
    )
    total = 0.0
    for a, b in pairwise(cuts):
        rate = tariff.rate_at(a)
        if rate is None:
            return None
        total += rate * (b - a).total_seconds()
    # Rates are kept to 7 places, like the tariff's own
    return round(total / (end - start).total_seconds(), 7)


# ── Each car on the account (two or more cars) ──────────────────────────────────

FLEET_SENSOR_KEYS = ("smart_charge", "battery_level", "window_start", "window_end")
_FLEET_NAMES = {
    "smart_charge": "Smart Charge",
    "battery_level": "Battery Level",
    "window_start": "Smart Charge Window Start",
    "window_end": "Smart Charge Window End",
}


def _iso(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def _future_plan(car: dict[str, Any]) -> list[tuple[datetime, datetime, dict]]:
    """The car's planned slots that haven't ended yet, in time order."""
    now = dt_util.utcnow()
    slots = []
    for slot in car.get("plan") or []:
        start, end = _iso(slot.get("start")), _iso(slot.get("end"))
        if start and end and end > now:
            slots.append((start, end, slot))
    return sorted(slots, key=lambda x: x[0])


def _slot_active(car: dict[str, Any]) -> bool:
    now = dt_util.utcnow()
    return any(start <= now < end for start, end, _ in _future_plan(car))


def _find_car(coordinator: EonNextEVCoordinator, car_id: str) -> dict[str, Any] | None:
    return next((c for c in fleet_cars(coordinator.data) if c["id"] == car_id), None)


class EonNextFleetSensor(CoordinatorEntity[EonNextEVCoordinator], SensorEntity):
    """One car on the account (read-only), on its own device."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: EonNextEVCoordinator,
        car: dict[str, Any],
        cars: list[dict[str, Any]],
        key: str,
    ) -> None:
        super().__init__(coordinator)
        self._car_id = car["id"]
        self._key = key
        self._attr_name = _FLEET_NAMES[key]
        account = coordinator.account_number
        self._attr_unique_id = f"{account}_fleet_{self._car_id}_{key}"
        self._attr_device_info = fleet_device_info(account, car, cars)
        if key == "battery_level":
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_device_class = SensorDeviceClass.BATTERY
            self._attr_state_class = SensorStateClass.MEASUREMENT
            self._attr_suggested_display_precision = 0
        elif key in ("window_start", "window_end"):
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
            self._attr_icon = (
                "mdi:clock-start" if key == "window_start" else "mdi:clock-end"
            )
        else:
            self._attr_icon = "mdi:ev-plug-type2"

    def _car(self) -> dict[str, Any] | None:
        return _find_car(self.coordinator, self._car_id)

    @property
    def available(self) -> bool:
        return super().available and self._car() is not None

    @property
    def native_value(self) -> Any:
        car = self._car()
        if car is None:
            return None
        status = car.get("status") or {}
        if self._key == "smart_charge":
            state = status.get("currentState")
            return state.lower() if isinstance(state, str) and state else None
        if self._key == "battery_level":
            return _reading(status.get("stateOfCharge"))
        plan = _future_plan(car)
        if not plan:
            return None
        return plan[0][0] if self._key == "window_start" else plan[-1][1]

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        car = self._car()
        if car is None:
            return None
        status = car.get("status") or {}
        if self._key == "battery_level":
            return {"reading_at": (status.get("stateOfCharge") or {}).get("timestamp")}
        if self._key != "smart_charge":
            return None
        plan = _future_plan(car)
        limit = status.get("stateOfChargeLimit") or {}
        kwh = [_slot_kwh(s.get("energyAddedKwh")) for _, _, s in plan]
        return {
            "vehicle": car_label(car, fleet_cars(self.coordinator.data)),
            "vehicle_id": self._car_id,
            "followed_by_integration": self._car_id == self.coordinator.ev_device_id,
            "status": status.get("current"),
            "suspended": status.get("isSuspended"),
            "slot_active": _slot_active(car),
            "charge_limit": limit.get("upperSocLimit"),
            "battery_size_kwh": car.get("vehicleBatterySize"),
            "planned_kwh": round(sum(k or 0 for k in kwh), 2) if plan else None,
            "slots": [
                {
                    "start": s.get("start"),
                    "end": s.get("end"),
                    "type": s.get("type"),
                    "energy_kwh": k,
                }
                for (_, _, s), k in zip(plan, kwh, strict=True)
            ],
        }


class EonNextChargingNowSensor(CoordinatorEntity[EonNextEVCoordinator], SensorEntity):
    """The car with an E.ON slot running now, or "none" (read-only).

    Changes at the moment a slot starts or ends, not at the next poll.
    """

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_name = "Car Charging Now"
    _attr_icon = "mdi:car-electric"

    def __init__(self, coordinator: EonNextEVCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.account_number}_fleet_charging_now"
        self._attr_device_info = coordinator.device_info
        self._unsub_boundary: CALLBACK_TYPE | None = None

    def _fleet(self) -> list[dict[str, Any]]:
        return fleet_cars(self.coordinator.data)

    @property
    def native_value(self) -> str | None:
        fleet = self._fleet()
        if not fleet:
            return None
        active = [c for c in fleet if _slot_active(c)]
        return car_label(active[0], fleet) if active else "none"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        fleet = self._fleet()
        managed = [
            c
            for c in fleet
            if (c.get("status") or {}).get("currentState")
            in ("SMART_CONTROL_IN_PROGRESS", "BOOSTING")
        ]
        return {
            # The car E.ON is smart-charging, slot running or not
            "managed_by_eon": car_label(managed[0], fleet) if managed else None,
            "cars": {
                car_label(c, fleet): {
                    "state": ((c.get("status") or {}).get("currentState") or "").lower()
                    or None,
                    "slot_active": _slot_active(c),
                    "next_start": (
                        p[0][0].isoformat() if (p := _future_plan(c)) else None
                    ),
                    "next_end": (p[-1][1].isoformat() if p else None),
                }
                for c in fleet
            },
        }

    def _schedule_next_boundary(self) -> None:
        if self._unsub_boundary:
            self._unsub_boundary()
            self._unsub_boundary = None
        now = dt_util.utcnow()
        times = [
            t
            for c in self._fleet()
            for start, end, _ in _future_plan(c)
            for t in (start, end)
            if t > now
        ]
        if times:
            self._unsub_boundary = async_track_point_in_utc_time(
                self.hass, self._boundary_hit, min(times)
            )

    @callback
    def _boundary_hit(self, _now: Any) -> None:
        self._unsub_boundary = None
        self.async_write_ha_state()
        self._schedule_next_boundary()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._schedule_next_boundary()

    @callback
    def _handle_coordinator_update(self) -> None:
        super()._handle_coordinator_update()
        self._schedule_next_boundary()

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_boundary:
            self._unsub_boundary()
            self._unsub_boundary = None
        await super().async_will_remove_from_hass()


class EonNextFleetSessionSensor(
    CoordinatorEntity[EonNextChargingHistoryCoordinator], SensorEntity
):
    """One car's latest E.ON charging session."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_name = "Last Charging Session"
    _attr_icon = "mdi:ev-station"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2
    _unrecorded_attributes = frozenset({"recent_sessions"})

    def __init__(
        self,
        coordinator: EonNextChargingHistoryCoordinator,
        ev: EonNextEVCoordinator,
        car: dict[str, Any],
        cars: list[dict[str, Any]],
    ) -> None:
        super().__init__(coordinator)
        self._car_id = car["id"]
        self._attr_unique_id = f"{ev.account_number}_fleet_{self._car_id}_last_session"
        self._attr_device_info = fleet_device_info(ev.account_number, car, cars)

    def _sessions(self) -> list[dict[str, Any]]:
        cars = (self.coordinator.data or {}).get("fleet_sessions") or []
        return next(
            (c.get("sessions") or [] for c in cars if c.get("id") == self._car_id),
            [],
        )

    def _latest(self) -> dict[str, Any]:
        sessions = self._sessions()
        return next(
            (x for x in sessions if x.get("energy_kwh")),
            sessions[0] if sessions else {},
        )

    @property
    def native_value(self) -> float | None:
        return self._latest().get("energy_kwh")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        latest = self._latest()
        return {
            "start": latest.get("start"),
            "end": latest.get("end"),
            "soc_change": latest.get("soc_change"),
            "soc_final": latest.get("soc_final"),
            "recent_sessions": self._sessions(),
        }
