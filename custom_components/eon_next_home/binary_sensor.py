"""Binary sensor entities for E.ON Next EV Smart Charging."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .account import EonNextAccountCoordinator
from .const import (
    ATTRIBUTION,
    NO_PLAN_GRACE_MINUTES,
    READINGS_STALE_HOURS,
    SMART_CONTROL_READY_STATES,
)
from .coordinator import (
    EonNextEVCoordinator,
    _ev_device,
    _reading,
    vehicle_link_problem,
)
from .energy import (
    EonNextConfigEntry,
    EonNextConsumptionCoordinator,
    EonNextData,
    EonNextTariffCoordinator,
    offer,
)
from .energy_entity import EonNextCheapRateEntity, EonNextTariffEntity, smart_slots
from .meter_info import EonNextMeterEntity, EonNextMeterInfoCoordinator, meter_fuels

# The coordinators fetch the data, so entity updates need no limit
PARALLEL_UPDATES = 0


def _smart_control_ready(data: dict[str, Any]) -> bool | None:
    """True when Kraken can smart-charge the EV now (at home, plugged in, controllable).

    None (unknown) when E.ON doesn't report a state, so automations can tell
    "not ready" apart from "no information".
    """
    device = _ev_device(data)
    state = (device.get("status") or {}).get("currentState")
    if not isinstance(state, str) or not state:
        return None
    return state.upper() in SMART_CONTROL_READY_STATES


def _schedule_after(
    moment: datetime, data: dict[str, Any] | None
) -> tuple[datetime, Any] | None:
    """The first (ready-by time, target charge) after `moment`.

    The ready-by time is in Home Assistant's time zone. Each day of the week has
    its own ready-by time and target in E.ON's schedules, so the days from
    `moment` onwards are tried in turn. None if E.ON holds no times.
    """
    by_day: dict[str, tuple[time, Any]] = {}
    for s in (_ev_device(data).get("preferences") or {}).get("schedules") or []:
        parsed = dt_util.parse_time(
            (s or {}).get("time")
            or ""  # pragma: no mutate: parse_time("") and ("XXXX") are both None
        )
        if parsed and s.get("dayOfWeek"):
            by_day[s["dayOfWeek"]] = (parsed, s.get("max"))
    local = dt_util.as_local(moment)
    # 8 days already covers every weekday, including today's next week
    days = 8  # pragma: no mutate
    for offset in range(days):
        day = local.date() + timedelta(days=offset)
        found = by_day.get(day.strftime("%A").upper())
        if found is None:
            continue
        candidate = datetime.combine(day, found[0], tzinfo=local.tzinfo)
        if candidate > moment:
            return candidate, found[1]
    return None


def _ready_by_after(moment: datetime, data: dict[str, Any] | None) -> datetime | None:
    """The first ready-by time after `moment` (see _schedule_after)."""
    found = _schedule_after(moment, data)
    return found[0] if found else None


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
        key="smart_control_ready",
        name="Ready For Smart Charging",
        icon="mdi:ev-plug-type2",
        # On when E.ON sees the car at home, plugged in and controllable - the
        # opposite of the app's "unplugged" - whether or not a slot is planned yet
        value_fn=_smart_control_ready,
    ),
    EonNextEVBinarySensorDescription(
        key="device_live",
        name="Smart Charge Device Active",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        # True when Kraken reports the device as Live; off if it gives no status
        value_fn=lambda d: (
            ((d.get("registeredKrakenflexDevice") or {}).get("status") or "").upper()
            == "LIVE"
        ),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EonNextConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up E.ON Next EV and energy binary sensor entities."""
    data: EonNextData = entry.runtime_data
    entities: list[BinarySensorEntity] = []
    if data.ev.has_ev:
        entities += [
            EonNextEVBinarySensor(data.ev, description)
            for description in BINARY_SENSOR_DESCRIPTIONS
        ]
        entities.append(EonNextSlotActiveBinarySensor(data.ev))
        entities.append(EonNextPlanLateBinarySensor(data.ev))
        entities.append(EonNextNoPlanBinarySensor(data.ev))
        entities.append(EonNextVehicleLinkProblemBinarySensor(data.ev))
    electricity = (data.tariffs.data or {}).get("electricity")
    if electricity and electricity.off_peak_rate is not None:
        # Only with a cheaper rate to compare against: a time-of-use tariff
        # with a single rate would leave both unknown for good
        entities.append(EonNextOffPeakBinarySensor(data.tariffs))
        entities.append(EonNextCheapRateBinarySensor(data.tariffs, data.ev))
    if data.meter_info is not None and "electricity" in meter_fuels(
        data.meter_info, data.consumption.fuels
    ):
        entities.append(EonNextConsumerAccessDeviceBinarySensor(data.meter_info))
    entities += [
        EonNextReadingsStaleBinarySensor(data.consumption, fuel)
        for fuel in data.consumption.fuels
    ]
    if data.account is not None:
        entities += [
            EonNextAccountBinarySensor(data.account, data.tariffs.device_info, d)
            for d in ACCOUNT_BINARY_SENSOR_DESCRIPTIONS
        ]
    async_add_entities(offer(data, entities))


