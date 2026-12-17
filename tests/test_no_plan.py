"""Tests for the Smart Charge No Plan sensor.

On the night of 4 Dec 2026 the Skoda sat on the drive plugged in, below its
target, with nothing planned. E.ON reports a plugged-in car with nothing
scheduled as SMART_CONTROL_CAPABLE; that's normal for a car that's already
at its target, so the sensor only counts while the car is below its target
(capped at the car's own charge limit), and only once it has lasted 15
minutes, as E.ON takes a few minutes to plan.
"""

from __future__ import annotations

import copy
import time
import zoneinfo
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.eon_next_home import binary_sensor as bs
from custom_components.eon_next_home.const import DOMAIN, NO_PLAN_GRACE_MINUTES
from custom_components.eon_next_home.coordinator import EonNextEVCoordinator

LONDON = zoneinfo.ZoneInfo("Europe/London")
DAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")
# Friday 4 Dec 2026, 22:00 in London
NOW = datetime(2026, 12, 4, 22, 0, tzinfo=dt_util.UTC)
DEVICE = {"identifiers": {("eon_next_home", "A-1")}}
SLOT = ("2026-12-05T01:30:00+00:00", "2026-12-05T04:00:00+00:00")


@pytest.fixture(autouse=True)
def london():
    previous = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(LONDON)
    yield
    dt_util.set_default_time_zone(previous)


def _data(
    state="SMART_CONTROL_CAPABLE", soc="65.00", limit=80, slots=(), schedules=None
):
    if schedules is None:
        schedules = [{"dayOfWeek": d, "time": "07:00:00", "max": 80.0} for d in DAYS]
    status = {"current": "LIVE", "currentState": state, "isSuspended": False}
    if soc is not None:
        status["stateOfCharge"] = {
            "value": soc,
            "timestamp": "2026-12-04T21:50:00+00:00",
        }
    if limit is not None:
        status["stateOfChargeLimit"] = {"upperSocLimit": limit}
    return {
        "plannedDispatches": [{"start": s, "end": e} for s, e in slots],
        "devices": [
            {
                "id": "DEV1",
                "deviceType": "ELECTRIC_VEHICLES",
                "status": status,
                "preferences": {"schedules": schedules},
            }
        ],
    }


def _sensor(data, hass=None):
    coordinator = SimpleNamespace(
        data=data,
        account_number="A-1",
        device_info=DEVICE,
        last_update_success=True,
        async_add_listener=lambda *a, **k: lambda: None,
        async_request_refresh=AsyncMock(),
    )
    sensor = bs.EonNextNoPlanBinarySensor(coordinator)
    sensor.hass = hass
    return sensor


def _at(when):
    return patch("homeassistant.util.dt.utcnow", return_value=when)


def _update(sensor, data, when):
    """A coordinator update arriving at `when` (without writing state)."""
    sensor.coordinator.data = data
    with _at(when):
        sensor._track()


def _poll(sensor):
    """A poll with new data (a new object, as every real poll brings)."""
    sensor.coordinator.data = _data()
    sensor._handle_coordinator_update()


def test_identity() -> None:
    sensor = _sensor(_data())
    assert sensor.unique_id == "A-1_no_plan"
    assert sensor.name == "Smart Charge No Plan"
    assert sensor.device_class is BinarySensorDeviceClass.PROBLEM
    assert sensor.has_entity_name is True
    assert sensor.device_info == DEVICE


def test_plugged_in_below_target_with_no_plan_turns_on_after_the_grace_period() -> None:
    assert NO_PLAN_GRACE_MINUTES == 15
    sensor = _sensor(_data())
    _update(sensor, _data(), NOW)
    with _at(NOW):
        assert sensor.is_on is False
        assert sensor.extra_state_attributes == {
            "state_of_charge": 65.0,
            "state_of_charge_at": "2026-12-04T21:50:00+00:00",
            "target_charge": 80.0,
            "car_charge_limit": 80,
            "waiting_since": NOW.isoformat(),
        }
    # A poll still with no plan doesn't restart the wait
    _update(sensor, _data(), NOW + timedelta(minutes=10))
    # The time alone isn't enough: only a poll made once the 15 minutes are up
    with _at(NOW + timedelta(hours=1)):
        assert sensor.is_on is False
    _update(sensor, _data(), NOW + timedelta(minutes=15) - timedelta(seconds=1))
    with _at(NOW + timedelta(minutes=15)):
        assert sensor.is_on is False
    _update(sensor, _data(), NOW + timedelta(minutes=15))
    with _at(NOW + timedelta(minutes=15)):
        assert sensor.is_on is True
        assert sensor.extra_state_attributes["waiting_since"] == NOW.isoformat()


