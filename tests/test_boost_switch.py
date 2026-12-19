"""Tests for the Boost Charge switch: errors reach the caller instead of only the log."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.eon_next_home.switch import (
    MUTATION_BOOST_CHARGE,
    EonNextEVBoostChargeSwitch,
)


def _switch(device_id="DEV1", dispatches=(), linked="DEV1"):
    coordinator = SimpleNamespace(
        data={"plannedDispatches": list(dispatches)},
        account_number="A-1",
        device_info={},
        device_id=device_id,
        async_linked_vehicle_id=AsyncMock(return_value=linked),
        async_graphql_mutation=AsyncMock(),
        async_request_refresh=AsyncMock(),
        async_add_listener=lambda *a, **k: lambda: None,
        command_lock=asyncio.Lock(),
    )
    switch = EonNextEVBoostChargeSwitch(coordinator)
    switch.async_write_ha_state = lambda: None
    return switch, coordinator


async def test_turn_on_boosts_then_refreshes() -> None:
    switch, coord = _switch()
    await switch.async_turn_on()
    coord.async_graphql_mutation.assert_awaited_once_with(
        MUTATION_BOOST_CHARGE, {"deviceId": "DEV1", "action": "BOOST"}
    )
    coord.async_request_refresh.assert_awaited_once()
    assert switch.is_on is True


async def test_turn_off_cancels() -> None:
    switch, coord = _switch(dispatches=[{"meta": {"source": "bump-charge"}}])
    await switch.async_turn_off()
    assert coord.async_graphql_mutation.await_args.args[1]["action"] == "CANCEL"
    assert switch.is_on is False


@pytest.mark.parametrize(
    "error",
    [
        UpdateFailed("GraphQL mutation failed: nope"),
        aiohttp.ClientConnectionError("down"),
        TimeoutError(),
    ],
)
async def test_failure_is_reported_and_rolls_back(error) -> None:
    switch, coord = _switch()
    coord.async_graphql_mutation.side_effect = error
    with pytest.raises(HomeAssistantError, match="^Couldn't start the boost charge"):
        await switch.async_turn_on()
    coord.async_request_refresh.assert_not_awaited()
    assert switch.is_on is False
    assert switch.assumed_state is False


async def test_cancel_failure_names_the_cancel() -> None:
    switch, coord = _switch(dispatches=[{"meta": {"source": "bump-charge"}}])
    coord.async_graphql_mutation.side_effect = UpdateFailed("nope")
    with pytest.raises(
        HomeAssistantError, match="^Couldn't cancel the boost charge: nope$"
    ):
        await switch.async_turn_off()
    assert switch.is_on is True


async def test_goes_to_the_car_linked_now_not_the_polled_one() -> None:
    # The last poll saw DEV1; E.ON has since been switched to DEV2
    switch, coord = _switch(device_id="DEV1", linked="DEV2")
    await switch.async_turn_on()
    coord.async_graphql_mutation.assert_awaited_once_with(
        MUTATION_BOOST_CHARGE, {"deviceId": "DEV2", "action": "BOOST"}
    )


async def test_refuses_with_no_car_linked() -> None:
    switch, coord = _switch(linked=None)
    with pytest.raises(
        HomeAssistantError,
        match="^Can't start the boost charge: E.ON Next has no car linked$",
    ):
        await switch.async_turn_on()
    coord.async_graphql_mutation.assert_not_awaited()
    assert switch.is_on is False
    assert switch.assumed_state is False


@pytest.mark.parametrize(
    "error",
    [UpdateFailed("nope"), aiohttp.ClientConnectionError("nope"), TimeoutError()],
)
async def test_refuses_when_the_linked_car_cant_be_read(error) -> None:
    switch, coord = _switch(dispatches=[{"meta": {"source": "bump-charge"}}])
    coord.async_linked_vehicle_id.side_effect = error
    with pytest.raises(
        HomeAssistantError,
        match="^Couldn't cancel the boost charge: couldn't check which car",
    ):
        await switch.async_turn_off()
    coord.async_graphql_mutation.assert_not_awaited()
    assert switch.is_on is True
    assert switch.assumed_state is False


async def test_holds_the_command_lock_from_finding_the_car_to_sending() -> None:
    # Another car can't be chosen in between
    switch, coord = _switch()

    async def locked(*_):
        assert coord.command_lock.locked()
        return "DEV1"

    coord.async_linked_vehicle_id = AsyncMock(side_effect=locked)
    coord.async_graphql_mutation = AsyncMock(side_effect=locked)
    await switch.async_turn_on()
    coord.async_graphql_mutation.assert_awaited_once()
    assert not coord.command_lock.locked()