class EonNextEVBinarySensor(
    CoordinatorEntity[EonNextEVCoordinator], BinarySensorEntity
):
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


class EonNextVehicleLinkProblemBinarySensor(
    CoordinatorEntity[EonNextEVCoordinator], BinarySensorEntity
):
    """On when E.ON reports a problem with its link to the car (alerts, lost
    connection or failed authorisation), so a broken link shows up before a
    night with no charging."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_name = "Vehicle Link Problem"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EonNextEVCoordinator) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.account_number}_vehicle_link_problem"
        self._attr_device_info = coordinator.device_info

    def _ev(self) -> dict[str, Any]:
        return _ev_device(self.coordinator.data)

    @property
    def is_on(self) -> bool | None:
        """Return True if E.ON reports a problem with the vehicle link."""
        ev = self._ev()
        if not ev:
            return None
        return vehicle_link_problem(ev) is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """E.ON's alert messages and whether the car can be re-authorised."""
        ev = self._ev()
        return {
            "details": vehicle_link_problem(ev),
            "alerts": [
                {"message": a.get("message"), "published_at": a.get("publishedAt")}
                for a in (ev.get("alerts") or [])
                if a
            ],
            "reauthentication_supported": (ev.get("reAuthenticationState") or {}).get(
                "isEligible"
            ),
        }


class EonNextSlotActiveBinarySensor(
    CoordinatorEntity[EonNextEVCoordinator], BinarySensorEntity
):
    """On only while 'now' is inside one of E.ON's planned dispatch slots.

    The coordinator polls every few minutes, so this also schedules a refresh at
    each slot boundary so it switches on time.
    """

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_icon = "mdi:battery-clock"
    _attr_name = "Smart Charge Slot Active"

    def __init__(self, coordinator: EonNextEVCoordinator) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.account_number}_slot_active"
        self._attr_device_info = coordinator.device_info
        self._unsub_boundary: CALLBACK_TYPE | None = None

    def _slots(self) -> list[tuple[datetime, datetime]]:
        # Every planned slot, boost included: the car is charging either way
        return smart_slots(
            self.coordinator.data, smart_only=False
        )  # pragma: no mutate: None and False are both falsy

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
            self._unsub_boundary = async_track_point_in_utc_time(
                self.hass, self._boundary_hit, min(times)
            )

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