def test_a_poll_that_kept_the_last_data_confirms_nothing() -> None:
    # A rate-limited poll ridden out by RidesOutBlips hands back the same data
    # object; it says nothing about whether E.ON has planned since
    sensor = _sensor(_data())
    seen = _data()
    _update(sensor, seen, NOW)
    _update(sensor, seen, NOW + timedelta(minutes=15))
    with _at(NOW + timedelta(minutes=15)):
        assert sensor.is_on is False
        assert sensor.extra_state_attributes["waiting_since"] == NOW.isoformat()
    # The next real poll, still with no plan, does
    _update(sensor, _data(), NOW + timedelta(minutes=17))
    with _at(NOW + timedelta(minutes=17)):
        assert sensor.is_on is True


def test_once_on_a_kept_poll_leaves_it_on() -> None:
    sensor = _sensor(_data())
    _update(sensor, _data(), NOW)
    confirmed = _data()
    _update(sensor, confirmed, NOW + timedelta(minutes=15))
    _update(sensor, confirmed, NOW + timedelta(minutes=17))
    with _at(NOW + timedelta(minutes=17)):
        assert sensor.is_on is True


def test_kept_data_showing_a_plan_still_clears_it() -> None:
    # Clearing doesn't need fresh data: any sign of a plan ends the wait
    sensor = _sensor(_data())
    _update(sensor, _data(), NOW)
    planned = _data(state="SMART_CONTROL_IN_PROGRESS", slots=[SLOT])
    _update(sensor, planned, NOW + timedelta(minutes=5))
    _update(sensor, planned, NOW + timedelta(minutes=16))
    with _at(NOW + timedelta(minutes=16)):
        assert sensor.is_on is False
        assert sensor.extra_state_attributes["waiting_since"] is None


async def test_a_rate_limited_refresh_confirms_nothing(hass: HomeAssistant) -> None:
    # End to end with the real coordinator: the refresh the grace period asks
    # for is rate-limited, so the sensor stays off until a real poll
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="A-1",
        data={
            "account_number": "A-1",
            "api_key": "k",
            "token": "t",
            "token_expiry": int(time.time()) + 10_000,
        },
        options={"scan_interval": 15},
    )
    entry.add_to_hass(hass)
    coordinator = EonNextEVCoordinator(hass, entry)
    sensor = bs.EonNextNoPlanBinarySensor(coordinator)
    limited = UpdateFailed(
        "GraphQL errors: Too many requests. (There were too many requests. Please try again later.)"
    )

    async def poll(when, result):
        fetch = (
            AsyncMock(side_effect=result)
            if isinstance(result, Exception)
            else AsyncMock(return_value=result)
        )
        with patch.object(coordinator, "_async_fetch", fetch), _at(when):
            await coordinator.async_refresh()
            sensor._track()

    try:
        await poll(NOW, _data())
        await poll(NOW + timedelta(minutes=15), limited)
        assert coordinator.last_update_success
        with _at(NOW + timedelta(minutes=15)):
            assert sensor.is_on is False
        await poll(NOW + timedelta(minutes=17), _data())
        with _at(NOW + timedelta(minutes=17)):
            assert sensor.is_on is True
    finally:
        await coordinator._session.close()


def test_a_plan_made_before_the_next_poll_never_turns_it_on() -> None:
    # The bug the confirming poll prevents: E.ON plans 3 minutes after plug-in,
    # but the last poll (from before) still shows no plan when 15 minutes pass
    sensor = _sensor(_data())
    _update(sensor, _data(), NOW)
    with _at(NOW + timedelta(minutes=15)):
        assert sensor.is_on is False
    # The poll the grace period asks for sees the plan
    _update(
        sensor,
        _data(state="SMART_CONTROL_IN_PROGRESS", slots=[SLOT]),
        NOW + timedelta(minutes=15),
    )
    with _at(NOW + timedelta(minutes=15)):
        assert sensor.is_on is False
        assert sensor.extra_state_attributes["waiting_since"] is None


