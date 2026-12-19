"""Tests for confirmed preference writes, change events and the two actions.

E.ON can accept a change to the target charge or ready-by time and still not
keep it (it has reset a car to its own defaults of 80% by 08:00 minutes after a
write). So every write is read back, a change made outside Home Assistant is
reported as an event, and E.ON is read fresh before every write rather than
trusting a poll that may be stale: a value that isn't being changed is sent back
as E.ON holds it now, and the event's previous values are E.ON's own. The
set_charge_preferences and replan actions go through the same path.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import time as dt_time
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

import pytest
import voluptuous as vol
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)
from test_auth_and_coordinator import ACCOUNT, _ev, make_coord  # noqa: F401

import custom_components.eon_next_home as integration
from custom_components.eon_next_home import coordinator as coord_mod
from custom_components.eon_next_home.const import (
    DOMAIN,
    EVENT_PREFERENCES_CHANGED,
    MUTATION_SET_DEVICE_PREFS,
    QUERY_DEVICE_PREFERENCES,
    SERVICE_REPLAN,
    SERVICE_SET_CHARGE_PREFERENCES,
)
from custom_components.eon_next_home.coordinator import (
    CONFIRM_RETRY_DELAY,
    VehicleSwitchedError,
    describe_preferences,
    normalise_schedules,
)
from custom_components.eon_next_home.number import EonNextEVSocNumber
from custom_components.eon_next_home.time import EonNextEVReadyByTime

DAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")
SLEEP = "custom_components.eon_next_home.coordinator.asyncio.sleep"


def _week(time="04:00:00", soc=100.0):
    """Seven identical days, in E.ON's own format ("HH:MM:SS", float %)."""
    return [{"dayOfWeek": d, "time": time, "max": soc} for d in DAYS]


def _held(schedules, dev_id="DEV1"):
    """A GetDevicePreferences answer."""
    return {
        "devices": [
            {
                "id": dev_id,
                "name": "My EV",
                "deviceType": "ELECTRIC_VEHICLES",
                "preferences": {"schedules": schedules},
            }
        ]
    }


def _coord_with(make_coord, schedules, dev_id="DEV1"):
    coord = make_coord()
    coord.data = coord_mod._with_legacy_keys(
        {"devices": [_ev(dev_id, schedules=schedules)]}
    )
    return coord


def _sent(mutate):
    """(time, max) pairs of every write, in order."""
    out = []
    for c in mutate.await_args_list:
        assert c.args[0] == MUTATION_SET_DEVICE_PREFS
        schedules = c.args[1]["input"]["schedules"]
        assert [s["dayOfWeek"] for s in schedules] == list(DAYS)
        pairs = {(s["time"], s["max"]) for s in schedules}
        assert len(pairs) == 1
        out.append(pairs.pop())
    return out