class EonNextPlanLateBinarySensor(
    CoordinatorEntity[EonNextEVCoordinator], BinarySensorEntity
):
    """On when E.ON's planned charging finishes after the car's ready-by time.

    The deadline is the first ready-by time after the plan's first slot starts
    (each day of the week can have its own), so a plan from 21:30 to 07:00
    against a 04:00 ready-by time is late, and so is what's left of it at 02:00.
    Off when nothing is planned; unknown when E.ON holds no ready-by times.
    """

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_name = "Smart Charge Plan Late"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EonNextEVCoordinator) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.account_number}_plan_late"
        self._attr_device_info = coordinator.device_info

    def _plan(self) -> tuple[datetime | None, datetime | None]:
        """(when the plan finishes, the ready-by time it has to meet)."""
        slots = smart_slots(
            self.coordinator.data, smart_only=False
        )  # pragma: no mutate: None and False are both falsy
        if not slots:
            return None, None
        return max(end for _, end in slots), _ready_by_after(
            slots[0][0], self.coordinator.data
        )

    @property
    def is_on(self) -> bool | None:
        """Return True if the plan finishes after the ready-by time."""
        if not self.coordinator.data:
            return None
        plan_end, deadline = self._plan()
        if plan_end is None:
            return False
        if deadline is None:
            return None
        return plan_end > deadline

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """When the plan finishes, the ready-by time it's measured against, and how late it is."""
        plan_end, deadline = self._plan()
        late = (
            int((plan_end - deadline).total_seconds() // 60)
            if plan_end and deadline and plan_end > deadline
            else 0
        )
        return {
            "plan_end": plan_end.isoformat() if plan_end else None,
            "ready_by": deadline.isoformat() if deadline else None,
            "minutes_late": late,
        }


class EonNextNoPlanBinarySensor(
    CoordinatorEntity[EonNextEVCoordinator], BinarySensorEntity
):
    """On when the car is plugged in and below its target, but E.ON hasn't planned.

    E.ON reports SMART_CONTROL_CAPABLE for a car that is plugged in and ready
    for smart charging with nothing scheduled. That is fine for a car that is
    already at its target, so this only counts while the car's charge (as E.ON
    last heard it) is below the target for the next ready-by time - capped at
    the car's own charge limit, since E.ON can't charge past that - and only
    once it has lasted NO_PLAN_GRACE_MINUTES, as E.ON takes a few minutes to
    plan after the car is plugged in or the preferences change. Only a poll
    made once the grace period is up can turn it on, so it never judges on
    data from before E.ON had time to plan; when the grace period ends it asks
    for that poll rather than waiting for the next scheduled one. A poll that
    kept the last data through a rate limit (RidesOutBlips) brings nothing new,
    so it confirms nothing. Unknown when E.ON doesn't report the car's charge
    or holds no target.
    """

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_name = "Smart Charge No Plan"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EonNextEVCoordinator) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.account_number}_no_plan"
        self._attr_device_info = coordinator.device_info
        self._since: datetime | None = (
            None  # pragma: no mutate: None and "" are both falsy
        )
        # The last poll that still found the car waiting
        self._confirmed: datetime | None = (
            None  # pragma: no mutate: None and "" are both falsy
        )
        self._unsub_wake: CALLBACK_TYPE | None = None
        # The data last tracked: a ridden-out poll hands back this same object
        self._seen: dict[str, Any] | None = (
            None  # pragma: no mutate: no coordinator data is "" either
        )

    def _check(self) -> dict[str, Any]:
        """Whether the car is waiting for a plan, and what that's judged on."""
        data = self.coordinator.data
        status = _ev_device(data).get("status") or {}
        soc = _reading(status.get("stateOfCharge"))
        soc_at = (status.get("stateOfCharge") or {}).get("timestamp")
        limit = (status.get("stateOfChargeLimit") or {}).get("upperSocLimit")
        found = _schedule_after(dt_util.utcnow(), data)
        target = found[1] if found else None
        if target is not None and limit is not None:
            target = min(target, limit)
        state = str(
            status.get("currentState")
            or ""  # pragma: no mutate: "" and "XXXX" are both not capable
        )
        if state.upper() != "SMART_CONTROL_CAPABLE":
            waiting: bool | None = False
        elif smart_slots(
            data, smart_only=False
        ):  # pragma: no mutate: None and False are both falsy
            waiting = False
        elif soc is None or target is None:
            waiting = None
        else:
            waiting = soc < target
        return {
            "waiting": waiting,
            "soc": soc,
            "soc_at": soc_at,
            "target": target,
            "limit": limit,
        }

    def _track(self) -> None:
        """Note when the wait began, and wake when the grace period is up."""
        if self._unsub_wake:
            self._unsub_wake()
            self._unsub_wake = None
        fresh = self.coordinator.data is not self._seen
        self._seen = self.coordinator.data
        if not self._check()["waiting"]:
            self._since = self._confirmed = (
                None  # pragma: no mutate: None and "" are both falsy
            )
            return
        now = dt_util.utcnow()
        self._since = self._since or now
        if fresh:
            self._confirmed = now
        due = self._since + timedelta(minutes=NO_PLAN_GRACE_MINUTES)
        if due > now and self.hass:
            self._unsub_wake = async_track_point_in_utc_time(
                self.hass, self._grace_over, due
            )

    @callback
    def _grace_over(self, _now: datetime) -> None:
        """Grace period up: poll now, so the answer comes from fresh data."""
        self._unsub_wake = None
        self.hass.async_create_task(self.coordinator.async_request_refresh())

    async def async_added_to_hass(self) -> None:
        """Start watching."""
        await super().async_added_to_hass()
        self._track()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel a pending wake-up."""
        if self._unsub_wake:
            self._unsub_wake()
            self._unsub_wake = None
        await super().async_will_remove_from_hass()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._track()
        super()._handle_coordinator_update()

    @property
    def is_on(self) -> bool | None:
        """Return True once the car has waited the grace period for a plan."""
        if not self.coordinator.data:
            return None
        waiting = self._check()["waiting"]
        if not waiting:
            return waiting
        # Only a poll made once the grace period was up counts
        return (
            self._since is not None
            and self._confirmed is not None
            and self._confirmed
            >= self._since + timedelta(minutes=NO_PLAN_GRACE_MINUTES)
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The car's charge, the target it's measured against, and since when it's waited."""
        check = self._check()
        return {
            "state_of_charge": check["soc"],
            "state_of_charge_at": check["soc_at"],
            "target_charge": check["target"],
            "car_charge_limit": check["limit"],
            "waiting_since": self._since.isoformat() if self._since else None,
        }


