"""Tests for accounts with several cars: per-car plans, sensors, sessions, controls.

Every ELECTRIC_VEHICLES device on the account gets its own plan (the followed
car reuses the one already fetched), its own read-only sensors and charging
sessions, and its own controls, each of which only ever sends its own car's
device ID to E.ON.
"""

from __future__ import annotations

from datetime import UTC, datetime, time
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
from test_auth_and_coordinator import _ev, make_coord  # noqa: F401

from custom_components.eon_next_home.const import (
    MUTATION_BOOST_CHARGE,
    MUTATION_SMART_CONTROL,
    QUERY_DISPATCHES,
)
from custom_components.eon_next_home.coordinator import fleet_cars
from custom_components.eon_next_home.fleet import (
    FleetBoostCharge,
    FleetReadyBy,
    FleetSmartCharging,
    FleetTargetCharge,
    car_label,
    fleet_device_info,
)
from custom_components.eon_next_home.history import (
    EonNextChargingHistoryCoordinator,
)
from custom_components.eon_next_home.sensor import (
    EonNextChargingNowSensor,
    EonNextFleetSensor,
    EonNextFleetSessionSensor,
)

NOW = datetime(2026, 12, 16, 1, 0, tzinfo=UTC)
UTCNOW = "custom_components.eon_next_home.sensor.dt_util.utcnow"
DAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")


def _week(at="04:00:00", soc=100.0):
    return [{"dayOfWeek": d, "time": at, "max": soc} for d in DAYS]


def _slot(start, end, kind="SMART", kwh="5.0"):
    return {"start": start, "end": end, "type": kind, "energyAddedKwh": kwh}


def _car(car_id, state="SMART_CONTROL_CAPABLE", soc="50.00", plan=None, **extra):
    """A devices() EV, with the plan _coord_with_fleet puts in ev_fleet."""
    device = _ev(car_id, schedules=extra.pop("schedules", _week()), **extra)
    device["status"] = {
        **device["status"],
        "currentState": state,
        "stateOfCharge": {"value": soc, "timestamp": "2026-12-16T00:50:00+00:00"},
    }
    return {**device, "plan": plan or []}


def _coord_with_fleet(make_coord, *cars):
    coord = make_coord()
    coord.data = _data(*cars)
    return coord


def _data(*cars):
    """Coordinator data: the cars in devices, only their plans in ev_fleet."""
    return {
        "devices": [{k: v for k, v in c.items() if k != "plan"} for c in cars],
        "ev_fleet": [{"id": c["id"], "plan": c["plan"]} for c in cars],
    }


# ── Coordinator: a plan for every car ───────────────────────────────────────


async def test_each_other_car_gets_its_own_plan(make_coord) -> None:
    coord = make_coord()
    other_plan = [_slot("2026-12-16T00:00:00+00:00", "2026-12-16T04:00:00+00:00")]
    data = {
        "devices": [
            _ev("DEV1"),
            _ev("CAR2"),
            {"id": "METER", "deviceType": "ELECTRICITY_METERS"},
        ],
        "flexPlannedDispatches": ["followed-plan"],
    }
    query = AsyncMock(return_value={"flexPlannedDispatches": other_plan})
    with patch.object(coord, "async_graphql_query", query):
        fleet = await coord._async_fleet(data, "DEV1")
    # Only the car not already followed needs a query, and meters are skipped
    query.assert_awaited_once_with(QUERY_DISPATCHES, {"deviceId": "CAR2"})
    # Only the plan is kept per car: everything else is read from devices
    assert fleet == [
        {"id": "DEV1", "plan": ["followed-plan"]},
        {"id": "CAR2", "plan": other_plan},
    ]


def test_fleet_cars_joins_each_car_with_its_own_plan() -> None:
    plan = [_slot("2026-12-16T00:00:00+00:00", "2026-12-16T04:00:00+00:00")]
    data = {
        "devices": [
            _ev("DEV1"),
            {"id": "METER", "deviceType": "ELECTRICITY_METERS"},
            _ev("CAR2"),
        ],
        "ev_fleet": [{"id": "CAR2", "plan": plan}],
    }
    cars = fleet_cars(data)
    assert [(c["id"], c["plan"]) for c in cars] == [("DEV1", []), ("CAR2", plan)]
    # Preferences come from devices, the one copy of them
    assert cars[1]["name"] == "My EV"
    assert fleet_cars(None) == []