async def test_guard_pins_write_to_fresh_vehicle(make_coord):
    coord = _coord_with(make_coord, _week(), dev_id="old")
    before = _held(_week(), "intended")
    after = _held(_week(soc=85), "intended")
    with (
        patch.object(
            coord, "async_graphql_query", AsyncMock(side_effect=[before, after])
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
    ):
        await coord.async_set_charge_preferences(
            target_soc=85, expected_vehicle_id="intended"
        )
    assert mutate.await_args.args[1]["input"]["deviceId"] == "intended"


async def test_guard_rejects_other_vehicle_before_write(make_coord):
    coord = _coord_with(make_coord, _week())
    with (
        patch.object(
            coord,
            "async_graphql_query",
            AsyncMock(return_value=_held(_week(), "other")),
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(
            ServiceValidationError,
            match=r"^E\.ON Next is linked to My EV, not vehicle DEV1; nothing was changed$",
        ),
    ):
        await coord.async_set_charge_preferences(
            target_soc=85, expected_vehicle_id="DEV1"
        )
    mutate.assert_not_awaited()


@pytest.mark.parametrize(
    ("devices", "found"),
    [
        # Named by its ID when E.ON gives no name
        ([{"id": "other", "deviceType": "ELECTRIC_VEHICLES"}], "other"),
        # No car linked at all
        ([], "no vehicle"),
    ],
)
async def test_guard_names_what_eon_reports(make_coord, devices, found):
    coord = _coord_with(make_coord, _week())
    with (
        patch.object(
            coord, "async_graphql_query", AsyncMock(return_value={"devices": devices})
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(
            ServiceValidationError, match=f"is linked to {found}, not vehicle DEV1"
        ),
    ):
        await coord.async_set_charge_preferences(
            target_soc=85, expected_vehicle_id="DEV1"
        )
    mutate.assert_not_awaited()


async def test_unguarded_write_goes_to_the_car_linked_now(make_coord):
    # The last poll saw "old"; E.ON has since switched to "new"
    coord = _coord_with(make_coord, _week(), dev_id="old")
    before = _held(_week(), "new")
    after = _held(_week(soc=85), "new")
    with (
        patch.object(
            coord, "async_graphql_query", AsyncMock(side_effect=[before, after])
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
    ):
        await coord.async_set_charge_preferences(target_soc=85)
    assert mutate.await_args.args[1]["input"]["deviceId"] == "new"


async def test_a_switch_after_the_write_is_not_a_validation_error(make_coord):
    # The write went to DEV1; by the read-back E.ON has switched car
    coord = _coord_with(make_coord, _week())
    before = _held(_week())
    after = _held(_week(soc=85), "other")
    with (
        patch.object(
            coord, "async_graphql_query", AsyncMock(side_effect=[before, after])
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(HomeAssistantError) as raised,
    ):
        await coord.async_set_charge_preferences(
            target_soc=85, expected_vehicle_id="DEV1"
        )
    assert not isinstance(raised.value, ServiceValidationError)
    assert str(raised.value) == (
        "The charging preferences were sent to vehicle DEV1, but E.ON Next now "
        "reports My EV, so they couldn't be confirmed"
    )
    assert mutate.await_args.args[1]["input"]["deviceId"] == "DEV1"


async def test_replan_refuses_another_car_before_any_write(make_coord):
    coord = _coord_with(make_coord, _week())
    query = AsyncMock(return_value=_held(_week(), "other"))
    with (
        patch.object(coord, "async_graphql_query", query),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(ServiceValidationError, match="nothing was changed"),
    ):
        await coord.async_replan(expected_vehicle_id="DEV1")
    mutate.assert_not_awaited()
    # On its first look, before reading the other car's preferences as its own
    query.assert_awaited_once()


@pytest.mark.parametrize("expected", ["DEV1", None])
async def test_replan_guard_checks_again_before_restore(make_coord, expected):
    # Unguarded too: the restore never goes to a car the nudge didn't
    coord = _coord_with(make_coord, _week())
    original = _held(_week())
    nudged = _held(_week(soc=95))
    switched = _held(_week(soc=95), "other")
    with (
        patch.object(
            coord,
            "async_graphql_query",
            AsyncMock(side_effect=[original, original, nudged, switched]),
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(HomeAssistantError) as raised,
    ):
        await coord.async_replan(expected_vehicle_id=expected)
    assert _sent(mutate) == [("04:00", 95)]
    assert not isinstance(raised.value, ServiceValidationError)
    assert str(raised.value) == (
        "E.ON Next switched car part-way through re-planning, so vehicle DEV1 "
        "was left at 95%"
    )


@pytest.mark.parametrize("expected", ["DEV1", None])
async def test_replan_says_when_a_switch_follows_the_nudge(make_coord, expected):
    coord = _coord_with(make_coord, _week())
    original = _held(_week())
    switched = _held(_week(soc=95), "other")
    with (
        patch.object(
            coord,
            "async_graphql_query",
            AsyncMock(side_effect=[original, original, switched]),
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(HomeAssistantError) as raised,
    ):
        await coord.async_replan(expected_vehicle_id=expected)
    # The restore isn't attempted: it can't be sent to the right car
    assert _sent(mutate) == [("04:00", 95)]
    assert str(raised.value) == (
        "E.ON Next switched car part-way through re-planning, so vehicle DEV1 "
        "may have been left at 95%"
    )


async def test_replan_says_where_a_failed_nudge_read_back_may_leave_the_car(
    make_coord,
):
    # The nudge was sent but reading it back failed: the restore never runs
    coord = _coord_with(make_coord, _week())
    original = _held(_week())
    with (
        patch.object(
            coord,
            "async_graphql_query",
            AsyncMock(
                side_effect=[original, original, UpdateFailed("Too many requests")]
            ),
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(HomeAssistantError) as raised,
    ):
        await coord.async_replan()
    assert _sent(mutate) == [("04:00", 95)]
    assert str(raised.value) == (
        "E.ON Next may have been left at 95% while re-planning: Too many requests"
    )


async def test_replan_refused_at_the_nudge_says_nothing_changed(make_coord):
    # E.ON switched car between the first look and the nudge: nothing written
    coord = _coord_with(make_coord, _week())
    query = AsyncMock(side_effect=[_held(_week()), _held(_week(), "other")])
    with (
        patch.object(coord, "async_graphql_query", query),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(ServiceValidationError, match="nothing was changed$"),
    ):
        await coord.async_replan()
    mutate.assert_not_awaited()


@pytest.mark.parametrize("expected", ["DEV1", None])
async def test_replan_says_when_the_restore_couldnt_be_confirmed(make_coord, expected):
    coord = _coord_with(make_coord, _week())
    original = _held(_week())
    nudged = _held(_week(soc=95))
    switched = _held(_week(), "other")
    with (
        patch.object(
            coord,
            "async_graphql_query",
            AsyncMock(side_effect=[original, original, nudged, nudged, switched]),
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(HomeAssistantError) as raised,
    ):
        await coord.async_replan(expected_vehicle_id=expected)
    assert _sent(mutate) == [("04:00", 95), ("04:00", 100)]
    assert str(raised.value) == (
        "Re-planning sent vehicle DEV1 back to 100%, but E.ON Next switched car "
        "before that could be confirmed, so its target is unknown"
    )


# ── Comparing schedules ────────────────────────────────────────────────────────


def test_normalise_matches_what_was_sent_with_what_eon_answers() -> None:
    sent = [{"dayOfWeek": d, "time": "04:00", "max": 100} for d in reversed(DAYS)]
    assert normalise_schedules(sent) == normalise_schedules(_week("04:00:00", 100.0))
    assert normalise_schedules(_week())[0] == ("MONDAY", "04:00", 100)
    assert normalise_schedules(_week()) != normalise_schedules(_week("04:00:00", 95.0))


def test_normalise_drops_rows_it_cannot_place() -> None:
    rows = [
        None,
        {},
        {"dayOfWeek": "FUNDAY", "time": "01:00", "max": 1},
        {"dayOfWeek": "SUNDAY", "time": None, "max": None},
    ]
    assert normalise_schedules(rows) == (("SUNDAY", None, None),)
    assert normalise_schedules(None) == ()


def test_describe_preferences() -> None:
    assert describe_preferences(_week("08:00:00", 80.0)) == {
        "target_charge": 80,
        "ready_by": "08:00",
        "same_every_day": True,
    }
    weekend_differs = _week()[:5] + _week("09:00:00", 60.0)[5:]
    assert describe_preferences(weekend_differs) == {
        "target_charge": 100,
        "ready_by": "04:00",
        "same_every_day": False,
    }
    # Six days can't be "the same every day"
    assert describe_preferences(_week()[:6])["same_every_day"] is False
    assert describe_preferences([]) == {
        "target_charge": None,
        "ready_by": None,
        "same_every_day": False,
    }
    # Monday is the one shown, as on the entities
    monday_differs = _week("05:00:00", 90.0)[:1] + _week()[1:]
    assert describe_preferences(list(reversed(monday_differs)))["target_charge"] == 90


@pytest.mark.parametrize(
    "prefs, text",
    [
        (
            {"target_charge": 80, "ready_by": "08:00", "same_every_day": True},
            "80% by 08:00",
        ),
        (
            {"target_charge": 80, "ready_by": "08:00", "same_every_day": False},
            "80% by 08:00 (not the same every day)",
        ),
        (
            {"target_charge": 80, "ready_by": None, "same_every_day": False},
            "80% by an unknown time (not the same every day)",
        ),
        (
            {"target_charge": None, "ready_by": "08:00", "same_every_day": False},
            "an unknown charge by 08:00 (not the same every day)",
        ),
        (
            {"target_charge": None, "ready_by": None, "same_every_day": False},
            "no charging preferences",
        ),
    ],
)
def test_describe_for_humans(prefs, text) -> None:
    assert coord_mod._describe_for_humans(prefs) == text


# ── Confirmed writes ───────────────────────────────────────────────────────────


async def test_a_write_is_read_back_shown_and_announced(hass, make_coord) -> None:
    coord = _coord_with(make_coord, _week("08:00:00", 80.0))
    events = async_capture_events(hass, EVENT_PREFERENCES_CHANGED)
    query = AsyncMock(
        side_effect=[_held(_week("08:00:00", 80.0)), _held(_week("04:00:00", 100.0))]
    )
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(coord, "async_graphql_query", query),
        patch(SLEEP, AsyncMock()) as sleep,
    ):
        held = await coord.async_set_charge_preferences(100, "04:00:30")

    assert _sent(mutate) == [("04:00", 100)]
    # Read fresh before the write, even with both values given, and back after it
    assert (
        query.await_args_list
        == [call(QUERY_DEVICE_PREFERENCES, {"accountNumber": ACCOUNT})] * 2
    )
    sleep.assert_not_awaited()
    assert coord._prefs_writing == 0
    assert held == {
        "target_charge": 100,
        "ready_by": "04:00",
        "same_every_day": True,
        "vehicle_id": "DEV1",
    }
    # The entities show the confirmed values straight away, not after the next poll
    assert coord.data["vehicleChargingPreferences"]["weekdayTargetSoc"] == 100
    assert coord.data["vehicleChargingPreferences"]["weekdayTargetTime"] == "04:00"
    await hass.async_block_till_done()
    assert [e.data for e in events] == [
        {
            "config_entry_id": coord._entry.entry_id,
            "device_id": "DEV1",
            "vehicle": "My EV",
            "changed_by": "home_assistant",
            "target_charge": 100,
            "ready_by": "04:00",
            "same_every_day": True,
            "previous_target_charge": 80,
            "previous_ready_by": "08:00",
        }
    ]


async def test_a_value_left_out_comes_from_eon_now_not_the_last_poll(
    make_coord,
) -> None:
    # The last poll says 80% by 08:00, but E.ON already holds 100% by 04:00
    # (e.g. another automation changed it a moment ago). Setting only the time
    # must not send the stale 80% back.
    coord = _coord_with(make_coord, _week("08:00:00", 80.0))
    query = AsyncMock(
        side_effect=[_held(_week("04:00:00", 100.0)), _held(_week("06:15:00", 100.0))]
    )
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(coord, "async_graphql_query", query),
    ):
        held = await coord.async_set_charge_preferences(ready_by="06:15")
    assert _sent(mutate) == [("06:15", 100)]
    # Read before the write, and back after it, the same way
    assert (
        query.await_args_list
        == [call(QUERY_DEVICE_PREFERENCES, {"accountNumber": ACCOUNT})] * 2
    )
    assert held["ready_by"] == "06:15"


async def test_setting_only_the_target_keeps_eons_ready_time(make_coord) -> None:
    coord = _coord_with(make_coord, _week("08:00:00", 80.0))
    query = AsyncMock(
        side_effect=[_held(_week("04:00:00", 100.0)), _held(_week("04:00:00", 90.0))]
    )
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(coord, "async_graphql_query", query),
    ):
        await coord.async_set_charge_preferences(target_soc=90)
    assert _sent(mutate) == [("04:00", 90)]


async def test_defaults_fill_in_when_eon_holds_no_preferences(make_coord) -> None:
    coord = _coord_with(make_coord, None)
    query = AsyncMock(side_effect=[_held(None), _held(_week("07:00:00", 80.0))])
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(coord, "async_graphql_query", query),
    ):
        await coord.async_set_charge_preferences(ready_by="07:00")
    assert _sent(mutate) == [("07:00", 80)]


@pytest.mark.parametrize("expected", [None, "DEV1"])
async def test_nothing_is_written_with_no_car_linked(make_coord, expected) -> None:
    # Not even to the car from the last poll
    coord = _coord_with(make_coord, _week())
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(
            coord, "async_graphql_query", AsyncMock(return_value={"devices": []})
        ),
        pytest.raises(ServiceValidationError, match="nothing was changed$"),
    ):
        await coord.async_set_charge_preferences(
            target_soc=50, expected_vehicle_id=expected
        )
    mutate.assert_not_awaited()


async def test_with_no_car_linked_the_error_says_so(make_coord) -> None:
    coord = _coord_with(make_coord, _week())
    with (
        patch.object(
            coord, "async_graphql_query", AsyncMock(return_value={"devices": []})
        ),
        pytest.raises(ServiceValidationError) as raised,
    ):
        await coord.async_replan()
    assert str(raised.value) == (
        "E.ON Next has no car linked, so there's nothing to set; nothing was changed"
    )


async def test_nothing_to_set_is_an_error(make_coord) -> None:
    coord = _coord_with(make_coord, _week())
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(coord, "async_graphql_query", AsyncMock()) as query,
    ):
        with pytest.raises(
            HomeAssistantError, match="^Give a target charge, a ready-by time or both$"
        ):
            await coord.async_set_charge_preferences()
    mutate.assert_not_awaited()
    query.assert_not_awaited()


async def test_a_write_eon_did_not_keep_is_an_error(hass, make_coord) -> None:
    coord = _coord_with(make_coord, _week("08:00:00", 80.0))
    events = async_capture_events(hass, EVENT_PREFERENCES_CHANGED)
    reset = _held(_week("08:00:00", 80.0))
    query = AsyncMock(side_effect=[reset, reset, reset])
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(coord, "async_graphql_query", query),
        patch(SLEEP, AsyncMock()) as sleep,
    ):
        with pytest.raises(
            HomeAssistantError,
            match=r"^E\.ON Next accepted 100% by 04:00 but still shows 80% by 08:00$",
        ):
            await coord.async_set_charge_preferences(100, "04:00:59")
    # Read once before the write, then looked twice, with one pause between
    assert query.await_count == 3
    sleep.assert_awaited_once_with(CONFIRM_RETRY_DELAY)
    assert CONFIRM_RETRY_DELAY == 3
    # The entities show what E.ON really holds, and nothing is announced
    assert coord.data["vehicleChargingPreferences"]["weekdayTargetSoc"] == 80
    # A failed write doesn't leave later polls thinking one is still going on
    assert coord._prefs_writing == 0
    await hass.async_block_till_done()
    assert events == []


async def test_the_error_says_when_eon_shows_different_days(make_coord) -> None:
    coord = _coord_with(make_coord, _week())
    mixed = _held(_week()[:5] + _week("09:00:00", 60.0)[5:])
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(coord, "async_graphql_query", AsyncMock(return_value=mixed)),
        patch(SLEEP, AsyncMock()),
    ):
        with pytest.raises(
            HomeAssistantError, match=r"shows 100% by 04:00 \(not the same every day\)$"
        ):
            await coord.async_set_charge_preferences(90, "04:00")
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(coord, "async_graphql_query", AsyncMock(return_value=_held([]))),
        patch(SLEEP, AsyncMock()),
    ):
        with pytest.raises(HomeAssistantError, match="shows no charging preferences$"):
            await coord.async_set_charge_preferences(90, "04:00")


