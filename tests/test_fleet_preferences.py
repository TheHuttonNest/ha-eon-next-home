"""Tests for writing one car's preferences on an account with several cars.

async_set_device_preferences takes the same path as the original controls
(async_set_charge_preferences): read fresh, written, read back and confirmed,
preferences_changed fired. Only the car differs: the one given by device ID,
never whichever car E.ON lists first.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from test_auth_and_coordinator import _ev, make_coord  # noqa: F401

from custom_components.eon_next_home import coordinator as coord_mod
from custom_components.eon_next_home.const import (
    EVENT_PREFERENCES_CHANGED,
    MUTATION_SET_DEVICE_PREFS,
    QUERY_DEVICE_PREFERENCES,
    QUERY_DISPATCHES,
)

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


async def _no_sleep(_seconds):
    return None


async def _set(coord, answers, car="CAR2", **kwargs):
    with (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=answers)),
        patch.object(coord, "async_graphql_mutation", AsyncMock()) as mutate,
        patch.object(coord_mod.asyncio, "sleep", _no_sleep),
    ):
        held = await coord.async_set_device_preferences(car, **kwargs)
    assert held["vehicle_id"] == car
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
    wrong = _two_cars(second=_week("08:00:00", 80.0))
    with (
        patch.object(
            coord,
            "async_graphql_query",
            # Read before, then read back twice (once more after a short wait)
            AsyncMock(
                side_effect=[_two_cars(second=_week("04:00:00", 100.0)), wrong, wrong]
            ),
        ),
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(coord_mod.asyncio, "sleep", _no_sleep),
        pytest.raises(
            HomeAssistantError, match="accepted 90% by 04:00 but still shows 80%"
        ),
    ):
        await coord.async_set_device_preferences("CAR2", target_soc=90)
    assert coord._prefs_writing == 0
    # What E.ON holds is shown, on the car written to
    car2 = coord_mod._device_by_id(coord.data, "CAR2")
    assert (
        coord_mod.describe_preferences(coord_mod._schedules_of(car2))["target_charge"]
        == 80
    )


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
        pytest.raises(HomeAssistantError, match="couldn't be confirmed$"),
    ):
        await coord.async_set_device_preferences("CAR2", target_soc=90)


async def test_writing_the_first_car_is_not_reported_as_an_outside_change(
    hass, make_coord
) -> None:
    """The per-car control of the car E.ON lists first takes the original path."""
    coord = _coord(make_coord)
    seen = []
    hass.bus.async_listen(EVENT_PREFERENCES_CHANGED, seen.append)
    await _set(
        coord,
        [_two_cars(first=_week()), _two_cars(first=_week("04:00:00", 80.0))],
        car="CAR1",
        target_soc=80,
    )
    await hass.async_block_till_done()
    assert [e.data["changed_by"] for e in seen] == ["home_assistant"]
    assert seen[0].data["device_id"] == "CAR1"
    # What's shown is what was written, so the next poll sees no change
    first = coord_mod._ev_device(coord.data)
    assert (
        coord_mod.describe_preferences(coord_mod._schedules_of(first))["target_charge"]
        == 80
    )
    coord._note_outside_change(
        coord.data, _two_cars(first=_week("04:00:00", 80.0), second=_week())
    )
    await hass.async_block_till_done()
    assert len(seen) == 1


async def test_writing_another_car_fires_its_own_event(hass, make_coord) -> None:
    coord = _coord(make_coord)
    seen = []
    hass.bus.async_listen(EVENT_PREFERENCES_CHANGED, seen.append)
    await _set(
        coord,
        [_two_cars(second=_week()), _two_cars(second=_week("06:00:00", 100.0))],
        ready_by="06:00",
    )
    await hass.async_block_till_done()
    assert [(e.data["device_id"], e.data["ready_by"]) for e in seen] == [
        ("CAR2", "06:00")
    ]


def _target_shown(data, car):
    device = next(d for d in data["devices"] if d["id"] == car)
    held = coord_mod.describe_preferences(coord_mod._schedules_of(device))
    return held["target_charge"]


async def test_a_poll_overlapping_a_write_keeps_every_cars_new_values(
    make_coord,
) -> None:
    """A poll already out when a car is written answers from before the write.

    The write's read-back is newer, so it stays shown for that car whichever
    position E.ON lists it in, not only for the car listed first. E.ON holds
    the new value either way; this is about what Home Assistant shows until
    the next poll.
    """
    coord = _coord(make_coord)
    before = _two_cars(second=_week("04:00:00", 80.0))
    coord.data = coord_mod._with_legacy_keys(before)
    in_flight = asyncio.Event()
    release = asyncio.Event()
    write_reads = [before, _two_cars(second=_week("04:00:00", 90.0))]

    async def query(query, _variables=None):
        if query == QUERY_DEVICE_PREFERENCES:
            return write_reads.pop(0)
        if query == QUERY_DISPATCHES:
            return {"flexPlannedDispatches": []}
        # The poll: held until the write is done, then answering with what
        # E.ON held when it was asked
        in_flight.set()
        await release.wait()
        return {**before, "flexPlannedDispatches": []}

    with (
        patch.object(coord, "async_graphql_query", AsyncMock(side_effect=query)),
        patch.object(coord, "async_graphql_mutation", AsyncMock()),
        patch.object(coord_mod.asyncio, "sleep", _no_sleep),
    ):
        poll = asyncio.create_task(coord._async_update_data())
        await in_flight.wait()
        await coord.async_set_device_preferences("CAR2", target_soc=90)
        assert _target_shown(coord.data, "CAR2") == 90
        release.set()
        data = await poll

    assert _target_shown(data, "CAR2") == 90
    assert _target_shown(data, "CAR1") == 100


async def _poll(coord, answer):
    """Run one poll that finds `answer` (two cars) at E.ON."""
    with patch.object(
        coord,
        "async_graphql_query",
        AsyncMock(return_value={**answer, "flexPlannedDispatches": []}),
    ):
        return await coord._async_update_data()


def _reported(seen):
    return [
        (e.data["device_id"], e.data["changed_by"], e.data["target_charge"])
        for e in seen
    ]


@pytest.mark.parametrize(
    "answer, expected",
    [
        # Changed in the E.ON Next app: the car E.ON lists second
        (
            _two_cars(second=_week("04:00:00", 80.0)),
            [("CAR2", "outside_home_assistant", 80)],
        ),
        # Both cars changed: each reported once, as its own car
        (
            _two_cars(first=_week("04:00:00", 90.0), second=_week("04:00:00", 80.0)),
            [
                ("CAR1", "outside_home_assistant", 90),
                ("CAR2", "outside_home_assistant", 80),
            ],
        ),
        # E.ON lists the cars the other way round, nothing changed
        (
            {"devices": list(reversed(_two_cars(second=_week())["devices"]))},
            [],
        ),
    ],
)
async def test_an_outside_change_is_reported_for_every_car(
    hass, make_coord, answer, expected
) -> None:
    coord = _coord(make_coord)
    seen = []
    hass.bus.async_listen(EVENT_PREFERENCES_CHANGED, seen.append)
    await _poll(coord, answer)
    await hass.async_block_till_done()
    assert _reported(seen) == expected


async def test_a_car_new_to_the_account_is_not_an_outside_change(
    hass, make_coord
) -> None:
    coord = make_coord()
    coord.data = coord_mod._with_legacy_keys({"devices": [_ev("CAR1", _week())]})
    seen = []
    hass.bus.async_listen(EVENT_PREFERENCES_CHANGED, seen.append)
    await _poll(coord, _two_cars(second=_week("04:00:00", 80.0)))
    await hass.async_block_till_done()
    assert seen == []


async def test_a_change_to_another_car_is_shown_before_a_write(
    hass, make_coord
) -> None:
    """Writing one car finds the other changed in the app since the last poll.

    It's reported then, and shown, so the next poll doesn't report it again.
    """
    coord = _coord(make_coord)
    seen = []
    hass.bus.async_listen(EVENT_PREFERENCES_CHANGED, seen.append)
    changed = _week("04:00:00", 80.0)
    await _set(
        coord,
        [
            _two_cars(second=changed),
            _two_cars(first=_week("04:00:00", 90.0), second=changed),
        ],
        car="CAR1",
        target_soc=90,
    )
    await hass.async_block_till_done()
    assert _reported(seen) == [
        ("CAR2", "outside_home_assistant", 80),
        ("CAR1", "home_assistant", 90),
    ]
    assert _target_shown(coord.data, "CAR2") == 80
    await _poll(coord, _two_cars(first=_week("04:00:00", 90.0), second=changed))
    await hass.async_block_till_done()
    assert len(seen) == 2