async def test_a_failed_plan_read_keeps_that_cars_last_plan(make_coord) -> None:
    coord = make_coord()
    kept = [_slot("2026-12-16T00:00:00+00:00", "2026-12-16T04:00:00+00:00")]
    coord.data = {"ev_fleet": [{"id": "CAR2", "plan": kept}]}
    data = {"devices": [_ev("DEV1"), _ev("CAR2"), _ev("CAR3")]}
    query = AsyncMock(side_effect=UpdateFailed("rate limited"))
    with patch.object(coord, "async_graphql_query", query):
        fleet = await coord._async_fleet(data, "DEV1")
    assert {c["id"]: c["plan"] for c in fleet} == {
        "DEV1": [],
        "CAR2": kept,
        "CAR3": [],
    }


async def test_a_car_eon_cant_reach_is_not_asked_for_its_plan(make_coord) -> None:
    coord = make_coord()
    # Even a plan kept from before isn't shown once the car is away or unplugged
    coord.data = {"ev_fleet": [{"id": "CAR2", "plan": ["old-plan"]}]}
    plan = [_slot("2026-12-16T00:00:00+00:00", "2026-12-16T04:00:00+00:00")]
    away = _car("CAR2", state="SMART_CONTROL_NOT_AVAILABLE")
    plugged_in = _car("CAR3", state="SMART_CONTROL_CAPABLE")
    data = {
        "devices": [
            _ev("DEV1"),
            *({k: v for k, v in c.items() if k != "plan"} for c in (away, plugged_in)),
        ],
        "flexPlannedDispatches": ["followed-plan"],
    }
    query = AsyncMock(return_value={"flexPlannedDispatches": plan})
    with patch.object(coord, "async_graphql_query", query):
        fleet = await coord._async_fleet(data, "DEV1")
    # Only the plugged-in car is asked for: one request, not two
    query.assert_awaited_once_with(QUERY_DISPATCHES, {"deviceId": "CAR3"})
    assert {c["id"]: c["plan"] for c in fleet} == {
        "DEV1": ["followed-plan"],
        "CAR2": [],
        "CAR3": plan,
    }


# ── Charging history: sessions kept per car ─────────────────────────────────


def _session(start, wh):
    return {
        "node": {
            "start": start,
            "end": None,
            "energyAdded": {"value": wh, "unit": "WATT_HOUR"},
            "stateOfChargeChange": None,
            "stateOfChargeFinal": None,
        }
    }


async def test_history_keeps_each_cars_sessions_apart(make_coord, hass) -> None:
    ev = make_coord()
    history = EonNextChargingHistoryCoordinator(hass, ev)
    reply = {
        "devices": [
            {
                "id": "DEV1",
                "deviceType": "ELECTRIC_VEHICLES",
                "chargingSessions": {
                    "edges": [_session("2026-12-14T21:56:00Z", "33820")]
                },
            },
            {
                "id": "CAR2",
                "deviceType": "ELECTRIC_VEHICLES",
                "chargingSessions": {
                    "edges": [_session("2026-12-15T22:22:00Z", "380")]
                },
            },
            {"id": "METER", "deviceType": "ELECTRICITY_METERS"},
            {"deviceType": "ELECTRIC_VEHICLES"},
        ],
        "completedDispatches": [],
    }
    with patch.object(ev, "async_graphql_query", AsyncMock(return_value=reply)):
        data = await history._async_update_data()
    fleet = {c["id"]: c["sessions"] for c in data["fleet_sessions"]}
    assert set(fleet) == {"DEV1", "CAR2"}
    assert fleet["DEV1"][0]["energy_kwh"] == 33.82
    assert fleet["CAR2"][0]["energy_kwh"] == 0.38