async def test_a_slow_eon_is_given_a_second_look(make_coord) -> None:
    coord = _coord_with(make_coord, _week("08:00:00", 80.0))
    old = _held(_week("08:00:00", 80.0))
    query = AsyncMock(side_effect=[old, old, _held(_week("04:00:00", 100.0))])
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(coord, "async_graphql_query", query),
        patch(SLEEP, AsyncMock()) as sleep,
    ):
        held = await coord.async_set_charge_preferences(100, "04:00")
    sleep.assert_awaited_once_with(CONFIRM_RETRY_DELAY)
    assert held["target_charge"] == 100


async def test_no_event_when_nothing_changed_or_when_asked_not_to(
    hass, make_coord
) -> None:
    coord = _coord_with(make_coord, _week())
    events = async_capture_events(hass, EVENT_PREFERENCES_CHANGED)
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(
            coord, "async_graphql_query", AsyncMock(return_value=_held(_week()))
        ),
    ):
        await coord.async_set_charge_preferences(100, "04:00")
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(
            coord,
            "async_graphql_query",
            AsyncMock(side_effect=[_held(_week()), _held(_week("05:00:00"))]),
        ),
    ):
        await coord.async_set_charge_preferences(100, "05:00", announce=False)
    await hass.async_block_till_done()
    assert events == []
    assert coord.data["vehicleChargingPreferences"]["weekdayTargetTime"] == "05:00"


