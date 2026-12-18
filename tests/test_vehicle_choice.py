"""Tests for choosing which of the account's cars the EV entities follow.

E.ON can keep more than one car registered for smart charging on an account.
Without a choice (Automatic) the integration follows the car E.ON can smart
charge now; the Vehicle Choice select can pin one instead, and every read and
write follows.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import aiohttp
import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import UpdateFailed
from test_auth_and_coordinator import (  # noqa: F401
    ACCOUNT,
    BASE_DATA,
    DISPATCHES,
    _ev,
    make_coord,
)
from test_preferences import _held, _week

from custom_components.eon_next_home import coordinator as coord_mod
from custom_components.eon_next_home import select as select_mod
from custom_components.eon_next_home.const import (
    CONF_DEVICE_ID,
    CONF_VEHICLE_ID,
    MUTATION_SMART_CONTROL,
    QUERY_DEVICE_PREFERENCES,
    QUERY_DISPATCHES,
)
from custom_components.eon_next_home.history import EonNextChargingHistoryCoordinator
from custom_components.eon_next_home.select import (
    AUTOMATIC,
    EonNextEVVehicleSelect,
    vehicle_options,
)

CHARGER = {"id": "CP1", "name": "Charger", "deviceType": "CHARGE_POINTS"}


def _car(dev_id, name):
    return {**_ev(dev_id), "name": name}


TESLA, SKODA = _car("T-3df0", "Tesla Model 3"), _car("S-409a", "Skoda Enyaq")


@pytest.fixture(autouse=True)
def smart_control():
    """Every smart charging change sent to E.ON, in order, never sent for real."""
    with patch.object(
        coord_mod.EonNextEVCoordinator, "_send_smart_control", autospec=True
    ) as send:
        yield send


REAL_SEND = coord_mod.EonNextEVCoordinator._send_smart_control
REAL_FLEET = coord_mod.EonNextEVCoordinator._async_fleet


@pytest.fixture(autouse=True)
def fleet_plans():
    """#81 also reads each other car's own plan in a poll (_async_fleet).

    These tests count and check the queries for the car followed, so that
    extra read is stood in for here; test_each_car_keeps_its_own_plan below
    runs the real one alongside Vehicle Choice.
    """
    with patch.object(
        coord_mod.EonNextEVCoordinator,
        "_async_fleet",
        AsyncMock(return_value=[]),
    ) as fleet:
        yield fleet


async def test_each_car_keeps_its_own_plan(make_coord) -> None:
    # The Tesla is pinned and E.ON lists the Skoda first: the poll's own
    # dispatches are fetched for the Tesla, and the Skoda's are read for it
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "T-3df0"}
    )
    skoda_plan = [{"start": "s", "end": "e", "type": "SMART"}]

    async def answer(query, variables):
        if query == QUERY_DISPATCHES:
            plan = DISPATCHES[:1] if variables["deviceId"] == "T-3df0" else skoda_plan
            return {"flexPlannedDispatches": plan}
        return {"devices": [SKODA, TESLA], "flexPlannedDispatches": skoda_plan}

    with (
        patch.object(coord_mod.EonNextEVCoordinator, "_async_fleet", REAL_FLEET),
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)),
    ):
        out = await coord._async_update_data()
    plans = {c["id"]: c["plan"] for c in out["ev_fleet"]}
    assert out["flexPlannedDispatches"] == DISPATCHES[:1]
    assert plans == {"T-3df0": DISPATCHES[:1], "S-409a": skoda_plan}


def _sent(send):
    return [
        (c.args[1], "SUSPEND" if c.args[2] else "UNSUSPEND")
        for c in send.await_args_list
    ]


# ── _chosen_first ───────────────────────────────────────────────────────────


def test_no_choice_leaves_the_data_alone() -> None:
    data = {"devices": [SKODA, TESLA]}
    assert coord_mod._chosen_first(data, None) is data


def test_no_choice_leaves_a_device_without_an_id_where_it_is() -> None:
    data = {"devices": [SKODA, {"deviceType": "ELECTRIC_VEHICLES"}]}
    assert coord_mod._chosen_first(data, None) is data


def test_the_chosen_car_goes_first_and_the_rest_keep_their_order() -> None:
    data = {"devices": [SKODA, CHARGER, TESLA], "other": 1}
    out = coord_mod._chosen_first(data, "T-3df0")
    assert out == {"devices": [TESLA, SKODA, CHARGER], "other": 1}
    assert data["devices"] == [SKODA, CHARGER, TESLA]  # not changed in place


def test_a_chosen_car_that_has_gone_falls_back_to_e_ons_order() -> None:
    data = {"devices": [SKODA, TESLA]}
    assert coord_mod._chosen_first(data, "GONE") is data


@pytest.mark.parametrize("data", [{}, {"devices": None}, {"devices": []}])
def test_no_devices(data) -> None:
    assert coord_mod._chosen_first(data, "T-3df0") is data


# ── Coordinator ─────────────────────────────────────────────────────────────


async def test_the_choice_is_loaded_from_the_entry(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    assert coord.chosen_vehicle_id == "T-3df0"
    assert make_coord().chosen_vehicle_id is None


async def test_ev_vehicles_lists_only_cars(make_coord) -> None:
    coord = make_coord()
    assert coord.ev_vehicles == []
    coord.data = {"devices": [CHARGER, SKODA, TESLA]}
    assert coord.ev_vehicles == [SKODA, TESLA]


async def test_a_poll_follows_the_chosen_car(make_coord) -> None:
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "T-3df0"}
    )
    # The stored ID is DEV1, so the combined request comes back for the wrong
    # car and its dispatches are fetched again for the chosen one
    q = AsyncMock(
        side_effect=[
            {"devices": [SKODA, TESLA], "flexPlannedDispatches": []},
            {"flexPlannedDispatches": DISPATCHES[:1]},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        out = await coord._async_update_data()
    assert [d["id"] for d in out["devices"]] == ["T-3df0", "S-409a"]
    assert out["registeredKrakenflexDevice"]["krakenflexDeviceId"] == "T-3df0"
    assert q.await_args_list[1].args == (QUERY_DISPATCHES, {"deviceId": "T-3df0"})
    assert coord.device_id == "T-3df0"
    assert coord._entry.data[CONF_DEVICE_ID] == "T-3df0"


async def test_without_a_choice_a_poll_takes_e_ons_first_car(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    q = AsyncMock(
        side_effect=[
            {"devices": [SKODA, TESLA], "flexPlannedDispatches": []},
            {"flexPlannedDispatches": []},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        out = await coord._async_update_data()
    assert out["registeredKrakenflexDevice"]["krakenflexDeviceId"] == "S-409a"


async def test_a_write_goes_to_the_chosen_car(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    coord.data = coord_mod._with_legacy_keys({"devices": [TESLA, SKODA]})

    def both(soc):
        # E.ON lists the Skoda first
        skoda = _held(_week(), "S-409a")["devices"]
        tesla = _held(_week(soc=soc), "T-3df0")["devices"]
        return {"devices": skoda + tesla}

    with (
        patch.object(
            coord, "async_graphql_query", AsyncMock(side_effect=[both(100), both(85)])
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
    ):
        result = await coord.async_set_charge_preferences(target_soc=85)
    assert mutate.await_args.args[1]["input"]["deviceId"] == "T-3df0"
    assert result["vehicle_id"] == "T-3df0"


def _listed(*cars):
    """A fresh GetDevicePreferences answer listing these devices."""
    return AsyncMock(return_value={"devices": list(cars)})


async def test_choosing_a_car_stores_it_then_refreshes(make_coord) -> None:
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}

    async def poll():
        # Stored before the refresh, which doesn't hold up writes
        assert coord.chosen_vehicle_id == "T-3df0"
        assert coord._entry.data[CONF_VEHICLE_ID] == "T-3df0"
        assert not coord._prefs_lock.locked()

    query = _listed(SKODA, TESLA)
    with (
        patch.object(coord, "async_graphql_query", query),
        patch.object(coord, "async_refresh", AsyncMock(side_effect=poll)) as refresh,
    ):
        await coord.async_choose_vehicle("T-3df0")
    query.assert_awaited_once_with(QUERY_DEVICE_PREFERENCES, {"accountNumber": ACCOUNT})
    refresh.assert_awaited_once_with()
    assert coord.chosen_vehicle_id == "T-3df0"
    assert coord._entry.data[CONF_DEVICE_ID] == "T-3df0"  # its ID too


async def test_the_chosen_car_is_shown_before_the_refresh(make_coord) -> None:
    # Even if the refresh is rate limited and keeps what it holds, what's
    # shown is the chosen car, never the one before
    coord = make_coord()
    coord.data = {
        "devices": [SKODA, TESLA],
        "flexPlannedDispatches": [{"start": "a", "end": "b", "type": "SMART"}],
    }
    coord._announced_plan, coord._plan_emptied = [{"start": "a"}], True
    seen = []
    coord.async_add_listener(lambda: seen.append(coord.ev_device_id))
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, TESLA)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle("T-3df0")
    assert seen == ["T-3df0"]
    assert coord.ev_device_id == "T-3df0"
    # The Skoda's plan isn't the Tesla's: none until the refresh brings it
    assert coord.data["flexPlannedDispatches"] == []
    assert coord.data["plannedDispatches"] == []
    assert coord._announced_plan is None
    assert coord._plan_emptied is False


async def test_choosing_before_any_poll_shows_no_car_yet(make_coord) -> None:
    coord = make_coord()
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, TESLA)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle("T-3df0")
    assert coord.ev_device_id is None
    assert coord.chosen_vehicle_id == "T-3df0"


async def test_commands_share_the_choice_lock(make_coord) -> None:
    coord = make_coord()
    assert coord.command_lock is coord._prefs_lock


@pytest.mark.parametrize(
    "listed",
    [
        # Gone from E.ON since the last poll
        [SKODA],
        # Not a car
        [SKODA, {**TESLA, "deviceType": "CHARGE_POINTS"}],
        [],
    ],
)
async def test_a_car_e_on_doesnt_list_now_changes_nothing(make_coord, listed) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "S-409a"})
    coord.data = {"devices": [SKODA, TESLA]}
    with (
        patch.object(coord, "async_graphql_query", _listed(*listed)),
        patch.object(coord, "async_refresh", AsyncMock()) as refresh,
        pytest.raises(
            ServiceValidationError,
            match=r"^E\.ON Next has no car T-3df0 on this account; nothing was "
            r"changed$",
        ),
    ):
        await coord.async_choose_vehicle("T-3df0")
    assert coord.chosen_vehicle_id == "S-409a"
    assert coord._entry.data[CONF_VEHICLE_ID] == "S-409a"
    refresh.assert_not_awaited()
    assert not coord._prefs_lock.locked()


async def test_a_choice_e_on_cant_confirm_changes_nothing(make_coord) -> None:
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}
    with (
        patch.object(
            coord,
            "async_graphql_query",
            AsyncMock(side_effect=UpdateFailed("Rate limited")),
        ),
        patch.object(coord, "async_refresh", AsyncMock()) as refresh,
        pytest.raises(UpdateFailed, match="Rate limited"),
    ):
        await coord.async_choose_vehicle("T-3df0")
    assert coord.chosen_vehicle_id is None
    assert CONF_VEHICLE_ID not in coord._entry.data
    refresh.assert_not_awaited()


async def test_no_answer_at_all_changes_nothing(make_coord) -> None:
    coord = make_coord()
    with (
        patch.object(coord, "async_graphql_query", AsyncMock(return_value={})),
        pytest.raises(ServiceValidationError),
    ):
        await coord.async_choose_vehicle("T-3df0")
    assert coord.chosen_vehicle_id is None


async def test_a_choice_waits_for_a_write_under_way(make_coord) -> None:
    # A replan holds the lock across both its steps: the restore must still
    # find the car the nudge went to
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}
    query = _listed(SKODA, TESLA)
    with (
        patch.object(coord, "async_graphql_query", query),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        async with coord._prefs_lock:
            task = asyncio.create_task(coord.async_choose_vehicle("T-3df0"))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            query.assert_not_awaited()
            assert coord.chosen_vehicle_id is None
        await task
    assert coord.chosen_vehicle_id == "T-3df0"


# ── Charging history ────────────────────────────────────────────────────────


def _sessions(dev_id, start):
    car = _ev(dev_id)
    car["chargingSessions"] = {"edges": [{"node": {"start": start}}]}
    return car


HISTORY = {"devices": [_sessions("S-409a", "skoda"), _sessions("T-3df0", "tesla")]}


@pytest.mark.parametrize(
    "shown, sessions",
    [
        # The car shown, wherever E.ON lists it this time
        ([TESLA, SKODA], ["tesla"]),
        ([SKODA, TESLA], ["skoda"]),
        # A car E.ON's history doesn't list: none rather than another car's
        ([_ev("K-0001"), SKODA], []),
        # Nothing shown (E.ON briefly had no car) and several cars: none
        # rather than a guess
        ([], []),
    ],
)
async def test_history_is_the_car_shown(hass, make_coord, shown, sessions) -> None:
    coord = make_coord()
    coord.data = {"devices": shown}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value=HISTORY)):
        data = await history._async_update_data()
    assert [s["start"] for s in data["sessions"]] == sessions


@pytest.mark.parametrize("shown", [[_ev("K-0001"), SKODA], []])
async def test_each_cars_own_sessions_stay_when_the_car_shown_has_none(
    hass, make_coord, shown
) -> None:
    # The EV entities' sessions go blank rather than show another car's, but
    # each car's own Last Charging Session (fleet_sessions) still has its own
    coord = make_coord()
    coord.data = {"devices": shown}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value=HISTORY)):
        data = await history._async_update_data()
    assert data["sessions"] == []
    fleet = {
        c["id"]: [s["start"] for s in c["sessions"]] for c in data["fleet_sessions"]
    }
    assert fleet == {"S-409a": ["skoda"], "T-3df0": ["tesla"]}


async def test_history_with_no_car_shown_and_one_car_is_that_car(
    hass, make_coord
) -> None:
    coord = make_coord()
    coord.data = {"devices": []}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    one = {"devices": [_sessions("S-409a", "skoda"), CHARGER]}
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value=one)):
        data = await history._async_update_data()
    assert [s["start"] for s in data["sessions"]] == ["skoda"]


async def test_history_for_a_car_no_longer_shown_is_dropped(hass, make_coord) -> None:
    # The car changed while the history was fetched: follow_car has cleared
    # the old sessions, and they mustn't come back
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    history.data = None

    async def answer(*_):
        coord.data = {"devices": [TESLA, SKODA]}
        return HISTORY

    with patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)):
        assert await history._async_update_data() is None


async def test_history_is_fetched_again_when_the_car_changes(hass, make_coord) -> None:
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    with patch.object(history, "async_request_refresh", AsyncMock()) as refresh:
        history.follow_car()  # same car: nothing to do
        await hass.async_block_till_done()
        refresh.assert_not_awaited()

        history.data = {
            "sessions": [{"start": "skoda"}],
            "completed": {"total_kwh": 3.0, "slots": []},
        }
        seen = []
        history.async_add_listener(lambda: seen.append(history.data))
        coord.data = {"devices": [TESLA, SKODA]}
        history.follow_car()
        # The Skoda's sessions are gone before the Tesla's are fetched; the
        # account's completed slots stay
        assert seen == [{"sessions": [], "completed": {"total_kwh": 3.0, "slots": []}}]
        await hass.async_block_till_done()
        refresh.assert_awaited_once_with()

        history.follow_car()  # already fetched for this car
        await hass.async_block_till_done()
        refresh.assert_awaited_once_with()


async def test_a_switch_before_any_history_has_nothing_to_drop(
    hass, make_coord
) -> None:
    coord = make_coord()
    history = EonNextChargingHistoryCoordinator(hass, coord)
    coord.data = {"devices": [TESLA, SKODA]}
    seen = []
    history.async_add_listener(lambda: seen.append(history.data))
    with patch.object(history, "async_request_refresh", AsyncMock()) as refresh:
        history.follow_car()
        await hass.async_block_till_done()
    assert seen == []
    assert history.data is None
    refresh.assert_awaited_once_with()


# ── Select entity ───────────────────────────────────────────────────────────


def test_options_are_the_car_names() -> None:
    assert vehicle_options([SKODA, TESLA]) == {
        "Skoda Enyaq": "S-409a",
        "Tesla Model 3": "T-3df0",
    }
    assert vehicle_options([]) == {}


def test_cars_whose_ids_end_alike_get_the_whole_id() -> None:
    cars = [
        _car("AAAA1234", "Tesla"),
        _car("BBBB1234", "Tesla"),
        _car("CCCC5678", "Tesla"),
        _car("DDDD1234", "Skoda"),
    ]
    assert vehicle_options(cars) == {
        "Tesla (AAAA1234)": "AAAA1234",
        "Tesla (BBBB1234)": "BBBB1234",
        "Tesla (5678)": "CCCC5678",
        "Skoda": "DDDD1234",
    }


def test_a_car_named_like_a_label_doesnt_hide_another() -> None:
    cars = [
        _car("AAAA1111", "Tesla"),
        _car("BBBB2222", "Tesla"),
        _car("XXXX9999", "Tesla (1111)"),
    ]
    assert vehicle_options(cars) == {
        "Tesla (AAAA1111)": "AAAA1111",
        "Tesla (2222)": "BBBB2222",
        "Tesla (1111) (XXXX9999)": "XXXX9999",
    }


def test_labels_still_alike_are_numbered_by_id() -> None:
    cars = [
        _car("CCCC3333", "Tesla (AAAA1111)"),
        _car("AAAA1111", "Tesla"),
        _car("BBBB1111", "Tesla"),
    ]
    expected = {
        "Tesla (AAAA1111) #3": "CCCC3333",
        "Tesla (AAAA1111) #1": "AAAA1111",
        "Tesla (BBBB1111)": "BBBB1111",
    }
    assert vehicle_options(cars) == expected
    # The same labels whatever order E.ON lists the cars in
    assert vehicle_options(cars[::-1]) == expected


def test_cars_with_the_same_name_or_none_are_told_apart() -> None:
    cars = [
        _car("AAAA1111", "Tesla"),
        _car("BBBB2222", "Tesla"),
        {**_ev("CCCC3333"), "name": None},
    ]
    assert vehicle_options(cars) == {
        "Tesla (1111)": "AAAA1111",
        "Tesla (2222)": "BBBB2222",
        "Vehicle": "CCCC3333",
    }


def _entity(devices, chosen=None):
    coord = SimpleNamespace(
        data={"devices": devices},
        account_number="A-1",
        device_info={},
        chosen_vehicle_id=chosen,
        async_choose_vehicle=AsyncMock(),
        async_follow_automatically=AsyncMock(),
    )
    coord.ev_vehicles = [d for d in devices if d["deviceType"] == "ELECTRIC_VEHICLES"]
    coord.ev_device_id = coord.ev_vehicles[0]["id"] if coord.ev_vehicles else None
    return EonNextEVVehicleSelect(coord)


def test_select_identity() -> None:
    entity = _entity([SKODA, TESLA])
    assert entity.unique_id == "A-1_vehicle_choice"
    assert entity.name == "Vehicle Choice"
    assert entity.entity_category == "config"
    assert entity.icon == "mdi:car-multiple"


def test_select_shows_the_car_in_use() -> None:
    entity = _entity([TESLA, CHARGER, SKODA], chosen="T-3df0")
    assert entity.options == [AUTOMATIC, "Skoda Enyaq", "Tesla Model 3"]
    assert entity.current_option == "Tesla Model 3"
    assert entity.extra_state_attributes == {
        "vehicle_ids": {"Tesla Model 3": "T-3df0", "Skoda Enyaq": "S-409a"},
        "following": "Tesla Model 3",
        "chosen": True,
    }


@pytest.mark.parametrize("chosen", [None, "GONE"])
def test_automatic_unless_a_listed_car_is_pinned(chosen) -> None:
    entity = _entity([SKODA, TESLA], chosen=chosen)
    assert entity.current_option == AUTOMATIC
    assert entity.extra_state_attributes["following"] == "Skoda Enyaq"
    assert entity.extra_state_attributes["chosen"] is False


async def test_selecting_automatic_drops_the_choice() -> None:
    entity = _entity([SKODA, TESLA], chosen="T-3df0")
    await entity.async_select_option(AUTOMATIC)
    entity.coordinator.async_follow_automatically.assert_awaited_once_with()
    entity.coordinator.async_choose_vehicle.assert_not_awaited()


def test_a_car_named_like_automatic_is_told_apart() -> None:
    cars = [_car("AAAA1111", AUTOMATIC), _car("BBBB2222", "Tesla")]
    assert vehicle_options(cars) == {
        "Automatic (1111)": "AAAA1111",
        "Tesla": "BBBB2222",
    }


def test_select_without_a_car() -> None:
    entity = _entity([CHARGER])
    assert entity.options == []
    assert entity.current_option is None


async def test_selecting_a_car_chooses_it() -> None:
    entity = _entity([SKODA, TESLA])
    await entity.async_select_option("Tesla Model 3")
    entity.coordinator.async_choose_vehicle.assert_awaited_once_with("T-3df0")


async def test_selecting_an_unknown_car_changes_nothing() -> None:
    entity = _entity([SKODA, TESLA])
    with pytest.raises(
        ServiceValidationError, match=r"^No car called 'Nope'; nothing changed$"
    ):
        await entity.async_select_option("Nope")
    entity.coordinator.async_choose_vehicle.assert_not_awaited()


@pytest.mark.parametrize(("has_ev", "added"), [(True, 1), (False, 0)])
async def test_select_is_only_set_up_with_a_car(hass, has_ev, added) -> None:
    coord = SimpleNamespace(
        has_ev=has_ev, account_number="A-1", device_info={}, data={}
    )
    entry = SimpleNamespace(runtime_data=SimpleNamespace(ev=coord, offered=set()))
    add = MagicMock()
    await select_mod.async_setup_entry(hass, entry, add)
    assert add.call_count == added
    if added:
        assert isinstance(add.call_args.args[0][0], EonNextEVVehicleSelect)
        # Offered, so its device can't be deleted while it's in use
        assert entry.runtime_data.offered == {"A-1_vehicle_choice"}
    else:
        assert entry.runtime_data.offered == set()


async def test_a_rate_limited_fetch_after_a_switch_keeps_no_old_sessions(
    hass, make_coord
) -> None:
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    history.data = {
        "sessions": [{"start": "skoda"}],
        "completed": {"total_kwh": 3.0, "slots": []},
    }
    coord.data = {"devices": [TESLA, SKODA]}
    with patch.object(history, "async_request_refresh", AsyncMock()):
        history.follow_car()
        await hass.async_block_till_done()
    history._note_good_poll()
    with patch.object(
        coord,
        "async_graphql_query",
        AsyncMock(side_effect=UpdateFailed(coord_mod.RATE_LIMIT_ERROR)),
    ):
        kept = await history._async_update_data()
    assert kept == {"sessions": [], "completed": {"total_kwh": 3.0, "slots": []}}


async def test_a_poll_overtaken_by_a_choice_keeps_what_is_shown(make_coord) -> None:
    # The poll found the Skoda; while its dispatches were fetched, the Tesla
    # was chosen and shown. The Skoda's answer mustn't replace it.
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    shown = {"devices": [TESLA, SKODA], "flexPlannedDispatches": []}
    coord.data = shown

    async def answer(query, variables):
        if query == QUERY_DISPATCHES:
            coord.chosen_vehicle_id = "T-3df0"
            coord._choice = object()  # as async_choose_vehicle does
            return {"flexPlannedDispatches": DISPATCHES[:1]}
        return {"devices": [SKODA, TESLA], "flexPlannedDispatches": []}

    with (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)),
        patch.object(coord, "_sync_device_info") as sync,
    ):
        assert await coord._async_fetch() is shown
    sync.assert_not_called()


async def test_pinning_the_car_shown_keeps_its_plan(make_coord) -> None:
    # Pinning E.ON's first car, which already has smart charging, changes
    # nothing shown: its plan stays
    coord = make_coord()
    tesla = _status(TESLA, True)
    shown = {"devices": [SKODA, tesla], "flexPlannedDispatches": DISPATCHES[:1]}
    coord.data = shown
    coord._announced_plan, coord._plan_emptied = [{"start": "a"}], True
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, tesla)),
        patch.object(coord, "async_set_updated_data") as publish,
        patch.object(coord, "async_refresh", AsyncMock()) as refresh,
    ):
        await coord.async_choose_vehicle("S-409a")
    publish.assert_not_called()
    refresh.assert_awaited_once_with()
    assert coord.data is shown
    assert coord._announced_plan == [{"start": "a"}]
    assert coord._plan_emptied is True
    assert coord._entry.data[CONF_VEHICLE_ID] == "S-409a"


async def test_dispatches_are_checked_against_the_car_asked_for(make_coord) -> None:
    # An overlapping poll stored the Tesla's ID while this poll's combined
    # request was out for the Skoda: its dispatches are the Skoda's, so the
    # Tesla's are fetched rather than taking these as the Tesla's
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "T-3df0"}
    )
    coord.device_id = "S-409a"
    skoda_plan = [{"start": "s", "end": "e", "type": "SMART"}]

    async def answer(query, variables):
        if query == QUERY_DISPATCHES:
            assert variables == {"deviceId": "T-3df0"}
            return {"flexPlannedDispatches": DISPATCHES[:1]}
        assert variables["deviceId"] == "S-409a"
        coord.device_id = "T-3df0"
        return {"devices": [SKODA, TESLA], "flexPlannedDispatches": skoda_plan}

    with patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)):
        data = await coord._async_fetch()
    assert data["flexPlannedDispatches"] == DISPATCHES[:1]


async def test_choosing_another_car_stores_its_id(make_coord) -> None:
    # Waiting for a plan after a write compares the car written to with the
    # stored ID, so it must be the chosen car even if the refresh fails
    coord = make_coord()
    coord.data = {"devices": [SKODA, TESLA]}
    coord.device_id = "S-409a"
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, TESLA)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle("T-3df0")
    assert coord.device_id == "T-3df0"
    assert coord._entry.data[CONF_DEVICE_ID] == "T-3df0"


async def test_an_overtaken_poll_leaves_the_stored_id(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = {"devices": [TESLA, SKODA]}
    coord.device_id = None

    async def answer(query, variables):
        if query == QUERY_DISPATCHES:
            coord.chosen_vehicle_id = "T-3df0"
            coord._choice = object()  # as async_choose_vehicle does
            coord.device_id = "T-3df0"
            return {"flexPlannedDispatches": []}
        return {"devices": [SKODA, TESLA]}

    with patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)):
        await coord._async_fetch()
    assert coord.device_id == "T-3df0"


def test_options_keep_their_order_whichever_car_is_in_use() -> None:
    # The car in use is listed first by the coordinator; select_next and
    # select_first need the same order every time
    kia = _ev("K-0001")
    kia["name"] = "Kia EV6"
    orders = [[TESLA, SKODA, kia], [SKODA, kia, TESLA], [kia, TESLA, SKODA]]
    assert {tuple(_entity(cars).options) for cars in orders} == {
        (AUTOMATIC, "Kia EV6", "Skoda Enyaq", "Tesla Model 3")
    }


# ── Handing smart charging to the chosen car ────────────────────────────────


def _status(car, suspended):
    return {**car, "status": {**car["status"], "isSuspended": suspended}}


async def _choose(coord, vehicle_id, *listed):
    with (
        patch.object(coord, "async_graphql_query", _listed(*listed)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle(vehicle_id)


async def test_choosing_a_car_suspends_the_other_then_resumes_it(
    make_coord, smart_control
) -> None:
    # As tested against E.ON on 15 Dec 2026: E.ON plans only for the car
    # whose smart charging isn't suspended
    coord = make_coord()
    coord.data = {"devices": [TESLA, SKODA]}
    await _choose(coord, "S-409a", _status(TESLA, False), CHARGER, _status(SKODA, True))
    assert _sent(smart_control) == [("T-3df0", "SUSPEND"), ("S-409a", "UNSUSPEND")]
    assert coord.chosen_vehicle_id == "S-409a"


async def test_only_what_needs_changing_is_sent(make_coord, smart_control) -> None:
    coord = make_coord()
    coord.data = {"devices": [TESLA, SKODA]}
    await _choose(coord, "S-409a", _status(TESLA, True), _status(SKODA, False))
    assert _sent(smart_control) == []
    assert coord.chosen_vehicle_id == "S-409a"


async def test_a_car_whose_state_is_unsaid_is_sent_the_change(
    make_coord, smart_control
) -> None:
    coord = make_coord()
    tesla, skoda = {**TESLA, "status": None}, {**SKODA}
    del skoda["status"]
    await _choose(coord, "S-409a", tesla, skoda)
    assert _sent(smart_control) == [("T-3df0", "SUSPEND"), ("S-409a", "UNSUSPEND")]


async def test_every_other_car_is_suspended_before_the_resume(
    make_coord, smart_control
) -> None:
    kia = _status(_car("K-0001", "Kia EV6"), False)
    coord = make_coord()
    await _choose(coord, "S-409a", _status(TESLA, False), _status(SKODA, True), kia)
    assert _sent(smart_control) == [
        ("T-3df0", "SUSPEND"),
        ("K-0001", "SUSPEND"),
        ("S-409a", "UNSUSPEND"),
    ]


async def test_a_lone_car_is_left_as_it_is(make_coord, smart_control) -> None:
    coord = make_coord()
    await _choose(coord, "S-409a", CHARGER, _status(SKODA, True))
    assert _sent(smart_control) == []
    assert coord.chosen_vehicle_id == "S-409a"


async def test_the_hand_over_is_sent_through_the_mutation(make_coord) -> None:
    coord = make_coord()
    with patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutation:
        await REAL_SEND(coord, "T-3df0", True)
        await REAL_SEND(coord, "S-409a", False)
    assert mutation.await_args_list == [
        call(MUTATION_SMART_CONTROL, {"deviceId": "T-3df0", "action": "SUSPEND"}),
        call(MUTATION_SMART_CONTROL, {"deviceId": "S-409a", "action": "UNSUSPEND"}),
    ]


def _refusing(*refused):
    """A send that E.ON refuses for these (device, action) steps."""

    async def send(_coord, device_id, suspend):
        action = "SUSPEND" if suspend else "UNSUSPEND"
        if (device_id, action) in refused:
            raise UpdateFailed(f"refused {action} {device_id}")

    return send


@pytest.mark.parametrize(
    "error", [UpdateFailed("Rate limited"), aiohttp.ClientError("down"), TimeoutError()]
)
async def test_a_refused_resume_puts_the_other_car_back_and_chooses_nothing(
    make_coord, smart_control, error
) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    coord.data = {"devices": [TESLA, SKODA]}

    async def send(_coord, device_id, suspend):
        if not suspend and device_id == "S-409a":
            raise error

    smart_control.side_effect = send
    with (
        patch.object(
            coord,
            "async_graphql_query",
            _listed(_status(TESLA, False), _status(SKODA, True)),
        ),
        patch.object(coord, "async_refresh", AsyncMock()) as refresh,
        pytest.raises(
            HomeAssistantError,
            match=r"^Couldn't switch E\.ON smart charging to car S-409a: .*; "
            r"nothing was changed$",
        ),
    ):
        await coord.async_choose_vehicle("S-409a")
    # The refused resume is put back too: E.ON may have made it before the
    # answer was lost
    assert _sent(smart_control) == [
        ("T-3df0", "SUSPEND"),
        ("S-409a", "UNSUSPEND"),
        ("S-409a", "SUSPEND"),
        ("T-3df0", "UNSUSPEND"),
    ]
    assert coord.chosen_vehicle_id == "T-3df0"
    assert coord._entry.data[CONF_VEHICLE_ID] == "T-3df0"
    assert coord.ev_device_id == "T-3df0"
    refresh.assert_awaited_once_with()  # what's shown may be half done
    assert not coord._prefs_lock.locked()


async def test_steps_are_undone_newest_first(make_coord, smart_control) -> None:
    kia = _status(_car("K-0001", "Kia EV6"), False)
    smart_control.side_effect = _refusing(("S-409a", "UNSUSPEND"))
    coord = make_coord()
    with pytest.raises(HomeAssistantError, match="nothing was changed$"):
        await _choose(coord, "S-409a", _status(TESLA, False), kia, _status(SKODA, True))
    assert _sent(smart_control)[3:] == [
        ("S-409a", "SUSPEND"),
        ("K-0001", "UNSUSPEND"),
        ("T-3df0", "UNSUSPEND"),
    ]
    assert coord.chosen_vehicle_id is None


async def test_a_refused_first_step_sends_nothing_more(
    make_coord, smart_control
) -> None:
    smart_control.side_effect = _refusing(("T-3df0", "SUSPEND"))
    coord = make_coord()
    with pytest.raises(
        HomeAssistantError, match=r": refused SUSPEND T-3df0; nothing was changed$"
    ):
        await _choose(coord, "S-409a", _status(TESLA, False), _status(SKODA, True))
    assert _sent(smart_control) == [("T-3df0", "SUSPEND"), ("T-3df0", "UNSUSPEND")]


async def test_an_undo_that_fails_says_so_and_tries_the_rest(
    make_coord, smart_control, caplog
) -> None:
    kia = _status(_car("K-0001", "Kia EV6"), False)
    smart_control.side_effect = _refusing(
        ("S-409a", "UNSUSPEND"), ("K-0001", "UNSUSPEND")
    )
    coord = make_coord()
    with pytest.raises(
        HomeAssistantError,
        match=r"; E\.ON may have smart charging suspended on the wrong car: check "
        r"each car's Smart Charging switch$",
    ):
        await _choose(coord, "S-409a", _status(TESLA, False), kia, _status(SKODA, True))
    # The Kia's undo failed; the Tesla's was still sent
    assert _sent(smart_control)[-1] == ("T-3df0", "UNSUSPEND")
    assert caplog.messages == [
        "Couldn't put smart charging back on car K-0001: refused UNSUSPEND K-0001"
    ]
    assert coord.chosen_vehicle_id is None


async def test_a_car_whose_state_was_unsaid_isnt_resumed_by_the_rollback(
    make_coord, smart_control, caplog
) -> None:
    # It may have been suspended on purpose: resuming it could start charging
    unsaid = {**TESLA, "status": None}
    smart_control.side_effect = _refusing(("S-409a", "UNSUSPEND"))
    coord = make_coord()
    with pytest.raises(HomeAssistantError, match="check each car's Smart"):
        await _choose(coord, "S-409a", unsaid, _status(SKODA, True))
    assert _sent(smart_control) == [
        ("T-3df0", "SUSPEND"),
        ("S-409a", "UNSUSPEND"),
        ("S-409a", "SUSPEND"),
    ]
    assert (
        "Couldn't put smart charging back on car T-3df0: E.ON didn't say whether "
        "it was suspended before" in caplog.text
    )
    assert coord.chosen_vehicle_id is None


async def test_the_switch_over_is_shown_before_the_refresh(
    make_coord, smart_control
) -> None:
    # A rate-limited refresh mustn't leave the resumed car showing as off
    coord = make_coord()
    coord.data = {"devices": [_status(TESLA, False), CHARGER, _status(SKODA, True)]}
    await _choose(coord, "S-409a", _status(TESLA, False), _status(SKODA, True))
    shown = {
        d["id"]: d["status"]["isSuspended"]
        for d in coord.data["devices"]
        if d["deviceType"] == "ELECTRIC_VEHICLES"
    }
    assert shown == {"S-409a": False, "T-3df0": True}
    assert coord.data["devices"][0]["id"] == "S-409a"
    assert coord.data["devices"][2] is CHARGER


async def test_resuming_the_car_shown_is_shown_at_once(
    make_coord, smart_control
) -> None:
    coord = make_coord()
    plan = [{"start": "a", "end": "b", "type": "SMART"}]
    coord.data = {
        "devices": [_status(SKODA, True), _status(TESLA, True)],
        "flexPlannedDispatches": plan,
    }
    seen = []
    coord.async_add_listener(lambda: seen.append(coord.ev_device_id))
    await _choose(coord, "S-409a", _status(SKODA, True), _status(TESLA, True))
    assert _sent(smart_control) == [("S-409a", "UNSUSPEND")]
    assert seen == ["S-409a"]
    assert coord.data["devices"][0]["status"]["isSuspended"] is False
    assert coord.data["devices"][1]["status"]["isSuspended"] is True
    assert coord.data["flexPlannedDispatches"] == plan  # same car: plan kept


def test_suspension_isnt_added_to_data_without_devices() -> None:
    assert coord_mod._with_suspension({"devices": []}, {"T": True}) == {"devices": []}
    data = {"x": 1}
    assert coord_mod._with_suspension(data, {"T": True}) is data


async def test_the_rollback_goes_on_past_a_car_it_cant_put_back(
    make_coord, smart_control, caplog
) -> None:
    unsaid = {**_car("K-0001", "Kia EV6"), "status": {"isSuspended": None}}
    smart_control.side_effect = _refusing(("S-409a", "UNSUSPEND"))
    coord = make_coord()
    with pytest.raises(HomeAssistantError, match="check each car's Smart"):
        await _choose(
            coord, "S-409a", _status(TESLA, False), unsaid, _status(SKODA, True)
        )
    # Reversed: the Skoda, the Kia (left alone), then the Tesla still put back
    assert _sent(smart_control)[3:] == [
        ("S-409a", "SUSPEND"),
        ("T-3df0", "UNSUSPEND"),
    ]
    assert caplog.messages == [
        "Couldn't put smart charging back on car K-0001: E.ON didn't say whether "
        "it was suspended before"
    ]


@pytest.mark.parametrize(
    ("tried", "refused", "expected"),
    [
        ([("T-3df0", True, False)], (), True),
        ([("T-3df0", True, None)], (), False),
        ([("T-3df0", True, False)], (("T-3df0", "UNSUSPEND"),), False),
    ],
)
async def test_the_rollback_says_exactly_whether_all_were_put_back(
    make_coord, smart_control, tried, refused, expected
) -> None:
    smart_control.side_effect = _refusing(*refused)
    coord = make_coord()
    assert await coord._restore_smart_control(tried) is expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({"isSuspended": True}, True),
        ({"isSuspended": False}, False),
        ({"isSuspended": "true"}, None),
        ({"isSuspended": 1}, None),
        ({}, None),
        (None, None),
    ],
)
def test_is_suspended(status, expected) -> None:
    assert coord_mod._is_suspended({"status": status}) is expected


def test_suspension_keeps_the_rest_of_the_status() -> None:
    data = {"devices": [_status(TESLA, False), CHARGER]}
    out = coord_mod._with_suspension(data, {"T-3df0": True})
    assert out["devices"][0]["status"] == {
        **TESLA["status"],
        "isSuspended": True,
    }
    assert out["devices"][1] is CHARGER
    assert data["devices"][0]["status"]["isSuspended"] is False  # not in place
    no_status = {**TESLA}
    del no_status["status"]
    assert coord_mod._with_suspension({"devices": [no_status]}, {"T-3df0": True})[
        "devices"
    ][0]["status"] == {"isSuspended": True}


async def test_a_switch_over_stopped_part_way_puts_the_cars_back(
    make_coord, smart_control
) -> None:
    # Cancelled after the Tesla was suspended, before the Skoda was resumed:
    # neither car may be left suspended
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    coord.data = {"devices": [TESLA, SKODA]}
    resuming = asyncio.Event()

    async def send(_coord, device_id, suspend):
        if device_id == "S-409a" and not suspend:
            resuming.set()
            await asyncio.Event().wait()  # E.ON never answers

    smart_control.side_effect = send
    with (
        patch.object(
            coord,
            "async_graphql_query",
            _listed(_status(TESLA, False), _status(SKODA, True)),
        ),
        patch.object(coord, "async_refresh", AsyncMock()) as refresh,
    ):
        task = asyncio.create_task(coord.async_choose_vehicle("S-409a"))
        await resuming.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert _sent(smart_control) == [
        ("T-3df0", "SUSPEND"),
        ("S-409a", "UNSUSPEND"),
        ("S-409a", "SUSPEND"),
        ("T-3df0", "UNSUSPEND"),
    ]
    assert coord.chosen_vehicle_id == "T-3df0"
    refresh.assert_called_once_with()  # what's shown may be half done
    assert not coord._prefs_lock.locked()


async def test_states_read_just_now_are_shown_when_nothing_is_sent(
    make_coord, smart_control
) -> None:
    # What's held says the Skoda is suspended; E.ON says just now it isn't
    coord = make_coord()
    held = {"devices": [_status(SKODA, True), _status(TESLA, True)]}
    coord.data = held
    await _choose(coord, "S-409a", _status(SKODA, False), _status(TESLA, True))
    assert _sent(smart_control) == []
    assert coord.data is not held
    assert coord.data["devices"][0]["status"]["isSuspended"] is False


async def test_a_lone_cars_state_read_just_now_is_shown(
    make_coord, smart_control
) -> None:
    coord = make_coord()
    coord.data = {"devices": [_status(SKODA, False)]}
    await _choose(coord, "S-409a", _status(SKODA, True))
    assert _sent(smart_control) == []
    assert coord.data["devices"][0]["status"]["isSuspended"] is True


async def test_a_state_e_on_didnt_report_leaves_the_held_one(
    make_coord, smart_control
) -> None:
    coord = make_coord()
    coord.data = {"devices": [_status(SKODA, False)]}
    await _choose(coord, "S-409a", {**SKODA, "status": None})
    assert coord.data["devices"][0]["status"]["isSuspended"] is False


async def test_an_answer_that_cant_be_read_still_puts_the_cars_back(
    make_coord, smart_control
) -> None:
    # e.g. E.ON answers the resume with broken JSON
    async def send(_coord, device_id, suspend):
        if device_id == "S-409a" and not suspend:
            raise ValueError("Expecting value: line 1 column 1")

    smart_control.side_effect = send
    coord = make_coord()
    with pytest.raises(ValueError, match="^Expecting value"):
        await _choose(coord, "S-409a", _status(TESLA, False), _status(SKODA, True))
    assert _sent(smart_control) == [
        ("T-3df0", "SUSPEND"),
        ("S-409a", "UNSUSPEND"),
        ("S-409a", "SUSPEND"),
        ("T-3df0", "UNSUSPEND"),
    ]
    assert coord.chosen_vehicle_id is None


async def test_any_failure_putting_a_car_back_goes_on_to_the_next(
    make_coord, smart_control, caplog
) -> None:
    async def send(_coord, device_id, suspend):
        if device_id == "S-409a":
            raise UpdateFailed("refused") if not suspend else ValueError("unreadable")

    smart_control.side_effect = send
    coord = make_coord()
    with pytest.raises(HomeAssistantError, match="check each car's Smart"):
        await _choose(coord, "S-409a", _status(TESLA, False), _status(SKODA, True))
    assert _sent(smart_control)[-1] == ("T-3df0", "UNSUSPEND")
    assert caplog.messages == [
        "Couldn't put smart charging back on car S-409a: unreadable"
    ]


async def test_a_failed_poll_overtaken_by_a_choice_keeps_what_is_shown(
    make_coord,
) -> None:
    # The poll went out for the Skoda; the Tesla was chosen and shown while it
    # was out, then the poll failed. What the choice showed stays, available.
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    shown = {"devices": [TESLA, SKODA], "flexPlannedDispatches": []}
    coord.data = shown

    async def fail(*_):
        coord._choice = coord._refreshed_choice = object()  # a choice made
        raise UpdateFailed("Cannot connect to E.ON Next")

    with patch.object(coord, "_async_fetch", AsyncMock(side_effect=fail)):
        assert await coord._async_update_data() is shown
    assert coord._good_at is None  # not counted as a good poll


async def test_a_failed_overtaken_poll_leaves_a_failed_refresh_failed(
    make_coord,
) -> None:
    # The choice's own refresh failed first: the overtaken poll failing too
    # mustn't mark the entities available again.
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = {"devices": [TESLA, SKODA], "flexPlannedDispatches": []}
    coord.last_update_success = False

    async def fail(*_):
        coord._choice = object()
        raise UpdateFailed("Cannot connect to E.ON Next")

    with (
        patch.object(coord, "_async_fetch", AsyncMock(side_effect=fail)),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()


async def test_a_failed_poll_overtaken_by_a_failed_hand_over_still_fails(
    make_coord,
) -> None:
    # A failed hand-over replaces the choice token but no refresh follows it,
    # so the poll's failure is judged as any other.
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = {"devices": [TESLA, SKODA], "flexPlannedDispatches": []}

    async def fail(*_):
        coord._choice = object()  # as a failed hand-over does
        raise UpdateFailed("Cannot connect to E.ON Next")

    with (
        patch.object(coord, "_async_fetch", AsyncMock(side_effect=fail)),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()


async def test_a_rate_limited_overtaken_poll_leaves_a_failed_refresh_failed(
    make_coord,
) -> None:
    # Within the rate-limit ride-out window, but the choice's refresh failed
    # already: the failure stands.
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = {"devices": [TESLA, SKODA], "flexPlannedDispatches": []}
    coord._note_good_poll()
    coord.last_update_success = False

    async def fail(*_):
        coord._choice = coord._refreshed_choice = object()
        raise UpdateFailed(coord_mod.RATE_LIMIT_ERROR)

    with (
        patch.object(coord, "_async_fetch", AsyncMock(side_effect=fail)),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()


async def test_a_rate_limited_poll_not_overtaken_is_still_ridden_out(
    make_coord,
) -> None:
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    held = {"devices": [TESLA], "flexPlannedDispatches": []}
    coord.data = held
    coord._note_good_poll()
    with patch.object(
        coord,
        "_async_fetch",
        AsyncMock(side_effect=UpdateFailed(coord_mod.RATE_LIMIT_ERROR)),
    ):
        assert await coord._async_update_data() is held


async def test_only_a_choice_that_went_through_counts_as_refreshed(
    make_coord, smart_control
) -> None:
    coord = make_coord()
    smart_control.side_effect = _refusing(("S-409a", "UNSUSPEND"))
    with pytest.raises(HomeAssistantError):
        await _choose(coord, "S-409a", _status(TESLA, False), _status(SKODA, True))
    assert coord._refreshed_choice is not coord._choice
    smart_control.side_effect = None
    await _choose(coord, "S-409a", _status(TESLA, False), _status(SKODA, True))
    assert coord._refreshed_choice is coord._choice


async def test_dropping_a_choice_counts_as_refreshed(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "S-409a"})
    with patch.object(coord, "async_refresh", AsyncMock()):
        await coord.async_follow_automatically()
    assert coord._refreshed_choice is coord._choice


async def test_a_failed_poll_not_overtaken_still_fails(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = {"devices": [TESLA], "flexPlannedDispatches": []}
    with (
        patch.object(
            coord,
            "_async_fetch",
            AsyncMock(side_effect=UpdateFailed("Cannot connect to E.ON Next")),
        ),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()


async def test_a_failed_overtaken_poll_before_any_data_still_fails(
    make_coord,
) -> None:
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = None

    async def fail(*_):
        coord._choice = object()
        raise UpdateFailed("Cannot connect to E.ON Next")

    with (
        patch.object(coord, "_async_fetch", AsyncMock(side_effect=fail)),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()


async def test_an_overtaken_answer_leaves_a_failed_refresh_failed(
    make_coord,
) -> None:
    # The choice's refresh failed before this older poll answered: the older
    # answer is dropped and the failure stands.
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = {"devices": [TESLA, SKODA], "flexPlannedDispatches": []}
    coord.last_update_success = False

    async def answer(query, variables):
        if query == QUERY_DISPATCHES:
            coord._choice = coord._refreshed_choice = object()
            return {"flexPlannedDispatches": DISPATCHES[:1]}
        return {"devices": [SKODA, TESLA], "flexPlannedDispatches": []}

    with (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)),
        pytest.raises(UpdateFailed),
    ):
        await coord._async_update_data()


async def test_a_poll_from_before_choosing_the_same_car_again_is_dropped(
    make_coord, smart_control
) -> None:
    # The Skoda is already pinned but suspended. A poll goes out, then the
    # Skoda is chosen again, which resumes it. The poll's answer (still
    # suspended) mustn't replace what the choice showed.
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "S-409a"})
    coord.data = {"devices": [_status(SKODA, True), _status(TESLA, True)]}
    choice_made = asyncio.Event()
    stale = {"devices": [_status(SKODA, True), _status(TESLA, True)]}

    async def answer(query, variables):
        if query == QUERY_DEVICE_PREFERENCES:
            return {"devices": [_status(SKODA, True), _status(TESLA, True)]}
        await choice_made.wait()
        return {**stale, "flexPlannedDispatches": []}

    with (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answer)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        poll = asyncio.create_task(coord._async_fetch())
        await asyncio.sleep(0)
        await coord.async_choose_vehicle("S-409a")
        shown = coord.data
        choice_made.set()
        assert await poll is shown
    assert _sent(smart_control) == [("S-409a", "UNSUSPEND")]
    assert shown["devices"][0]["status"]["isSuspended"] is False


async def test_every_choice_overtakes_polls_sent_before_it(
    make_coord, smart_control
) -> None:
    coord = make_coord()
    seen = []
    for _ in range(3):
        await _choose(coord, "S-409a", _status(SKODA, False), _status(TESLA, True))
        seen.append(coord._choice)
    assert len({id(c) for c in seen}) == 3


async def test_a_failed_hand_over_overtakes_polls_sent_before_it(
    make_coord, smart_control
) -> None:
    smart_control.side_effect = _refusing(("S-409a", "UNSUSPEND"))
    coord = make_coord()
    before = coord._choice
    with pytest.raises(HomeAssistantError):
        await _choose(coord, "S-409a", _status(TESLA, False), _status(SKODA, True))
    assert coord._choice is not before


async def test_a_car_e_on_doesnt_list_overtakes_no_poll(make_coord) -> None:
    coord = make_coord()
    before = coord._choice
    with pytest.raises(ServiceValidationError):
        await _choose(coord, "GONE", _status(TESLA, False), _status(SKODA, True))
    assert coord._choice is before


async def test_putting_the_cars_back_isnt_cut_short_by_a_cancel(
    make_coord, smart_control
) -> None:
    # Cancelled again while the cars are being put back: they're still all
    # put back, the lock is held till then, and the cancel is passed on
    coord = make_coord()
    restoring, go_on = asyncio.Event(), asyncio.Event()

    async def send(_coord, device_id, suspend):
        if device_id == "S-409a" and not suspend:
            raise UpdateFailed("refused")
        if device_id == "S-409a":  # putting the Skoda back
            restoring.set()
            await go_on.wait()

    smart_control.side_effect = send
    with (
        patch.object(
            coord,
            "async_graphql_query",
            _listed(_status(TESLA, False), _status(SKODA, True)),
        ),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        task = asyncio.create_task(coord.async_choose_vehicle("S-409a"))
        await restoring.wait()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()  # twice: still not cut short
        await asyncio.sleep(0)
        assert coord._prefs_lock.locked()
        assert not task.done()
        go_on.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert _sent(smart_control)[-1] == ("T-3df0", "UNSUSPEND")
    assert not coord._prefs_lock.locked()


async def test_putting_the_cars_back_uncancelled_gives_its_answer(
    make_coord, smart_control
) -> None:
    coord = make_coord()
    assert await coord._restore_uninterrupted([("T-3df0", True, False)]) is True
    assert await coord._restore_uninterrupted([("T-3df0", True, None)]) is False


async def test_an_overtaken_poll_finding_no_car_keeps_the_chosen_id(
    make_coord, smart_control
) -> None:
    # A poll out before the choice comes back "no device": it's dropped, and
    # mustn't clear the ID the choice stored
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    coord.data = {"devices": [_status(TESLA, False), _status(SKODA, True)]}
    asked, choice_made = asyncio.Event(), asyncio.Event()

    async def query_ev(with_dispatches, variables):
        asked.set()
        await choice_made.wait()
        raise UpdateFailed(f"GraphQL errors: {coord_mod.NO_DEVICE_ERROR}")

    with patch.object(coord, "_async_query_ev", side_effect=query_ev):
        coord.device_id = None
        poll = asyncio.create_task(coord._async_fetch())
        await asked.wait()
        await _choose(coord, "S-409a", _status(TESLA, False), _status(SKODA, True))
        assert coord.device_id == "S-409a"
        shown = coord.data
        choice_made.set()
        assert await poll is shown
    assert coord.device_id == "S-409a"


# ── Automatic ───────────────────────────────────────────────────────────────


def _state(car, state):
    return {**car, "status": {**car["status"], "currentState": state}}


IN_PROGRESS, OFF_CABLE = "SMART_CONTROL_IN_PROGRESS", "SMART_CONTROL_NOT_AVAILABLE"


@pytest.mark.parametrize(
    ("devices", "chosen", "shown", "expected"),
    [
        # A pinned car E.ON lists wins over the car it can smart charge
        ([TESLA, _state(SKODA, IN_PROGRESS)], "T-3df0", None, "T-3df0"),
        # Automatic: the one car E.ON can smart charge now
        ([TESLA, _state(SKODA, IN_PROGRESS)], None, "T-3df0", "S-409a"),
        ([TESLA, _state(SKODA, "BOOSTING")], None, None, "S-409a"),
        # A pinned car E.ON no longer lists is Automatic too
        ([TESLA, _state(SKODA, IN_PROGRESS)], "GONE", "T-3df0", "S-409a"),
        # None it is managing, or more than one: stay on the car shown.
        # Capable (could be controlled) isn't managed
        (
            [_state(TESLA, OFF_CABLE), _state(SKODA, OFF_CABLE)],
            None,
            "S-409a",
            "S-409a",
        ),
        ([TESLA, SKODA], None, "S-409a", "S-409a"),
        ([_state(TESLA, OFF_CABLE), SKODA], None, "T-3df0", "T-3df0"),
        (
            [_state(TESLA, IN_PROGRESS), _state(SKODA, "BOOSTING")],
            None,
            "S-409a",
            "S-409a",
        ),
        ([_state(TESLA, OFF_CABLE), _state(SKODA, IN_PROGRESS)], None, None, "S-409a"),
        # No status, and a charger in a managed state, don't count
        (
            [{**TESLA, "status": None}, _state(SKODA, IN_PROGRESS)],
            None,
            "T-3df0",
            "S-409a",
        ),
        ([{**CHARGER, "status": {"currentState": IN_PROGRESS}}], None, None, None),
        ([], "T-3df0", "S-409a", "S-409a"),
    ],
)
def test_car_to_follow(devices, chosen, shown, expected) -> None:
    assert coord_mod._car_to_follow({"devices": devices}, chosen, shown) == expected


def test_car_to_follow_without_devices() -> None:
    assert coord_mod._car_to_follow({}, None, "S-409a") == "S-409a"


async def test_automatic_follows_the_car_e_on_is_smart_charging(make_coord) -> None:
    # E.ON lists the Tesla first, but it's the Skoda it is charging
    coord = make_coord(data={**BASE_DATA, "token_expiry": 2**40})
    skoda = _state(SKODA, IN_PROGRESS)
    q = AsyncMock(
        side_effect=[
            {"devices": [TESLA, skoda], "flexPlannedDispatches": []},
            {"flexPlannedDispatches": DISPATCHES[:1]},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        out = await coord._async_update_data()
    assert [d["id"] for d in out["devices"]] == ["S-409a", "T-3df0"]
    assert q.await_args_list[1].args == (QUERY_DISPATCHES, {"deviceId": "S-409a"})
    assert out["flexPlannedDispatches"] == DISPATCHES[:1]
    assert coord.device_id == "S-409a"


async def test_automatic_stays_on_the_car_shown_once_unplugged(make_coord) -> None:
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_DEVICE_ID: "S-409a"}
    )
    both = [_state(TESLA, OFF_CABLE), _state(SKODA, OFF_CABLE)]
    q = AsyncMock(return_value={"devices": both, "flexPlannedDispatches": []})
    with patch.object(coord, "async_graphql_query", q):
        out = await coord._async_update_data()
    assert out["devices"][0]["id"] == "S-409a"
    q.assert_awaited_once()  # the combined request was for the car kept
    assert coord.device_id == "S-409a"


async def test_automatic_writes_go_to_the_car_shown(make_coord) -> None:
    # The preferences answer has no smart-control states: E.ON listing the
    # Tesla first mustn't send the Skoda's settings to it
    coord = make_coord(data={**BASE_DATA, CONF_DEVICE_ID: "S-409a"})
    coord.data = coord_mod._with_legacy_keys({"devices": [SKODA, TESLA]})

    def both(soc):
        tesla = _held(_week(), "T-3df0")["devices"]
        skoda = _held(_week(soc=soc), "S-409a")["devices"]
        return {"devices": tesla + skoda}

    with (
        patch.object(
            coord, "async_graphql_query", AsyncMock(side_effect=[both(100), both(85)])
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
    ):
        result = await coord.async_set_charge_preferences(target_soc=85)
    assert mutate.await_args.args[1]["input"]["deviceId"] == "S-409a"
    assert result["vehicle_id"] == "S-409a"


async def test_following_automatically_drops_the_choice(
    make_coord, smart_control
) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    choice = coord._choice

    async def poll():
        # Stored before the refresh, which doesn't hold up writes
        assert coord.chosen_vehicle_id is None
        assert CONF_VEHICLE_ID not in coord._entry.data
        assert not coord._prefs_lock.locked()

    with (
        patch.object(coord, "async_graphql_query", AsyncMock()) as query,
        patch.object(coord, "async_refresh", AsyncMock(side_effect=poll)) as refresh,
    ):
        await coord.async_follow_automatically()
    refresh.assert_awaited_once_with()
    query.assert_not_awaited()
    smart_control.assert_not_awaited()  # every car's smart charging left alone
    assert coord._choice is not choice  # polls sent before it are overtaken
    assert coord._entry.data[CONF_DEVICE_ID] == BASE_DATA[CONF_DEVICE_ID]


async def test_following_automatically_again_changes_nothing(make_coord) -> None:
    coord = make_coord()
    choice, data = coord._choice, coord._entry.data
    with patch.object(coord, "async_refresh", AsyncMock()) as refresh:
        await coord.async_follow_automatically()
    refresh.assert_not_awaited()
    assert coord._choice is choice
    assert coord._entry.data is data


async def test_following_automatically_waits_for_a_write_under_way(
    make_coord,
) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    with patch.object(coord, "async_refresh", AsyncMock()):
        async with coord._prefs_lock:
            task = asyncio.ensure_future(coord.async_follow_automatically())
            await asyncio.sleep(0)
            assert coord.chosen_vehicle_id == "T-3df0"
        await task
    assert coord.chosen_vehicle_id is None


async def test_a_pinned_car_e_on_no_longer_lists_is_forgotten(make_coord) -> None:
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "GONE"}
    )
    q = AsyncMock(
        side_effect=[
            {"devices": [TESLA, SKODA], "flexPlannedDispatches": []},
            {"flexPlannedDispatches": []},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
    # Back to Automatic for good: it isn't pinned again if E.ON lists it again
    assert coord.chosen_vehicle_id is None
    assert CONF_VEHICLE_ID not in coord._entry.data


@pytest.mark.parametrize("devices", [[], [CHARGER]])
async def test_a_pin_is_kept_through_an_answer_with_no_car(make_coord, devices) -> None:
    # E.ON briefly lists no car while it switches car
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "T-3df0"}
    )
    q = AsyncMock(return_value={"devices": devices, "flexPlannedDispatches": []})
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
    assert coord.chosen_vehicle_id == "T-3df0"
    assert coord._entry.data[CONF_VEHICLE_ID] == "T-3df0"


async def test_a_listed_pin_is_kept(make_coord) -> None:
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "T-3df0"}
    )
    q = AsyncMock(
        side_effect=[
            {"devices": [SKODA, TESLA], "flexPlannedDispatches": []},
            {"flexPlannedDispatches": []},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
    assert coord.chosen_vehicle_id == "T-3df0"


async def test_a_read_for_a_car_stays_on_it_while_listed(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_DEVICE_ID: "S-409a"})
    listed = {"devices": [SKODA, TESLA]}
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value=listed)):
        stays = await coord._async_read_preferences("T-3df0")
        gone = await coord._async_read_preferences("GONE")
        followed = await coord._async_read_preferences()
    assert stays["devices"][0]["id"] == "T-3df0"
    assert gone["devices"][0]["id"] == "S-409a"  # the car followed
    assert followed["devices"][0]["id"] == "S-409a"


def _two_cars_held(make_coord, socs, moves_to=None):
    """A coordinator on Automatic showing the Skoda, and a fake E.ON holding
    each car's target (socs), listing the Tesla first. After the first write,
    Automatic moves to moves_to, as a poll finding E.ON managing it would.
    """
    coord = make_coord(data={**BASE_DATA, CONF_DEVICE_ID: "S-409a"})
    coord.data = coord_mod._with_legacy_keys({"devices": [SKODA, TESLA]})
    sent = []

    async def query(q, variables=None):
        assert q == QUERY_DEVICE_PREFERENCES
        return {
            "devices": [
                *_held(_week(soc=socs["T-3df0"]), "T-3df0")["devices"],
                *_held(_week(soc=socs["S-409a"]), "S-409a")["devices"],
            ]
        }

    async def mutate(_q, variables):
        car = variables["input"]["deviceId"]
        socs[car] = variables["input"]["schedules"][0]["max"]
        sent.append((car, socs[car]))
        if moves_to:
            coord.device_id = moves_to

    patches = (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=query)),
        patch.object(coord, "async_graphql_mutation", AsyncMock(side_effect=mutate)),
        patch.object(coord, "async_request_refresh", AsyncMock()),
    )
    return coord, sent, patches


async def test_a_replan_stays_on_its_car_when_automatic_moves(make_coord) -> None:
    socs = {"T-3df0": 60, "S-409a": 100}
    coord, sent, (p1, p2, p3) = _two_cars_held(make_coord, socs, moves_to="T-3df0")
    with p1, p2, p3:
        result = await coord.async_replan()
    # The nudge and the restore both went to the Skoda; the Tesla is untouched
    assert sent == [("S-409a", 95), ("S-409a", 100)]
    assert socs == {"T-3df0": 60, "S-409a": 100}
    assert result["vehicle_id"] == "S-409a"


async def test_a_write_is_confirmed_on_its_car_when_automatic_moves(
    make_coord,
) -> None:
    socs = {"T-3df0": 60, "S-409a": 100}
    coord, sent, (p1, p2, p3) = _two_cars_held(make_coord, socs, moves_to="T-3df0")
    with p1, p2, p3:
        result = await coord.async_set_charge_preferences(target_soc=85)
    assert sent == [("S-409a", 85)]
    assert result["vehicle_id"] == "S-409a"


async def test_a_choice_missing_from_a_newer_poll_is_shown_as_e_on_listed_it(
    make_coord,
) -> None:
    # A poll landed during the choice without the Tesla: show the Tesla as
    # E.ON listed it for the choice, never the Skoda's settings under its ID
    coord = make_coord()
    coord.data = coord_mod._with_legacy_keys({"devices": [SKODA, CHARGER]})
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, TESLA)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle("T-3df0")
    assert [d["id"] for d in coord.data["devices"]] == ["T-3df0", "S-409a", "CP1"]
    assert coord.ev_device_id == "T-3df0"


async def test_a_pinned_cars_change_isnt_sent_once_e_on_drops_it(make_coord) -> None:
    # E.ON stopped listing the pinned Tesla after the last poll
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    coord.data = coord_mod._with_legacy_keys({"devices": [TESLA, SKODA]})
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA)),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(
            ServiceValidationError,
            match=r"^E\.ON Next no longer lists the chosen car T-3df0, so nothing "
            r"was changed\. Choose a car \(or Automatic\) in Vehicle Choice$",
        ),
    ):
        await coord.async_set_charge_preferences(target_soc=85)
    mutate.assert_not_awaited()


async def test_automatic_keeps_its_car_through_an_answer_with_no_car(
    make_coord,
) -> None:
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_DEVICE_ID: "S-409a"}
    )
    q = AsyncMock(
        side_effect=[
            # E.ON briefly lists no car: the stored ID is cleared
            {"devices": [], "flexPlannedDispatches": []},
            # Then both, neither being charged: still the Skoda, not E.ON's first
            {"devices": [TESLA, SKODA]},
            {"flexPlannedDispatches": []},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
        assert coord.device_id is None
        out = await coord._async_update_data()
    assert out["devices"][0]["id"] == "S-409a"
    assert coord.device_id == "S-409a"


async def test_dropping_a_pin_overtakes_polls_sent_before_it(make_coord) -> None:
    coord = make_coord(
        data={**BASE_DATA, "token_expiry": 2**40, CONF_VEHICLE_ID: "GONE"}
    )
    choice = coord._choice
    q = AsyncMock(
        side_effect=[
            {"devices": [TESLA, SKODA], "flexPlannedDispatches": []},
            {"flexPlannedDispatches": []},
        ]
    )
    with patch.object(coord, "async_graphql_query", q):
        await coord._async_update_data()
    assert coord._choice is not choice


async def test_a_pin_dropped_while_a_write_reads_still_refuses_it(make_coord) -> None:
    # A poll drops the pin while the write's read is out, and E.ON lists only
    # the Skoda: the Tesla's change mustn't go to the Skoda
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    coord.data = coord_mod._with_legacy_keys({"devices": [TESLA, SKODA]})

    async def query(*_):
        coord._forget_choice()
        return {"devices": [SKODA]}

    with (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=query)),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(ServiceValidationError, match="no longer lists the chosen car"),
    ):
        await coord.async_set_charge_preferences(target_soc=85)
    mutate.assert_not_awaited()


async def test_a_chosen_car_is_shown_with_its_settings_read_just_now(
    make_coord,
) -> None:
    coord = make_coord()
    old = _held(_week(soc=100), "T-3df0")["devices"][0]
    new = _held(_week(soc=80), "T-3df0")["devices"][0]
    coord.data = coord_mod._with_legacy_keys({"devices": [SKODA, old]})
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, new)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle("T-3df0")
    shown = coord.data["devices"][0]
    assert shown["id"] == "T-3df0"
    assert shown["preferences"] == new["preferences"]


async def test_a_chosen_car_is_shown_with_its_state_read_just_now(
    make_coord,
) -> None:
    # Held from the last poll as off the cable; read just now, E.ON is smart
    # charging it. Fields only a full poll reads are kept.
    coord = make_coord()
    old = {**TESLA, "status": {**TESLA["status"], "currentState": OFF_CABLE, "x": 1}}
    new = _state(TESLA, IN_PROGRESS)
    coord.data = coord_mod._with_legacy_keys({"devices": [SKODA, old]})
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, new)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle("T-3df0")
    status = coord.data["devices"][0]["status"]
    assert status["currentState"] == IN_PROGRESS
    assert status["x"] == 1


def test_the_preferences_read_asks_for_each_cars_state() -> None:
    assert "status { isSuspended currentState }" in QUERY_DEVICE_PREFERENCES


async def test_automatic_writes_go_to_a_car_e_on_took_on_since_the_poll(
    make_coord,
) -> None:
    # Shown: the Skoda. Since the last poll E.ON has started charging the Tesla
    coord = make_coord(data={**BASE_DATA, CONF_DEVICE_ID: "S-409a"})
    coord.data = coord_mod._with_legacy_keys({"devices": [SKODA, TESLA]})

    def both(soc):
        skoda = _held(_week(), "S-409a")["devices"][0]
        tesla = _held(_week(soc=soc), "T-3df0")["devices"][0]
        tesla["status"] = {"isSuspended": False, "currentState": IN_PROGRESS}
        return {"devices": [skoda, tesla]}

    with (
        patch.object(
            coord, "async_graphql_query", AsyncMock(side_effect=[both(100), both(85)])
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
    ):
        result = await coord.async_set_charge_preferences(target_soc=85)
    assert mutate.await_args.args[1]["input"]["deviceId"] == "T-3df0"
    assert result["vehicle_id"] == "T-3df0"
    # A check for the car shown is refused: E.ON is on the other car now
    with (
        patch.object(coord, "async_graphql_query", AsyncMock(return_value=both(85))),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(ServiceValidationError),
    ):
        await coord.async_set_charge_preferences(
            target_soc=80, expected_vehicle_id="S-409a"
        )
    mutate.assert_not_awaited()


async def test_every_forgotten_pin_overtakes_polls_sent_before_it(make_coord) -> None:
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    coord._forget_choice()
    between = coord._choice  # a poll sent between two drops of the pin
    coord.chosen_vehicle_id = "S-409a"
    coord._forget_choice()
    assert coord._choice is not between


async def test_forgetting_a_pin_the_entry_doesnt_hold_is_fine(make_coord) -> None:
    coord = make_coord()
    coord.chosen_vehicle_id = "T-3df0"  # held, though not stored
    coord._forget_choice()
    assert coord.chosen_vehicle_id is None
    assert CONF_VEHICLE_ID not in coord._entry.data


async def test_a_chosen_car_already_held_keeps_what_the_poll_had(make_coord) -> None:
    # The preferences read lists fewer fields than a poll: a car already held
    # keeps the poll's (make, model, alerts) and takes the fresh preferences
    coord = make_coord()
    polled = {**TESLA, "make": "Tesla", "model": "Model 3"}
    coord.data = coord_mod._with_legacy_keys({"devices": [SKODA, polled]})
    with (
        patch.object(coord, "async_graphql_query", _listed(SKODA, TESLA)),
        patch.object(coord, "async_refresh", AsyncMock()),
    ):
        await coord.async_choose_vehicle("T-3df0")
    shown = coord.data["devices"][0]
    assert (shown["id"], shown["make"], shown["model"]) == (
        "T-3df0",
        "Tesla",
        "Model 3",
    )


@pytest.mark.parametrize("error", [UpdateFailed("refused"), ValueError("unreadable")])
async def test_a_rollback_cancelled_once_done_still_reads_e_on_again(
    make_coord, smart_control, error
) -> None:
    # _restore_uninterrupted finishes putting the cars back, then passes on a
    # cancel that came meanwhile: the refresh must still be asked for
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    coord.data = {"devices": [TESLA, SKODA]}
    smart_control.side_effect = error
    with (
        patch.object(
            coord,
            "async_graphql_query",
            _listed(_status(TESLA, False), _status(SKODA, True)),
        ),
        patch.object(
            coord,
            "_restore_uninterrupted",
            AsyncMock(side_effect=asyncio.CancelledError),
        ),
        patch.object(coord, "async_refresh", AsyncMock()) as refresh,
        pytest.raises(asyncio.CancelledError),
    ):
        await coord.async_choose_vehicle("S-409a")
    await asyncio.sleep(0)
    refresh.assert_awaited_once_with()


async def test_history_with_no_car_shown_is_the_pinned_car(hass, make_coord) -> None:
    # E.ON briefly listed no car, the Tesla is still pinned, and the history
    # lists only the Skoda: no sessions rather than the Skoda's
    coord = make_coord(data={**BASE_DATA, CONF_VEHICLE_ID: "T-3df0"})
    coord.data = {"devices": []}
    history = EonNextChargingHistoryCoordinator(hass, coord)
    only_skoda = {"devices": [_sessions("S-409a", "skoda")]}
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value=only_skoda)):
        data = await history._async_update_data()
    assert data["sessions"] == []
    # And the pinned car's own sessions when the history lists it
    with patch.object(coord, "async_graphql_query", AsyncMock(return_value=HISTORY)):
        data = await history._async_update_data()
    assert [s["start"] for s in data["sessions"]] == ["tesla"]