async def test_session_sensor_shows_its_own_cars_latest_charge(
    make_coord, hass
) -> None:
    ev = make_coord()
    history = EonNextChargingHistoryCoordinator(hass, ev)
    history.data = {
        "fleet_sessions": [
            {
                "id": "CAR2",
                "sessions": [
                    {"start": "b", "end": "b2", "energy_kwh": 0.0, "soc_change": 0.0},
                    {"start": "a", "end": "a2", "energy_kwh": 0.38, "soc_final": 86.0},
                ],
            },
            {"id": "DEV1", "sessions": [{"start": "c", "energy_kwh": 33.82}]},
        ]
    }
    sensor = EonNextFleetSessionSensor(history, ev, {"id": "CAR2"}, [])
    # A session that added nothing doesn't hide the last real charge
    assert sensor.native_value == 0.38
    attrs = sensor.extra_state_attributes
    assert attrs["start"] == "a"
    assert attrs["soc_final"] == 86.0
    assert len(attrs["recent_sessions"]) == 2

    nothing = EonNextFleetSessionSensor(history, ev, {"id": "CAR9"}, [])
    assert nothing.native_value is None
    assert nothing.extra_state_attributes["recent_sessions"] == []


# ── Read-only sensors per car ───────────────────────────────────────────────


async def test_battery_and_status_come_from_the_right_car(make_coord) -> None:
    coord = _coord_with_fleet(
        make_coord,
        _car("DEV1", "SMART_CONTROL_IN_PROGRESS", soc="54.00"),
        _car("CAR2", "SMART_CONTROL_NOT_AVAILABLE", soc="86.00"),
    )
    car2 = {"id": "CAR2"}
    assert EonNextFleetSensor(coord, car2, [], "battery_level").native_value == 86.0
    assert (
        EonNextFleetSensor(coord, car2, [], "smart_charge").native_value
        == "smart_control_not_available"
    )
    battery = EonNextFleetSensor(coord, car2, [], "battery_level")
    assert battery.extra_state_attributes == {"reading_at": "2026-12-16T00:50:00+00:00"}


async def test_window_and_plan_attributes_use_only_slots_still_to_come(
    make_coord,
) -> None:
    plan = [
        _slot("2026-12-15T22:00:00+00:00", "2026-12-15T22:30:00+00:00", kwh="0.8"),
        _slot("2026-12-16T02:00:00+00:00", "2026-12-16T04:00:00+00:00", kwh="6.5"),
        # E.ON sends energy as a negative number: shown as the kWh added
        _slot("2026-12-16T00:30:00+00:00", "2026-12-16T01:30:00+00:00", kwh="-3.5"),
    ]
    coord = _coord_with_fleet(make_coord, _car("DEV1"), _car("CAR2", plan=plan))
    car2 = {"id": "CAR2"}
    with patch(UTCNOW, return_value=NOW):
        start = EonNextFleetSensor(coord, car2, [], "window_start").native_value
        end = EonNextFleetSensor(coord, car2, [], "window_end").native_value
        attrs = EonNextFleetSensor(
            coord, car2, [], "smart_charge"
        ).extra_state_attributes
    assert start == datetime(2026, 12, 16, 0, 30, tzinfo=UTC)
    assert end == datetime(2026, 12, 16, 4, 0, tzinfo=UTC)
    assert attrs["vehicle_id"] == "CAR2"
    assert attrs["followed_by_integration"] is False
    assert attrs["slot_active"] is True
    assert attrs["planned_kwh"] == 10.0
    assert [s["energy_kwh"] for s in attrs["slots"]] == [3.5, 6.5]
    assert [s["start"] for s in attrs["slots"]] == [
        "2026-12-16T00:30:00+00:00",
        "2026-12-16T02:00:00+00:00",
    ]


async def test_no_plan_means_no_window(make_coord) -> None:
    coord = _coord_with_fleet(make_coord, _car("DEV1"))
    with patch(UTCNOW, return_value=NOW):
        sensor = EonNextFleetSensor(coord, {"id": "DEV1"}, [], "window_start")
        assert sensor.native_value is None
        attrs = EonNextFleetSensor(
            coord, {"id": "DEV1"}, [], "smart_charge"
        ).extra_state_attributes
    assert attrs["planned_kwh"] is None
    assert attrs["slots"] == []
    assert (
        EonNextFleetSensor(
            coord, {"id": "DEV1"}, [], "window_end"
        ).extra_state_attributes
        is None
    )