async def test_a_read_back_for_another_car_is_not_shown(make_coord) -> None:
    # E.ON switched to another car between the write and the read-back
    coord = _coord_with(make_coord, _week("08:00:00", 80.0))
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(
            coord,
            "async_graphql_query",
            AsyncMock(return_value=_held(_week(), dev_id="OTHER")),
        ),
    ):
        await coord.async_set_charge_preferences(100, "04:00")
    assert coord.data["vehicleChargingPreferences"]["weekdayTargetSoc"] == 80


async def test_a_write_before_any_data_still_confirms(make_coord) -> None:
    coord = make_coord()
    coord.data = None
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(
            coord, "async_graphql_query", AsyncMock(return_value=_held(_week()))
        ),
    ):
        held = await coord.async_set_charge_preferences(100, "04:00")
    assert held["target_charge"] == 100
    assert coord.data is None


async def test_show_schedules_keeps_other_devices_and_preference_fields(
    make_coord,
) -> None:
    coord = make_coord()
    other = {"id": "BATTERY", "deviceType": "BATTERIES"}
    ev = _ev(schedules=_week("08:00:00", 80.0))
    ev["preferences"]["mode"] = "CHARGE"
    coord.data = coord_mod._with_legacy_keys(
        {"devices": [other, ev], "ocppConnection": {"isConnected": True}}
    )
    coord._show_schedules("DEV1", _week())
    assert coord.data["devices"][0] == other
    assert coord.data["devices"][1]["preferences"] == {
        "mode": "CHARGE",
        "schedules": _week(),
    }
    assert coord.data["ocppConnection"] == {"isConnected": True}
    assert coord.data["vehicleChargingPreferences"]["weekdayTargetSoc"] == 100


# ── Changes made outside Home Assistant ────────────────────────────────────────


async def test_a_poll_reports_eons_own_change(hass, make_coord, caplog) -> None:
    coord = _coord_with(make_coord, _week())
    events = async_capture_events(hass, EVENT_PREFERENCES_CHANGED)
    snapshot = {
        "devices": [_ev(schedules=_week("08:00:00", 80.0))],
        "flexPlannedDispatches": [],
    }
    with (
        caplog.at_level(logging.INFO),
        patch.object(coord, "async_graphql_query", AsyncMock(return_value=snapshot)),
    ):
        data = await coord._async_update_data()
    assert data["vehicleChargingPreferences"]["weekdayTargetSoc"] == 80
    await hass.async_block_till_done()
    assert [e.data for e in events] == [
        {
            "config_entry_id": coord._entry.entry_id,
            "device_id": "DEV1",
            "vehicle": "My EV",
            "changed_by": "outside_home_assistant",
            "target_charge": 80,
            "ready_by": "08:00",
            "same_every_day": True,
            "previous_target_charge": 100,
            "previous_ready_by": "04:00",
        }
    ]
    assert [r.getMessage() for r in caplog.records if r.name == coord_mod.__name__] == [
        "E.ON Next's charging preferences were changed outside Home Assistant: "
        "100% by 04:00 -> 80% by 08:00"
    ]


@pytest.mark.parametrize(
    "before, after",
    [
        # First poll after start-up: nothing to compare with
        (None, _ev(schedules=_week("08:00:00"))),
        # Unchanged
        (_ev(schedules=_week()), _ev(schedules=_week("04:00:00", 100))),
        # E.ON switched to another car: its preferences are its own
        (_ev(schedules=_week()), _ev("DEV2", schedules=_week("08:00:00", 80.0))),
        # E.ON stopped reporting preferences
        (_ev(schedules=_week()), _ev(schedules=None)),
        # No car at all
        (_ev(schedules=_week()), None),
    ],
)
async def test_no_outside_change_is_reported(hass, make_coord, before, after) -> None:
    coord = make_coord()
    coord.data = coord_mod._with_legacy_keys({"devices": [before]}) if before else None
    events = async_capture_events(hass, EVENT_PREFERENCES_CHANGED)
    assert (
        coord._note_outside_change(coord.data, {"devices": [after] if after else []})
        == []
    )
    await hass.async_block_till_done()
    assert events == []


def _event(changed_by, was, now):
    """The preferences_changed payload for DEV1 ("My EV")."""
    return {
        "device_id": "DEV1",
        "vehicle": "My EV",
        "changed_by": changed_by,
        "target_charge": now[0],
        "ready_by": now[1],
        "same_every_day": True,
        "previous_target_charge": was[0],
        "previous_ready_by": was[1],
    }


def _payloads(events):
    return [{k: v for k, v in e.data.items() if k != "config_entry_id"} for e in events]


async def test_the_same_values_set_again_outside_ha_are_reported(
    hass, make_coord
) -> None:
    # HA writes 100% by 04:00, E.ON resets to 80% by 08:00, then someone sets
    # 100% by 04:00 again in the E.ON app. Both outside changes are reported:
    # nothing about the earlier write lingers to hide the second one.
    coord = _coord_with(make_coord, _week("08:00:00", 80.0))
    events = async_capture_events(hass, EVENT_PREFERENCES_CHANGED)
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(
            coord,
            "async_graphql_query",
            AsyncMock(side_effect=[_held(_week("08:00:00", 80.0)), _held(_week())]),
        ),
    ):
        await coord.async_set_charge_preferences(100, "04:00")
    for schedules in (_week("08:00:00", 80.0), _week()):
        snapshot = {"devices": [_ev(schedules=schedules)], "flexPlannedDispatches": []}
        with patch.object(
            coord, "async_graphql_query", AsyncMock(return_value=snapshot)
        ):
            coord.data = await coord._async_update_data()
    await hass.async_block_till_done()
    assert _payloads(events) == [
        _event("home_assistant", (80, "08:00"), (100, "04:00")),
        _event("outside_home_assistant", (100, "04:00"), (80, "08:00")),
        _event("outside_home_assistant", (80, "08:00"), (100, "04:00")),
    ]


