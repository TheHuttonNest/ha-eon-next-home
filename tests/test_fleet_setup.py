"""Accounts with several cars, with the whole integration set up.

These set up every platform together, as Home Assistant does, so they catch
what building entities one at a time can't: the order platforms load in
(entity IDs come from the device name), one-car accounts, cars added later
and what a write to a car shows straight afterwards.
"""

from __future__ import annotations

import copy
from datetime import timedelta
from unittest.mock import patch

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from test_auth_and_coordinator import ACCOUNT, _ev, _integration_entry
from test_energy import FakeKraken, _no_sleep

from custom_components.eon_next_home.const import (
    DOMAIN,
    EVENT_PREFERENCES_CHANGED,
    MUTATION_SET_DEVICE_PREFS,
)

DAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY")
QUERY = "custom_components.eon_next_home.coordinator.EonNextEVCoordinator.async_graphql_query"
MUTATE = (
    "custom_components.eon_next_home.coordinator.EonNextEVCoordinator."
    "async_graphql_mutation"
)


def _week(at="04:00:00", soc=100.0):
    return [{"dayOfWeek": d, "time": at, "max": soc} for d in DAYS]


def _car(car_id, make, model):
    return _ev(car_id, schedules=_week(), make=make, model=model)


class _KrakenCars(FakeKraken):
    """An account whose cars (and their plans) a test can change."""

    def __init__(self, *cars) -> None:
        super().__init__()
        self.cars = list(cars)
        self.plans: dict[str, list] = {}

    async def query(self, _self, query, variables=None):
        if "GetEVData" in query or "GetDevicePreferences" in query:
            return {"devices": copy.deepcopy(self.cars), "ocppConnection": None}
        if "GetDispatches" in query:
            return {"flexPlannedDispatches": self.plans.get(variables["deviceId"], [])}
        if "ChargingHistory" in query:
            return {}
        return await super().query(_self, query, variables)

    async def mutate(self, mutation, variables):
        """Patched in as a bound method, so it gets no coordinator argument."""
        assert mutation == MUTATION_SET_DEVICE_PREFS
        data = variables["input"]
        for car in self.cars:
            if car["id"] == data["deviceId"]:
                car["preferences"] = {
                    "schedules": [
                        {**s, "time": s["time"] + ":00", "max": float(s["max"])}
                        for s in data["schedules"]
                    ]
                }
        return {}


