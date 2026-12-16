"""Tests for writing one car's preferences on an account with several cars.

async_set_device_preferences writes to the car it's given by device ID, never
to whichever car E.ON lists first, sends back any value that isn't being
changed as E.ON holds it now, and reads the preferences back to confirm.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from test_auth_and_coordinator import _ev, make_coord  # noqa: F401

from custom_components.eon_next_home import coordinator as coord_mod
from custom_components.eon_next_home.const import MUTATION_SET_DEVICE_PREFS

DAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")


def _week(time="04:00:00", soc=100.0):
    return [{"dayOfWeek": d, "time": time, "max": soc} for d in DAYS]


def _two_cars(first=None, second=None):
    """A GetDevicePreferences answer listing two cars, CAR1 first."""
    return {
        "devices": [
            _ev("CAR1", schedules=first if first is not None else _week()),
            _ev("CAR2", schedules=second),
        ]
    }


def _coord(make_coord):
    coord = make_coord()
    coord.data = coord_mod._with_legacy_keys(_two_cars(second=_week()))
    return coord


def _writes(mutate):
    """(deviceId, time, max) of every write, in order."""
    out = []
    for c in mutate.await_args_list:
        assert c.args[0] == MUTATION_SET_DEVICE_PREFS
        data = c.args[1]["input"]
        pairs = {(s["time"], s["max"]) for s in data["schedules"]}
        assert len(pairs) == 1
        out.append((data["deviceId"], *pairs.pop()))
    return out


async def _set(coord, answers, **kwargs):
    with (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answers)),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(coord, "async_request_refresh", AsyncMock()) as refresh,
    ):
        await coord.async_set_device_preferences("CAR2", **kwargs)
    refresh.assert_awaited_once()
    return mutate


async def test_target_goes_to_the_given_car_and_keeps_its_ready_time(
    make_coord,
) -> None:
    coord = _coord(make_coord)
    mutate = await _set(
        coord,
        [
            _two_cars(second=_week("07:30:00", 100.0)),
            _two_cars(second=_week("07:30:00", 85.0)),
        ],
        target_soc=85,
    )
    assert _writes(mutate) == [("CAR2", "07:30", 85)]


async def test_ready_by_goes_to_the_given_car_and_keeps_its_target(
    make_coord,
) -> None:
    coord = _coord(make_coord)
    mutate = await _set(
        coord,
        [
            _two_cars(second=_week("04:00:00", 90.0)),
            _two_cars(second=_week("06:15:00", 90.0)),
        ],
        ready_by="06:15",
    )
    assert _writes(mutate) == [("CAR2", "06:15", 90)]


async def test_defaults_fill_in_when_the_car_has_no_preferences(make_coord) -> None:
    coord = _coord(make_coord)
    mutate = await _set(
        coord,
        [_two_cars(second=None), _two_cars(second=_week("07:00:00", 80.0))],
        ready_by="07:00",
    )
    assert _writes(mutate) == [("CAR2", "07:00", 80)]


async def test_nothing_to_set_is_an_error(make_coord) -> None:
    coord = _coord(make_coord)
    with (
        patch.object(coord, "async_graphql_query", AsyncMock()) as query,
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(HomeAssistantError, match="^Give a target charge"),
    ):
        await coord.async_set_device_preferences("CAR2")
    query.assert_not_awaited()
    mutate.assert_not_awaited()


async def test_nothing_is_written_when_eon_no_longer_lists_the_car(
    make_coord,
) -> None:
    coord = _coord(make_coord)
    only_first = {"devices": [_ev("CAR1", schedules=_week())]}
    with (
        patch.object(coord, "async_graphql_query", AsyncMock(return_value=only_first)),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        pytest.raises(HomeAssistantError, match="nothing was changed$"),
    ):
        await coord.async_set_device_preferences("CAR2", target_soc=80)
    mutate.assert_not_awaited()
    assert coord._prefs_writing == 0


async def test_a_write_eon_did_not_keep_is_an_error(make_coord) -> None:
    coord = _coord(make_coord)
    with (
        patch.object(
            coord,
            "async_graphql_query",
            AsyncMock(
                side_effect=[
                    _two_cars(second=_week("04:00:00", 100.0)),
                    _two_cars(second=_week("08:00:00", 80.0)),
                ]
            ),
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(coord, "async_request_refresh", AsyncMock()) as refresh,
        pytest.raises(HomeAssistantError, match="didn't keep 90% by 04:00"),
    ):
        await coord.async_set_device_preferences("CAR2", target_soc=90)
    refresh.assert_not_awaited()
    assert coord._prefs_writing == 0


async def test_the_read_back_must_still_list_the_car(make_coord) -> None:
    coord = _coord(make_coord)
    with (
        patch.object(
            coord,
            "async_graphql_query",
            AsyncMock(
                side_effect=[
                    _two_cars(second=_week()),
                    {"devices": [_ev("CAR1", schedules=_week())]},
                ]
            ),
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        pytest.raises(HomeAssistantError, match="didn't keep"),
    ):
        await coord.async_set_device_preferences("CAR2", target_soc=90)