async def test_a_change_the_last_poll_missed_is_reported_before_the_write(
    hass, make_coord
) -> None:
    # The last poll says 80% by 08:00, but E.ON was changed to 90% by 06:00
    # since. That's reported on its own, and the write's previous values are
    # E.ON's, not the poll's.
    coord = _coord_with(make_coord, _week("08:00:00", 80.0))
    events = async_capture_events(hass, EVENT_PREFERENCES_CHANGED)
    query = AsyncMock(side_effect=[_held(_week("06:00:00", 90.0)), _held(_week())])
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(coord, "async_graphql_query", query),
    ):
        await coord.async_set_charge_preferences(100, "04:00")
    await hass.async_block_till_done()
    assert _payloads(events) == [
        _event("outside_home_assistant", (80, "08:00"), (90, "06:00")),
        _event("home_assistant", (90, "06:00"), (100, "04:00")),
    ]


async def test_writing_what_eon_already_holds_reports_only_the_outside_change(
    hass, make_coord
) -> None:
    # The poll is stale (80% by 08:00); E.ON already holds 100% by 04:00, set
    # in the app. Writing 100% by 04:00 changes nothing, so only the app's
    # change is reported - and the entities show it if the write then fails.
    coord = _coord_with(make_coord, _week("08:00:00", 80.0))
    events = async_capture_events(hass, EVENT_PREFERENCES_CHANGED)
    with (
        patch.object(
            coord,
            "async_graphql_mutation",
            AsyncMock(side_effect=HomeAssistantError("down")),
        ),
        patch.object(
            coord, "async_graphql_query", AsyncMock(return_value=_held(_week()))
        ),
    ):
        with pytest.raises(HomeAssistantError, match="^down$"):
            await coord.async_set_charge_preferences(100, "04:00")
    assert coord.data["vehicleChargingPreferences"]["weekdayTargetSoc"] == 100
    assert coord._prefs_writing == 0
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(
            coord, "async_graphql_query", AsyncMock(return_value=_held(_week()))
        ),
    ):
        await coord.async_set_charge_preferences(100, "04:00")
    await hass.async_block_till_done()
    assert _payloads(events) == [
        _event("outside_home_assistant", (80, "08:00"), (100, "04:00"))
    ]


async def test_no_change_found_before_a_write_leaves_the_data_alone(make_coord) -> None:
    coord = _coord_with(make_coord, _week())
    shown = coord.data
    with (
        patch.object(
            coord,
            "async_graphql_mutation",
            AsyncMock(side_effect=HomeAssistantError("down")),
        ),
        patch.object(
            coord, "async_graphql_query", AsyncMock(return_value=_held(_week()))
        ),
    ):
        with pytest.raises(HomeAssistantError):
            await coord.async_set_charge_preferences(90, "04:00")
    assert coord.data is shown
    assert coord._prefs_version == 1


def _poll_during(coord, overlap, schedules, dev_id="DEV1"):
    """A poll answer, with `overlap` run while the poll is in flight."""

    async def answer(*_args, **_kwargs):
        overlap()
        return {
            "devices": [_ev(dev_id, schedules=schedules)],
            "flexPlannedDispatches": [],
        }

    return AsyncMock(side_effect=answer)


@pytest.mark.parametrize(
    "overlap",
    [
        # A write began while the poll was in flight and hasn't finished
        pytest.param(lambda c: setattr(c, "_prefs_writing", 1), id="write in progress"),
        # A write started and finished while the poll was in flight
        pytest.param(
            lambda c: setattr(c, "_prefs_version", c._prefs_version + 1),
            id="write finished",
        ),
    ],
)
async def test_a_poll_overlapping_a_write_keeps_what_is_shown(
    hass, make_coord, overlap
) -> None:
    # What the write read back is at least as new as what the poll fetched,
    # which may be from before the write: it's neither shown nor reported
    coord = _coord_with(make_coord, _week())
    events = async_capture_events(hass, EVENT_PREFERENCES_CHANGED)
    with patch.object(
        coord,
        "async_graphql_query",
        _poll_during(coord, lambda: overlap(coord), _week("08:00:00", 80.0)),
    ):
        data = await coord._async_update_data()
    assert data["vehicleChargingPreferences"]["weekdayTargetSoc"] == 100
    assert data["devices"][0]["status"]["currentState"] == "SMART_CONTROL_CAPABLE"
    await hass.async_block_till_done()
    assert events == []


async def test_a_poll_overlapping_a_write_for_another_car_shows_that_car(
    hass, make_coord
) -> None:
    coord = _coord_with(make_coord, _week())
    events = async_capture_events(hass, EVENT_PREFERENCES_CHANGED)
    with patch.object(
        coord,
        "async_graphql_query",
        _poll_during(
            coord,
            lambda: setattr(coord, "_prefs_writing", 1),
            _week("08:00:00", 80.0),
            "DEV2",
        ),
    ):
        data = await coord._async_update_data()
    assert data["vehicleChargingPreferences"]["weekdayTargetSoc"] == 80
    await hass.async_block_till_done()
    assert events == []


async def test_keep_shown_preferences(make_coord) -> None:
    coord = _coord_with(make_coord, _week())
    other = {"id": "BATTERY", "deviceType": "BATTERIES"}
    polled = {
        "devices": [other, _ev(schedules=_week("08:00:00", 80.0))],
        "flexPlannedDispatches": [1],
    }
    kept = coord._keep_shown_preferences(polled)
    assert kept["devices"] == [other, _ev(schedules=_week())]
    assert kept["flexPlannedDispatches"] == [1]
    # Another car: its own preferences stand
    other_car = {"devices": [_ev("DEV2", schedules=_week("08:00:00", 80.0))]}
    assert coord._keep_shown_preferences(other_car) is other_car
    # Nothing shown yet: the poll's answer stands
    coord.data = None
    assert coord._keep_shown_preferences(polled) is polled


async def test_writes_move_the_version_on_and_count_while_in_progress(
    make_coord,
) -> None:
    coord = _coord_with(make_coord, _week("08:00:00", 80.0))
    coord._prefs_version = 5
    # Another write is still going on
    coord._prefs_writing = 1
    query = AsyncMock(side_effect=[_held(_week("08:00:00", 80.0)), _held(_week())])
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(coord, "async_graphql_query", query),
    ):
        await coord.async_set_charge_preferences(100, "04:00")
    # Once for the write starting, once for the read-back being shown
    assert coord._prefs_version == 7
    assert coord._prefs_writing == 1


async def test_showing_fresh_preferences_moves_the_version_on(make_coord) -> None:
    coord = _coord_with(make_coord, _week())
    coord._show_schedules("OTHER", _week("08:00:00", 80.0))
    assert coord._prefs_version == 0
    coord._show_schedules("DEV1", _week("08:00:00", 80.0))
    assert coord._prefs_version == 1
    coord.data = None
    coord._show_schedules("DEV1", _week())
    assert coord._prefs_version == 1


async def test_a_change_is_reported_when_nothing_overlaps(hass, make_coord) -> None:
    coord = _coord_with(make_coord, _week())
    assert coord._prefs_version == 0
    assert coord._prefs_writing == 0
    assert coord._note_outside_change(coord.data, _held(_week("08:00:00", 80.0))) != []