async def test_a_car_eon_no_longer_lists_is_unavailable(make_coord) -> None:
    coord = _coord_with_fleet(make_coord, _car("DEV1"))
    gone = EonNextFleetSensor(coord, {"id": "CAR2"}, [], "battery_level")
    assert gone.available is False
    assert gone.native_value is None
    assert gone.extra_state_attributes is None


@pytest.mark.parametrize(
    "case",
    [
        ([], None, None, set()),
        ([_car("DEV1"), _car("CAR2")], "none", None, {"EV 1", "EV 2"}),
        (
            # E.ON managing a car with no slot running isn't charging it now
            [
                _car("DEV1", make="Skoda"),
                _car("CAR2", "SMART_CONTROL_IN_PROGRESS", make="CUPRA"),
            ],
            "none",
            "CUPRA",
            {"Skoda", "CUPRA"},
        ),
        (
            [
                _car("DEV1", "SMART_CONTROL_IN_PROGRESS", make="Skoda"),
                _car(
                    "CAR2",
                    make="CUPRA",
                    plan=[
                        _slot("2026-12-16T00:30:00+00:00", "2026-12-16T01:30:00+00:00")
                    ],
                ),
            ],
            "CUPRA",
            "Skoda",
            {"Skoda", "CUPRA"},
        ),
    ],
)
async def test_car_charging_now(make_coord, case) -> None:
    cars, expected, managed, labels = case
    coord = make_coord()
    coord.data = _data(*cars)
    sensor = EonNextChargingNowSensor(coord)
    with patch(UTCNOW, return_value=NOW):
        assert sensor.native_value == expected
        attrs = sensor.extra_state_attributes
    assert attrs["managed_by_eon"] == managed
    assert set(attrs["cars"]) == labels


# ── Controls per car ────────────────────────────────────────────────────────


def test_cars_of_the_same_make_and_model_are_numbered() -> None:
    a = {"id": "A", "make": "Skoda", "model": "Enyaq"}
    b = {"id": "B", "make": "Skoda", "model": "Enyaq"}
    c = {"id": "C", "make": "CUPRA", "model": "Raval"}
    cars = [a, c, b]
    assert [car_label(x, cars) for x in cars] == [
        "Skoda Enyaq 1",
        "CUPRA Raval",
        "Skoda Enyaq 2",
    ]
    assert car_label({"id": "X"}, [{"id": "X"}]) == "EV"


def test_a_cars_number_stays_with_it_whatever_order_eon_lists_them_in() -> None:
    a = {"id": "A", "make": "Skoda", "model": "Enyaq"}
    b = {"id": "B", "make": "Skoda", "model": "Enyaq"}
    c = {"id": "C", "make": "CUPRA", "model": "Raval"}
    for cars in ([a, b, c], [b, a, c], [c, b, a]):
        assert car_label(a, cars) == "Skoda Enyaq 1"
        assert car_label(b, cars) == "Skoda Enyaq 2"
        assert car_label(c, cars) == "CUPRA Raval"


def test_every_entity_on_a_car_names_its_device() -> None:
    car = {"id": "CAR2", "make": "CUPRA", "model": "Raval"}
    info = fleet_device_info("A-1", car, [car])
    # The full device, so whichever platform loads first names it
    assert info == {
        "identifiers": {("eon_next_home", "A-1_fleet_CAR2")},
        "name": "E.ON CUPRA Raval",
        "manufacturer": "CUPRA",
        "model": "Raval",
    }
    assert fleet_device_info("A-1", {"id": "X"}, [])["manufacturer"] == "E.ON Next"


async def test_target_and_ready_by_read_and_write_their_own_car(make_coord) -> None:
    coord = _coord_with_fleet(
        make_coord,
        _car("DEV1", schedules=_week("08:00:00", 80.0)),
        _car("CAR2", schedules=_week("04:15:00", 90.0)),
    )
    target = FleetTargetCharge(coord, {"id": "CAR2"}, [])
    ready = FleetReadyBy(coord, {"id": "CAR2"}, [])
    assert target.native_value == 90
    assert ready.native_value == time(4, 15)
    with patch.object(coord, "async_set_device_preferences", AsyncMock()) as write:
        await target.async_set_native_value(85)
        await ready.async_set_value(time(6, 30))
    assert write.await_args_list[0].args == ("CAR2",)
    assert write.await_args_list[0].kwargs == {"target_soc": 85}
    assert write.await_args_list[1].kwargs == {"ready_by": "06:30"}