async def _start(hass, fake):
    entry = _integration_entry(hass)
    with (
        patch(QUERY, new=lambda self, q, v=None: fake.query(self, q, v)),
        patch("custom_components.eon_next_home.energy.asyncio.sleep", _no_sleep),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def _poll(hass, entry, fake):
    with patch(QUERY, new=lambda self, q, v=None: fake.query(self, q, v)):
        await entry.runtime_data.ev.async_refresh()
        await hass.async_block_till_done()


def _fleet_entities(hass, entry):
    return {
        e.unique_id: e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if "_fleet_" in e.unique_id
    }


async def test_one_car_gets_no_second_device(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    entry = await _start(hass, _KrakenCars(_car("CAR1", "Skoda", "Enyaq")))
    # The original EV entities already cover a single car
    assert _fleet_entities(hass, entry) == {}


async def test_each_car_gets_a_named_device_whichever_platform_loads_first(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    fake = _KrakenCars(_car("CAR1", "Skoda", "Enyaq"), _car("CAR2", "CUPRA", "Raval"))
    entry = await _start(hass, fake)
    ids = _fleet_entities(hass, entry)
    # Entity IDs from the car's device, never from the entry title (which holds
    # the account number on a real install)
    assert not [i for i in ids.values() if "mock_title" in i or "a_1234abcd" in i]
    assert ids[f"{ACCOUNT}_fleet_CAR1_target_charge"] == (
        "number.e_on_skoda_enyaq_target_charge"
    )
    assert ids[f"{ACCOUNT}_fleet_CAR2_smart_charging"] == (
        "switch.e_on_cupra_raval_smart_charging"
    )
    assert ids[f"{ACCOUNT}_fleet_charging_now"].startswith("sensor.")
    names = {
        d.name
        for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        if any("_fleet_" in i[1] for i in d.identifiers)
    }
    assert names == {"E.ON Skoda Enyaq", "E.ON CUPRA Raval"}


async def test_two_cars_of_the_same_model_get_their_own_names(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    fake = _KrakenCars(_car("CAR1", "Skoda", "Enyaq"), _car("CAR2", "Skoda", "Enyaq"))
    entry = await _start(hass, fake)
    ids = _fleet_entities(hass, entry)
    assert ids[f"{ACCOUNT}_fleet_CAR1_target_charge"] == (
        "number.e_on_skoda_enyaq_1_target_charge"
    )
    assert ids[f"{ACCOUNT}_fleet_CAR2_target_charge"] == (
        "number.e_on_skoda_enyaq_2_target_charge"
    )


async def test_same_model_numbers_follow_the_car_not_eons_order(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    # E.ON lists CAR2 first; numbering goes by device ID, so CAR1 is still 1
    fake = _KrakenCars(_car("CAR2", "Skoda", "Enyaq"), _car("CAR1", "Skoda", "Enyaq"))
    entry = await _start(hass, fake)
    ids = _fleet_entities(hass, entry)
    assert ids[f"{ACCOUNT}_fleet_CAR1_target_charge"] == (
        "number.e_on_skoda_enyaq_1_target_charge"
    )
    assert ids[f"{ACCOUNT}_fleet_CAR2_target_charge"] == (
        "number.e_on_skoda_enyaq_2_target_charge"
    )


async def test_a_car_added_later_appears_without_a_reload(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    fake = _KrakenCars(_car("CAR1", "Skoda", "Enyaq"))
    entry = await _start(hass, fake)
    assert _fleet_entities(hass, entry) == {}

    fake.cars.append(_car("CAR2", "CUPRA", "Raval"))
    await _poll(hass, entry, fake)
    ids = _fleet_entities(hass, entry)
    assert f"{ACCOUNT}_fleet_CAR1_target_charge" in ids
    assert f"{ACCOUNT}_fleet_CAR2_target_charge" in ids
    assert (
        float(hass.states.get(ids[f"{ACCOUNT}_fleet_CAR2_target_charge"]).state) == 100
    )
    # Offered, so the new devices can't be deleted while in use
    assert f"{ACCOUNT}_fleet_CAR2_boost_charge" in entry.runtime_data.offered

    # Another poll adds nothing twice
    await _poll(hass, entry, fake)
    assert _fleet_entities(hass, entry) == ids


async def test_the_first_cars_control_is_not_reported_as_an_outside_change(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    fake = _KrakenCars(_car("CAR1", "Skoda", "Enyaq"), _car("CAR2", "CUPRA", "Raval"))
    entry = await _start(hass, fake)
    seen = []
    hass.bus.async_listen(EVENT_PREFERENCES_CHANGED, seen.append)
    with (
        patch(QUERY, new=lambda self, q, v=None: fake.query(self, q, v)),
        patch(MUTATE, new=fake.mutate),
    ):
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": "number.e_on_skoda_enyaq_target_charge", "value": 80},
            blocking=True,
        )
        await hass.async_block_till_done()
    # Straight away, the per-car control and the original one agree
    assert float(hass.states.get("number.e_on_skoda_enyaq_target_charge").state) == 80
    original = next(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.domain == "number" and "_fleet_" not in e.unique_id
    )
    assert float(hass.states.get(original).state) == 80

    await _poll(hass, entry, fake)
    assert [(e.data["changed_by"], e.data["target_charge"]) for e in seen] == [
        ("home_assistant", 80)
    ]


async def test_the_per_car_control_follows_a_change_made_by_the_original(
    recorder_mock, hass, enable_custom_integrations
) -> None:
    fake = _KrakenCars(_car("CAR1", "Skoda", "Enyaq"), _car("CAR2", "CUPRA", "Raval"))
    entry = await _start(hass, fake)
    with (
        patch(QUERY, new=lambda self, q, v=None: fake.query(self, q, v)),
        patch(MUTATE, new=fake.mutate),
    ):
        await entry.runtime_data.ev.async_set_charge_preferences(target_soc=80)
        await hass.async_block_till_done()
    # No poll in between: one copy of the preferences, so no stale value
    assert float(hass.states.get("number.e_on_skoda_enyaq_target_charge").state) == 80
    assert float(hass.states.get("number.e_on_cupra_raval_target_charge").state) == 100


async def test_car_charging_now_changes_when_a_slot_starts_and_ends(
    recorder_mock, hass, enable_custom_integrations, freezer
) -> None:
    start = dt_util.utcnow().replace(microsecond=0) + timedelta(minutes=10)
    end = start + timedelta(minutes=30)
    fake = _KrakenCars(_car("CAR1", "Skoda", "Enyaq"), _car("CAR2", "CUPRA", "Raval"))
    fake.plans["CAR2"] = [
        {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "type": "SMART",
            "energyAddedKwh": "-3.0",
        }
    ]
    entry = await _start(hass, fake)
    now_id = _fleet_entities(hass, entry)[f"{ACCOUNT}_fleet_charging_now"]
    assert hass.states.get(now_id).state == "none"

    # No poll at either moment: the sensor's own timer changes it
    freezer.move_to(start + timedelta(seconds=1))
    async_fire_time_changed(hass, start + timedelta(seconds=1))
    await hass.async_block_till_done()
    assert hass.states.get(now_id).state == "CUPRA Raval"

    freezer.move_to(end + timedelta(seconds=1))
    async_fire_time_changed(hass, end + timedelta(seconds=1))
    await hass.async_block_till_done()
    assert hass.states.get(now_id).state == "none"
    assert DOMAIN in hass.config.components