async def test_overlapping_writes_take_turns(hass, make_coord) -> None:
    # An automation sets the target while someone changes the ready-by time.
    # Each write reads E.ON, changes one value and sends both back, so without
    # taking turns both would read 80% by 08:00 and the second would undo the
    # first. E.ON here is a stand-in that answers with whatever it last got.
    coord = _coord_with(make_coord, _week("08:00:00", 80.0))
    held = {"time": "08:00", "max": 80}

    async def read(*_args, **_kwargs):
        await asyncio.sleep(0)
        return _held(_week(f"{held['time']}:00", float(held["max"])))

    async def write(ready_by, target_soc, device_id):
        await asyncio.sleep(0)
        held.update(time=ready_by, max=target_soc)

    with (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=read)),
        patch.object(coord, "async_set_preferences", AsyncMock(side_effect=write)),
    ):
        await asyncio.gather(
            coord.async_set_charge_preferences(target_soc=90),
            coord.async_set_charge_preferences(ready_by="06:00"),
        )
    assert held == {"time": "06:00", "max": 90}
    assert coord._prefs_writing == 0
    assert not coord._prefs_lock.locked()


@pytest.mark.parametrize(
    "held, announce, reported",
    [
        # E.ON took the write, then put its own default in place of 90% by 06:00
        (_held(_week("08:00:00", 80.0)), True, True),
        # Asked not to announce
        (_held(_week("08:00:00", 80.0)), False, False),
        # E.ON ignored the write: nothing changed
        (_held(_week("06:00:00", 90.0)), True, False),
        # E.ON now shows no preferences at all
        (_held(None), True, False),
    ],
)
async def test_a_write_eon_replaced_is_reported_as_an_outside_change(
    hass, make_coord, held, announce, reported
) -> None:
    # Without the event, the README's restore automation would never hear of
    # it: what E.ON holds is already shown, so the next poll sees no change
    coord = _coord_with(make_coord, _week("06:00:00", 90.0))
    events = async_capture_events(hass, EVENT_PREFERENCES_CHANGED)
    query = AsyncMock(side_effect=[_held(_week("06:00:00", 90.0)), held, held])
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(coord, "async_graphql_query", query),
        patch(SLEEP, AsyncMock()),
    ):
        with pytest.raises(
            HomeAssistantError,
            match="^E.ON Next accepted 100% by 04:00 but still shows",
        ):
            await coord.async_set_charge_preferences(100, "04:00", announce=announce)
    await hass.async_block_till_done()
    assert _payloads(events) == (
        [_event("outside_home_assistant", (90, "06:00"), (80, "08:00"))]
        if reported
        else []
    )


async def test_an_unguarded_write_is_confirmed_against_the_car_written_to(
    hass, make_coord
) -> None:
    # Written to DEV1; by the read-back E.ON shows DEV2, whose preferences
    # aren't a change to DEV1's (and aren't announced as one)
    coord = _coord_with(make_coord, _week("06:00:00", 90.0))
    events = async_capture_events(hass, EVENT_PREFERENCES_CHANGED)
    query = AsyncMock(
        side_effect=[_held(_week("06:00:00", 90.0)), _held(_week(), "DEV2")]
    )
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(coord, "async_graphql_query", query),
        pytest.raises(VehicleSwitchedError) as raised,
    ):
        await coord.async_set_charge_preferences(100, "04:00")
    await hass.async_block_till_done()
    assert str(raised.value) == (
        "The charging preferences were sent to vehicle DEV1, but E.ON Next now "
        "reports My EV, so they couldn't be confirmed"
    )
    assert _payloads(events) == []


# ── Re-planning ────────────────────────────────────────────────────────────────


async def test_replan_moves_the_target_and_puts_it_back(hass, make_coord) -> None:
    coord = _coord_with(make_coord, _week())
    events = async_capture_events(hass, EVENT_PREFERENCES_CHANGED)
    query = AsyncMock(
        side_effect=[
            _held(_week()),
            _held(_week()),
            _held(_week("04:00:00", 95.0)),
            _held(_week("04:00:00", 95.0)),
            _held(_week()),
        ]
    )
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(coord, "async_graphql_query", query),
        patch.object(coord, "async_request_refresh", AsyncMock()) as refresh,
    ):
        held = await coord.async_replan()
    assert _sent(mutate) == [("04:00", 95), ("04:00", 100)]
    assert held == {
        "target_charge": 100,
        "ready_by": "04:00",
        "same_every_day": True,
        "vehicle_id": "DEV1",
    }
    refresh.assert_awaited_once()
    await hass.async_block_till_done()
    assert events == []


@pytest.mark.parametrize("target, nudge", [(10, 15), (14, 19), (15, 10), (80, 75)])
async def test_replan_stays_within_the_allowed_range(make_coord, target, nudge) -> None:
    coord = _coord_with(make_coord, _week("07:00:00", target))
    query = AsyncMock(
        side_effect=[
            _held(_week("07:00:00", target)),
            _held(_week("07:00:00", target)),
            _held(_week("07:00:00", nudge)),
            _held(_week("07:00:00", nudge)),
            _held(_week("07:00:00", target)),
        ]
    )
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(coord, "async_graphql_query", query),
        patch.object(coord, "async_request_refresh", AsyncMock()),
    ):
        await coord.async_replan()
    assert _sent(mutate) == [("07:00", nudge), ("07:00", target)]


@pytest.mark.parametrize(
    "schedules",
    [
        None,
        [{"dayOfWeek": "MONDAY", "time": "07:00:00", "max": None}],
        [{"dayOfWeek": "MONDAY", "time": None, "max": 80.0}],
    ],
)
async def test_replan_refuses_when_eon_holds_no_preferences(
    make_coord, schedules
) -> None:
    # Writing defaults would create settings the owner never chose
    coord = _coord_with(make_coord, None)
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(
            coord, "async_graphql_query", AsyncMock(return_value=_held(schedules))
        ),
        patch.object(coord, "async_request_refresh", AsyncMock()) as refresh,
    ):
        with pytest.raises(
            HomeAssistantError,
            match="^E.ON Next holds no charging preferences to re-plan$",
        ):
            await coord.async_replan()
    mutate.assert_not_awaited()
    refresh.assert_not_awaited()
    assert not coord._prefs_lock.locked()


async def test_replan_says_when_it_may_have_left_the_nudge_in_place(make_coord) -> None:
    coord = _coord_with(make_coord, _week())
    query = AsyncMock(
        side_effect=[_held(_week()), _held(_week())]
        + [_held(_week("04:00:00", 95.0))] * 4
    )
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(coord, "async_graphql_query", query),
        patch.object(coord, "async_request_refresh", AsyncMock()) as refresh,
        patch(SLEEP, AsyncMock()),
    ):
        with pytest.raises(
            HomeAssistantError,
            match=r"^E\.ON Next may have been left at 95% while re-planning: E\.ON Next accepted 100% by 04:00 but still shows 95% by 04:00$",
        ):
            await coord.async_replan()
    refresh.assert_not_awaited()