def test_a_plan_arriving_clears_it() -> None:
    sensor = _sensor(_data())
    _update(sensor, _data(), NOW)
    planned = _data(state="SMART_CONTROL_IN_PROGRESS", slots=[SLOT])
    _update(sensor, planned, NOW + timedelta(minutes=20))
    with _at(NOW + timedelta(minutes=20)):
        assert sensor.is_on is False
        assert sensor.extra_state_attributes["waiting_since"] is None
    # ...and a later wait starts its 15 minutes afresh
    _update(sensor, _data(), NOW + timedelta(minutes=30))
    _update(sensor, _data(), NOW + timedelta(minutes=44))
    with _at(NOW + timedelta(minutes=44)):
        assert sensor.is_on is False
    _update(sensor, _data(), NOW + timedelta(minutes=45))
    with _at(NOW + timedelta(minutes=45)):
        assert sensor.is_on is True


@pytest.mark.parametrize(
    "data",
    [
        # At its target
        _data(soc="80.00"),
        # Above it
        _data(soc="90.00"),
        # Below E.ON's 100% target but at the car's own 80% limit: E.ON can't go further
        _data(
            soc="80.00",
            limit=80,
            schedules=[
                {"dayOfWeek": d, "time": "07:00:00", "max": 100.0} for d in DAYS
            ],
        ),
        # Planned (still reported as capable for a moment)
        _data(slots=[SLOT]),
        # Not plugged in / away
        _data(state="SMART_CONTROL_NOT_AVAILABLE"),
        # Already charging to plan, boosting, smart control switched off
        _data(state="SMART_CONTROL_IN_PROGRESS"),
        _data(state="BOOSTING"),
        _data(state="SMART_CONTROL_OFF"),
        # No status at all
        {"plannedDispatches": [], "devices": [{"id": "DEV1"}]},
    ],
    ids=[
        "at target",
        "above target",
        "at car limit",
        "planned",
        "away",
        "in progress",
        "boosting",
        "off",
        "no status",
    ],
)
def test_no_problem(data) -> None:
    sensor = _sensor(data)
    _update(sensor, data, NOW)
    with _at(NOW + timedelta(hours=2)):
        assert sensor.is_on is False
        assert sensor.extra_state_attributes["waiting_since"] is None


def test_the_target_is_the_next_ready_by_days() -> None:
    # Friday night: Saturday 08:30 wants 90%, the rest of the week 80%
    schedules = [
        {"dayOfWeek": d, "time": "07:00:00", "max": 80.0}
        for d in DAYS
        if d != "SATURDAY"
    ]
    schedules.append({"dayOfWeek": "SATURDAY", "time": "08:30:00", "max": 90.0})
    data = _data(soc="85.00", limit=None, schedules=schedules)
    sensor = _sensor(data)
    _update(sensor, data, NOW)
    _update(sensor, copy.deepcopy(data), NOW + timedelta(minutes=15))
    with _at(NOW + timedelta(minutes=15)):
        assert sensor.is_on is True
        assert sensor.extra_state_attributes["target_charge"] == 90.0
        assert sensor.extra_state_attributes["car_charge_limit"] is None


def test_the_cars_limit_caps_the_target() -> None:
    data = _data(
        soc="70.00",
        limit=75,
        schedules=[{"dayOfWeek": d, "time": "07:00:00", "max": 100.0} for d in DAYS],
    )
    sensor = _sensor(data)
    _update(sensor, data, NOW)
    _update(sensor, copy.deepcopy(data), NOW + timedelta(minutes=15))
    with _at(NOW + timedelta(minutes=15)):
        assert sensor.is_on is True
        assert sensor.extra_state_attributes["target_charge"] == 75


@pytest.mark.parametrize(
    "data",
    [
        # E.ON doesn't report the car's charge
        _data(soc=None),
        _data(soc="not a number"),
        # ...or holds no target
        _data(schedules=[]),
    ],
)
def test_unknown_when_it_cant_tell(data) -> None:
    sensor = _sensor(data)
    _update(sensor, data, NOW)
    with _at(NOW + timedelta(hours=1)):
        assert sensor.is_on is None
        assert sensor.extra_state_attributes["waiting_since"] is None


def test_unknown_without_data() -> None:
    sensor = _sensor(None)
    assert sensor.is_on is None


def test_the_state_is_matched_whatever_its_case() -> None:
    # As the other device-state sensors do
    data = _data(state="smart_control_capable")
    sensor = _sensor(data)
    _update(sensor, data, NOW)
    _update(sensor, copy.deepcopy(data), NOW + timedelta(minutes=15))
    with _at(NOW + timedelta(hours=1)):
        assert sensor.is_on is True