async def test_ready_by_is_unknown_without_preferences(make_coord) -> None:
    coord = _coord_with_fleet(make_coord, _car("CAR2", schedules=None))
    assert FleetReadyBy(coord, {"id": "CAR2"}, []).native_value is None
    assert FleetTargetCharge(coord, {"id": "CAR2"}, []).native_value is None
    assert FleetTargetCharge(coord, {"id": "GONE"}, []).available is False


@pytest.mark.parametrize(
    "case",
    [
        (
            FleetSmartCharging,
            "async_turn_off",
            MUTATION_SMART_CONTROL,
            "SUSPEND",
            False,
        ),
        (
            FleetSmartCharging,
            "async_turn_on",
            MUTATION_SMART_CONTROL,
            "UNSUSPEND",
            True,
        ),
        (FleetBoostCharge, "async_turn_on", MUTATION_BOOST_CHARGE, "BOOST", True),
        (FleetBoostCharge, "async_turn_off", MUTATION_BOOST_CHARGE, "CANCEL", False),
    ],
)
async def test_switches_send_only_their_own_car(make_coord, case) -> None:
    entity_cls, method, query, action, on = case
    coord = _coord_with_fleet(make_coord, _car("DEV1"), _car("CAR2"))
    switch = entity_cls(coord, {"id": "CAR2"}, [])
    with (
        patch.object(switch, "async_write_ha_state"),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(coord, "async_request_refresh", AsyncMock()) as refresh,
    ):
        await getattr(switch, method)()
    mutate.assert_awaited_once_with(query, {"deviceId": "CAR2", "action": action})
    refresh.assert_awaited_once()
    # Shown straight away, until the next poll says otherwise
    assert switch.is_on is on
    assert switch.assumed_state is True


async def test_a_refused_switch_goes_back_to_eons_state(make_coord) -> None:
    coord = _coord_with_fleet(make_coord, _car("CAR2"))
    switch = FleetSmartCharging(coord, {"id": "CAR2"}, [])
    with (
        patch.object(switch, "async_write_ha_state"),
        patch.object(
            coord,
            "async_graphql_mutation",
            AsyncMock(side_effect=HomeAssistantError("denied")),
        ),
        pytest.raises(HomeAssistantError, match="^Couldn't suspend smart charging"),
    ):
        await switch.async_turn_off()
    assert switch.assumed_state is False
    assert switch.is_on is True


async def test_switch_states_follow_eon(make_coord) -> None:
    boosting = _car(
        "CAR2",
        plan=[_slot("2026-12-16T00:30:00+00:00", "2026-12-16T01:30:00+00:00", "BOOST")],
    )
    boosting["status"]["isSuspended"] = True
    coord = _coord_with_fleet(make_coord, _car("DEV1"), boosting)
    assert FleetSmartCharging(coord, {"id": "DEV1"}, []).is_on is True
    assert FleetSmartCharging(coord, {"id": "CAR2"}, []).is_on is False
    assert FleetBoostCharge(coord, {"id": "DEV1"}, []).is_on is False
    assert FleetBoostCharge(coord, {"id": "CAR2"}, []).is_on is True
    assert FleetBoostCharge(coord, {"id": "GONE"}, []).is_on is None
    del boosting["status"]["isSuspended"]
    assert FleetSmartCharging(coord, {"id": "CAR2"}, []).is_on is None


async def test_a_poll_clears_the_shown_switch_state(make_coord) -> None:
    coord = _coord_with_fleet(make_coord, _car("CAR2"))
    switch = FleetSmartCharging(coord, {"id": "CAR2"}, [])
    switch._optimistic_on = False
    with patch.object(switch, "async_write_ha_state"):
        switch._handle_coordinator_update()
    assert switch.assumed_state is False
    assert switch.is_on is True