async def test_replan_keeps_a_target_changed_after_the_nudge(make_coord) -> None:
    # Someone sets 90% in the E.ON Next app while the nudge is in place: the
    # restore must not put the old 100% back over it
    coord = _coord_with(make_coord, _week())
    query = AsyncMock(
        side_effect=[
            _held(_week()),
            _held(_week()),
            _held(_week("04:00:00", 95.0)),
            _held(_week("04:00:00", 90.0)),
        ]
    )
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(coord, "async_graphql_query", query),
        patch.object(coord, "async_request_refresh", AsyncMock()) as refresh,
    ):
        with pytest.raises(
            HomeAssistantError,
            match=r"^E\.ON Next's target charge was changed to 90% while re-planning, so it was kept rather than put back to 100%$",
        ):
            await coord.async_replan()
    assert _sent(mutate) == [("04:00", 95)]
    refresh.assert_not_awaited()
    assert not coord._prefs_lock.locked()


async def test_replan_sends_nothing_if_the_target_changes_before_the_nudge(
    make_coord,
) -> None:
    coord = _coord_with(make_coord, _week())
    query = AsyncMock(side_effect=[_held(_week()), _held(_week("04:00:00", 90.0))])
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(coord, "async_graphql_query", query),
        patch.object(coord, "async_request_refresh", AsyncMock()),
    ):
        with pytest.raises(
            HomeAssistantError,
            match=r"^E\.ON Next's target charge changed from 100% to 90% just before re-planning, so nothing was sent$",
        ):
            await coord.async_replan()
    mutate.assert_not_awaited()


async def test_replan_says_when_eon_holds_no_target_after_the_nudge(make_coord) -> None:
    coord = _coord_with(make_coord, _week())
    query = AsyncMock(
        side_effect=[
            _held(_week()),
            _held(_week()),
            _held(_week("04:00:00", 95.0)),
            _held([{"dayOfWeek": "MONDAY", "time": "04:00:00", "max": None}]),
        ]
    )
    with (
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(coord, "async_graphql_query", query),
        patch.object(coord, "async_request_refresh", AsyncMock()),
    ):
        with pytest.raises(
            HomeAssistantError,
            match=r"^E\.ON Next's target charge was changed to none while re-planning, so it was kept rather than put back to 100%$",
        ):
            await coord.async_replan()
    assert _sent(mutate) == [("04:00", 95)]


# ── Entities ───────────────────────────────────────────────────────────────────


def _entity_coordinator():
    return SimpleNamespace(
        data={},
        account_number="A-1",
        device_info={},
        async_set_charge_preferences=AsyncMock(),
        async_request_refresh=AsyncMock(),
        async_add_listener=lambda *a, **k: lambda: None,
    )


async def test_target_charge_entity_sets_only_the_target() -> None:
    coordinator = _entity_coordinator()
    await EonNextEVSocNumber(coordinator).async_set_native_value(85.0)
    coordinator.async_set_charge_preferences.assert_awaited_once_with(target_soc=85)
    coordinator.async_request_refresh.assert_awaited_once()


async def test_ready_by_entity_sets_only_the_time() -> None:
    coordinator = _entity_coordinator()
    await EonNextEVReadyByTime(coordinator).async_set_value(dt_time(6, 15, 59))
    coordinator.async_set_charge_preferences.assert_awaited_once_with(ready_by="06:15")
    coordinator.async_request_refresh.assert_awaited_once()


# ── Actions ────────────────────────────────────────────────────────────────────


def _loaded(hass, *entry_ids):
    """Register the actions with fake coordinators for these entries."""
    coordinators = {}
    for entry_id in entry_ids:
        coordinator = SimpleNamespace(
            async_set_charge_preferences=AsyncMock(
                return_value={
                    "target_charge": 100,
                    "ready_by": "04:00",
                    "same_every_day": True,
                }
            ),
            async_replan=AsyncMock(
                return_value={
                    "target_charge": 80,
                    "ready_by": "07:00",
                    "same_every_day": True,
                }
            ),
            async_request_refresh=AsyncMock(),
        )
        coordinators[entry_id] = coordinator
        entry = MockConfigEntry(domain=DOMAIN, entry_id=entry_id)
        entry.add_to_hass(hass)
        entry.runtime_data = SimpleNamespace(ev=coordinator)
    return coordinators


@pytest.fixture
async def actions(hass):
    assert await integration.async_setup(hass, {})


async def test_both_actions_can_return_what_eon_holds(hass, actions) -> None:
    for service in (SERVICE_SET_CHARGE_PREFERENCES, SERVICE_REPLAN):
        assert (
            hass.services.supports_response(DOMAIN, service)
            is SupportsResponse.OPTIONAL
        )


async def test_set_charge_preferences_action(hass, actions) -> None:
    coordinator = _loaded(hass, "E1")["E1"]
    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_CHARGE_PREFERENCES,
        {"target_charge": "100", "ready_by": "04:00:00"},
        blocking=True,
        return_response=True,
    )
    coordinator.async_set_charge_preferences.assert_awaited_once_with(
        target_soc=100, ready_by="04:00", expected_vehicle_id=None
    )
    coordinator.async_request_refresh.assert_awaited_once()
    assert response == {
        "target_charge": 100,
        "ready_by": "04:00",
        "same_every_day": True,
    }

    # Without asking for the response, and with only one value
    await hass.services.async_call(
        DOMAIN, SERVICE_SET_CHARGE_PREFERENCES, {"ready_by": "06:15"}, blocking=True
    )
    coordinator.async_set_charge_preferences.assert_awaited_with(
        target_soc=None, ready_by="06:15", expected_vehicle_id=None
    )
    await hass.services.async_call(
        DOMAIN, SERVICE_SET_CHARGE_PREFERENCES, {"target_charge": 80}, blocking=True
    )
    coordinator.async_set_charge_preferences.assert_awaited_with(
        target_soc=80, ready_by=None, expected_vehicle_id=None
    )


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"config_entry_id": "E1"},
        {"target_charge": 5},
        {"target_charge": 101},
        {"target_charge": 82},
        {"target_charge": 99},
        {"target_charge": "lots"},
        {"ready_by": "25:00"},
        {"ready_by": "06:15", "colour": "red"},
    ],
)
async def test_set_charge_preferences_rejects_bad_input(hass, actions, data) -> None:
    coordinator = _loaded(hass, "E1")["E1"]
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN, SERVICE_SET_CHARGE_PREFERENCES, data, blocking=True
        )
    coordinator.async_set_charge_preferences.assert_not_awaited()