async def test_when_the_grace_period_ends_it_asks_for_a_poll(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to(NOW)
    sensor = _sensor(_data(), hass)
    written = []
    sensor.async_write_ha_state = lambda: written.append(sensor.is_on)
    # The poll it asks for arrives as a coordinator update
    sensor.coordinator.async_request_refresh = AsyncMock(
        side_effect=lambda: _poll(sensor)
    )
    await sensor.async_added_to_hass()
    assert sensor._unsub_wake is not None
    freezer.move_to(NOW + timedelta(minutes=15))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    sensor.coordinator.async_request_refresh.assert_awaited_once()
    # Nothing is written until that poll; the poll's update turns it on
    assert written == [True]
    assert sensor._unsub_wake is None


async def test_a_coordinator_update_rearms_and_writes(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to(NOW)
    sensor = _sensor(_data(), hass)
    written = []
    sensor.async_write_ha_state = lambda: written.append(sensor.is_on)
    _poll(sensor)
    assert written == [False]
    first = sensor._unsub_wake
    assert first is not None
    # The next update keeps the same start and replaces the wake-up
    freezer.move_to(NOW + timedelta(minutes=5))
    _poll(sensor)
    assert sensor._since == NOW
    assert sensor._unsub_wake is not None and sensor._unsub_wake is not first
    # At the very moment the grace period ends, or after, there's nothing to wake for
    freezer.move_to(NOW + timedelta(minutes=15))
    _poll(sensor)
    assert sensor._unsub_wake is None
    assert written[-1] is True
    freezer.move_to(NOW + timedelta(minutes=16))
    _poll(sensor)
    assert sensor._unsub_wake is None
    assert written[-1] is True


async def test_removing_cancels_a_pending_wake_up(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(NOW)
    sensor = _sensor(_data(), hass)
    sensor._track()
    real = sensor._unsub_wake
    assert real is not None
    cancelled = []

    def cancel() -> None:
        cancelled.append(True)
        real()  # really cancel it, or the test harness reports a lingering timer

    sensor._unsub_wake = cancel
    await sensor.async_will_remove_from_hass()
    assert cancelled == [True]
    assert sensor._unsub_wake is None
    # Nothing pending: removing is still fine
    await sensor.async_will_remove_from_hass()


def test_no_wake_up_without_hass() -> None:
    sensor = _sensor(_data())
    _update(sensor, _data(), NOW)
    assert sensor._since == NOW
    assert sensor._unsub_wake is None


def test_schedule_after_returns_the_time_and_target() -> None:
    ready, target = bs._schedule_after(NOW, _data())
    assert ready == datetime(2026, 12, 5, 7, 0, tzinfo=LONDON)
    assert target == 80.0
    assert bs._schedule_after(NOW, None) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"value": "65.00"}, 65.0),
        ({"value": None}, None),
        ({}, None),
        (None, None),
        ({"value": "x"}, None),
    ],
)
def test_reading(value, expected) -> None:
    assert bs._reading(value) == expected


async def test_setup_creates_the_ev_sensors_with_the_ev_coordinator(
    hass: HomeAssistant,
) -> None:

    ev = SimpleNamespace(
        has_ev=True,
        data=_data(),
        account_number="A-1",
        device_info=DEVICE,
        last_update_success=True,
        async_add_listener=lambda *a, **k: lambda: None,
    )
    data = SimpleNamespace(
        ev=ev,
        tariffs=SimpleNamespace(data={}),
        consumption=SimpleNamespace(fuels=[]),
        offered=set(),
        meter_info=None,
        account=None,
    )
    added = []
    await bs.async_setup_entry(
        hass, SimpleNamespace(entry_id="E1", runtime_data=data), added.extend
    )
    kinds = [type(e) for e in added]
    for kind in (
        bs.EonNextSlotActiveBinarySensor,
        bs.EonNextPlanLateBinarySensor,
        bs.EonNextNoPlanBinarySensor,
        bs.EonNextVehicleLinkProblemBinarySensor,
    ):
        assert kinds.count(kind) == 1, kind
    assert bs.EonNextEVBinarySensor in kinds
    assert all(e.coordinator is ev for e in added)
    assert all(getattr(e, "entity_description", True) is not None for e in added)