class EonNextOffPeakBinarySensor(EonNextTariffEntity, BinarySensorEntity):
    """On while the electricity rate is the tariff's cheapest (e.g. Next Drive 00:00-06:00)."""

    _attr_icon = "mdi:clock-time-twelve-outline"

    def __init__(self, coordinator: EonNextTariffCoordinator) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator, "electricity", "off_peak")
        self._attr_name = "Off-Peak"

    @property
    def is_on(self) -> bool | None:
        """Return True during the cheapest rate window."""
        tariff = self.tariff
        if not tariff or tariff.off_peak_rate is None:
            return None
        rate = tariff.rate_at(dt_util.utcnow())
        return None if rate is None else rate <= tariff.off_peak_rate


class EonNextCheapRateBinarySensor(EonNextCheapRateEntity, BinarySensorEntity):
    """On whenever electricity is at the off-peak rate for the whole home.

    That's the tariff's off-peak window, or (on Next Drive Smart) any time one
    of E.ON's smart-charging slots is running. Boost charging doesn't count.
    """

    _attr_icon = "mdi:home-lightning-bolt-outline"

    def __init__(
        self, coordinator: EonNextTariffCoordinator, ev: EonNextEVCoordinator
    ) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator, ev, "cheap_rate")
        self._attr_name = "Cheap Rate"

    @property
    def is_on(self) -> bool | None:
        """Return True while the whole home is on the off-peak rate."""
        tariff = self.tariff
        if not tariff or tariff.off_peak_rate is None:
            return None
        return self.cheap_reason() is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Why it's cheap: "off_peak", "smart_charge_slot" or None."""
        return {"reason": self.cheap_reason()}


class EonNextConsumerAccessDeviceBinarySensor(EonNextMeterEntity, BinarySensorEntity):
    """On when a consumer access device (CAD) is paired with the smart meter.

    A CAD (e.g. a Glow or Hildebrand display, or E.ON's own) is the only way to
    get live readings; E.ON Next's API itself is 1 to 2 days behind.
    """

    _attr_icon = "mdi:access-point"
    _attr_name = "Consumer Access Device"

    def __init__(self, coordinator: EonNextMeterInfoCoordinator) -> None:
        """Initialise the binary sensor on the electricity meter."""
        super().__init__(coordinator, "electricity", "consumer_access_device")

    @property
    def is_on(self) -> bool | None:
        """Return True if a CAD is on the meter's home area network."""
        if not self.coordinator.data:
            return None
        return self.coordinator.data.consumer_access_device is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """The paired device's make and model."""
        cad = (
            self.coordinator.data.consumer_access_device
            if self.coordinator.data
            else None
        )
        if cad is None:
            return None
        return {"manufacturer": cad.manufacturer, "model": cad.model}