@pytest.mark.parametrize("value", [10, 85, 100])
async def test_set_charge_preferences_accepts_the_ends_of_the_range(
    hass, actions, value
) -> None:
    coordinator = _loaded(hass, "E1")["E1"]
    await hass.services.async_call(
        DOMAIN, SERVICE_SET_CHARGE_PREFERENCES, {"target_charge": value}, blocking=True
    )
    coordinator.async_set_charge_preferences.assert_awaited_once_with(
        target_soc=value, ready_by=None, expected_vehicle_id=None
    )


async def test_replan_action(hass, actions) -> None:
    coordinator = _loaded(hass, "E1")["E1"]
    response = await hass.services.async_call(
        DOMAIN, SERVICE_REPLAN, {}, blocking=True, return_response=True
    )
    coordinator.async_replan.assert_awaited_once_with(None)
    assert response == {
        "target_charge": 80,
        "ready_by": "07:00",
        "same_every_day": True,
    }
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN, SERVICE_REPLAN, {"target_charge": 80}, blocking=True
        )


async def test_actions_forward_the_saved_vehicle_id(hass, actions) -> None:
    coordinator = _loaded(hass, "E1")["E1"]
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SET_CHARGE_PREFERENCES,
        {"expected_vehicle_id": "car", "target_charge": 80},
        blocking=True,
    )
    coordinator.async_set_charge_preferences.assert_awaited_once_with(
        expected_vehicle_id="car", target_soc=80, ready_by=None
    )
    await hass.services.async_call(
        DOMAIN,
        SERVICE_REPLAN,
        {"expected_vehicle_id": "car"},
        blocking=True,
    )
    coordinator.async_replan.assert_awaited_once_with("car")


async def test_the_vehicle_id_is_trimmed(hass, actions) -> None:
    coordinator = _loaded(hass, "E1")["E1"]
    await hass.services.async_call(
        DOMAIN, SERVICE_REPLAN, {"expected_vehicle_id": "  car "}, blocking=True
    )
    coordinator.async_replan.assert_awaited_once_with("car")


@pytest.mark.parametrize("service", [SERVICE_SET_CHARGE_PREFERENCES, SERVICE_REPLAN])
async def test_a_blank_vehicle_id_is_refused(hass, actions, service) -> None:
    _loaded(hass, "E1")
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            service,
            {"expected_vehicle_id": "   ", "target_charge": 80}
            if service == SERVICE_SET_CHARGE_PREFERENCES
            else {"expected_vehicle_id": "   "},
            blocking=True,
        )


async def test_actions_pick_the_named_account(hass, actions) -> None:
    coordinators = _loaded(hass, "E1", "E2")
    await hass.services.async_call(
        DOMAIN, SERVICE_REPLAN, {"config_entry_id": "E2"}, blocking=True
    )
    coordinators["E2"].async_replan.assert_awaited_once()
    coordinators["E1"].async_replan.assert_not_awaited()


async def test_actions_need_an_account_named_when_there_are_several(
    hass, actions
) -> None:
    _loaded(hass, "E1", "E2")
    with pytest.raises(
        ServiceValidationError,
        match="^More than one E.ON Next account is set up; choose one with config_entry_id$",
    ):
        await hass.services.async_call(DOMAIN, SERVICE_REPLAN, {}, blocking=True)


async def test_actions_need_a_loaded_account(hass, actions) -> None:
    with pytest.raises(
        ServiceValidationError,
        match="^E.ON Next isn't set up or hasn't finished loading$",
    ):
        await hass.services.async_call(DOMAIN, SERVICE_REPLAN, {}, blocking=True)
    _loaded(hass, "E1")
    with pytest.raises(
        ServiceValidationError,
        match="^E.ON Next account NOPE isn't set up or hasn't finished loading$",
    ):
        await hass.services.async_call(
            DOMAIN, SERVICE_REPLAN, {"config_entry_id": "NOPE"}, blocking=True
        )


async def test_actions_skip_entries_that_are_not_loaded(hass, actions) -> None:
    # An entry still setting up (or that failed to) has no runtime_data yet,
    # and another integration's loaded entry isn't an E.ON account
    MockConfigEntry(domain=DOMAIN, entry_id="E0").add_to_hass(hass)
    other = MockConfigEntry(domain="other", entry_id="X1")
    other.add_to_hass(hass)
    other.runtime_data = SimpleNamespace(ev=None)
    with pytest.raises(
        ServiceValidationError,
        match="^E.ON Next isn't set up or hasn't finished loading$",
    ):
        await hass.services.async_call(DOMAIN, SERVICE_REPLAN, {}, blocking=True)
    with pytest.raises(
        ServiceValidationError,
        match="^E.ON Next account E0 isn't set up or hasn't finished loading$",
    ):
        await hass.services.async_call(
            DOMAIN, SERVICE_REPLAN, {"config_entry_id": "E0"}, blocking=True
        )
    coordinator = _loaded(hass, "E1")["E1"]
    await hass.services.async_call(DOMAIN, SERVICE_REPLAN, {}, blocking=True)
    coordinator.async_replan.assert_awaited_once()


async def test_errors_reach_the_caller(hass, actions) -> None:
    coordinator = _loaded(hass, "E1")["E1"]
    coordinator.async_set_charge_preferences.side_effect = HomeAssistantError(
        "E.ON Next accepted it but still shows 80% by 08:00"
    )
    with pytest.raises(HomeAssistantError, match="still shows"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SET_CHARGE_PREFERENCES,
            {"target_charge": 100},
            blocking=True,
        )
    coordinator.async_request_refresh.assert_not_awaited()


async def test_replan_keeps_other_writes_out_until_it_is_done(hass, make_coord) -> None:
    # A ready-by change arriving mid-replan waits, rather than reading the
    # nudged target and sending it back as if it were the real one
    coord = _coord_with(make_coord, _week("08:00:00", 80.0))
    held = {"time": "08:00", "max": 80}
    sent = []

    async def read(*_args, **_kwargs):
        await asyncio.sleep(0)
        return _held(_week(f"{held['time']}:00", float(held["max"])))

    async def write(ready_by, target_soc, device_id):
        await asyncio.sleep(0)
        held.update(time=ready_by, max=target_soc)
        sent.append((ready_by, target_soc))

    with (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=read)),
        patch.object(coord, "async_set_preferences", AsyncMock(side_effect=write)),
        patch.object(coord, "async_request_refresh", AsyncMock()),
    ):
        replan = asyncio.ensure_future(coord.async_replan())
        await asyncio.sleep(0)
        await coord.async_set_charge_preferences(ready_by="06:00")
        await replan
    assert sent == [("08:00", 75), ("08:00", 80), ("06:00", 80)]
    assert held == {"time": "06:00", "max": 80}
    assert not coord._prefs_lock.locked()


def test_target_charge_must_be_in_steps_of_5() -> None:
    from custom_components.eon_next_home import _in_steps_of_5

    assert _in_steps_of_5(85) == 85
    with pytest.raises(
        vol.Invalid, match="^target_charge must be a multiple of 5, not 82$"
    ):
        _in_steps_of_5(82)