class EonNextReadingsStaleBinarySensor(
    CoordinatorEntity[EonNextConsumptionCoordinator], BinarySensorEntity
):
    """On when E.ON Next's latest reading for a fuel is older than expected.

    Readings normally arrive 1-2 days late, so a longer gap means E.ON has
    stopped receiving them (a smart meter, DCC or consent problem) or the
    import is failing. Either way the Energy dashboard is about to show a
    gap, so this gives an automation something to alert on.

    It stays available while imports fail, since that is when it matters,
    and switches on at the exact moment the latest reading becomes too old
    rather than waiting for the next import.
    """

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: EonNextConsumptionCoordinator, fuel: str) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator)
        self.fuel = fuel
        self._attr_name = "Readings Stale"
        self._attr_unique_id = f"{coordinator.account_number}_{fuel}_readings_stale"
        self._attr_device_info = coordinator.meter_device_info(fuel)
        self._unsub_stale: CALLBACK_TYPE | None = None

    def _readings_up_to(self) -> datetime | None:
        return (self.coordinator.data or {}).get(self.fuel)

    def _stale_at(self) -> datetime | None:
        up_to = self._readings_up_to()
        return up_to + timedelta(hours=READINGS_STALE_HOURS) if up_to else None

    @property
    def available(self) -> bool:
        """Stay available when an import fails, as long as there is a reading to judge."""
        return super().available or self._readings_up_to() is not None

    @property
    def is_on(self) -> bool | None:
        """Return True if the latest reading is older than the threshold."""
        stale_at = self._stale_at()
        if stale_at is None:
            return None
        return dt_util.utcnow() >= stale_at

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """When the latest reading ends, and whether the last import worked."""
        up_to = self._readings_up_to()
        return {
            "readings_up_to": up_to.isoformat() if up_to else None,
            "stale_after_hours": READINGS_STALE_HOURS,
            # A rate limit ridden out still counts as a failed import
            "last_import_succeeded": self.coordinator.last_update_success
            and not self.coordinator.import_failed,
        }

    @callback
    def _cancel_stale_timer(self) -> None:
        if self._unsub_stale:
            self._unsub_stale()
            self._unsub_stale = None

    @callback
    def _schedule_stale_timer(self) -> None:
        """Wake up when the latest reading becomes too old."""
        self._cancel_stale_timer()
        stale_at = self._stale_at()
        if stale_at and stale_at > dt_util.utcnow():
            self._unsub_stale = async_track_point_in_utc_time(
                self.hass, self._at_stale, stale_at
            )

    @callback
    def _at_stale(self, _now: datetime) -> None:
        self._unsub_stale = None
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Re-plan the timer whenever new readings arrive."""
        self._schedule_stale_timer()
        super()._handle_coordinator_update()

    async def async_added_to_hass(self) -> None:
        """Start the timer once added."""
        await super().async_added_to_hass()
        self._schedule_stale_timer()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel any pending timer."""
        self._cancel_stale_timer()
        await super().async_will_remove_from_hass()


# ── Account ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, kw_only=True)
class EonNextAccountBinarySensorDescription(BinarySensorEntityDescription):
    """One of E.ON's yes/no verdicts on the account, with figures behind it."""

    attr_keys: tuple[str, ...] = ()


ACCOUNT_BINARY_SENSOR_DESCRIPTIONS: tuple[
    EonNextAccountBinarySensorDescription, ...
] = (
    # E.ON's own review: on when it thinks the direct debit should change
    EonNextAccountBinarySensorDescription(
        key="should_review_payments",
        name="Payments Need Review",
        icon="mdi:cash-sync",
        device_class=BinarySensorDeviceClass.PROBLEM,
        attr_keys=("payment", "suggested_payment", "target_balance", "reviewed_at"),
    ),
    EonNextAccountBinarySensorDescription(
        key="can_renew_tariff",
        name="Tariff Renewal Available",
        icon="mdi:file-sign",
    ),
)


class EonNextAccountBinarySensor(
    CoordinatorEntity[EonNextAccountCoordinator], BinarySensorEntity
):
    """A yes/no figure from the account; unknown when E.ON doesn't give one."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    entity_description: EonNextAccountBinarySensorDescription

    def __init__(
        self,
        coordinator: EonNextAccountCoordinator,
        device_info: Any,
        description: EonNextAccountBinarySensorDescription,
    ) -> None:
        """Initialise the binary sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.account_number}_{description.key}"
        self._attr_device_info = device_info

    @property
    def is_on(self) -> bool | None:
        """Return E.ON's answer."""
        return (self.coordinator.data or {}).get(self.entity_description.key)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """The figures behind E.ON's payment review."""
        keys = self.entity_description.attr_keys
        if not keys:
            return None
        data = self.coordinator.data or {}
        return {key: data.get(key) for key in keys}
