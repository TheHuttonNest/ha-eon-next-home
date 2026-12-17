"""Tests for the Battery Level and Battery Level Read At sensors."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory

from custom_components.eon_next_home import sensor as s
from custom_components.eon_next_home.const import DOMAIN, QUERY_EV_DATA

DEVICE = {"identifiers": {(DOMAIN, "A-1")}}
READ_AT = "2026-12-04T21:50:00+00:00"


def _data(status):
    return {"devices": [{"deviceType": "ELECTRIC_VEHICLES", "status": status}]}


FULL = _data({"stateOfCharge": {"value": "65.00", "timestamp": READ_AT}})


def _sensor(data, key="battery_level"):
    coordinator = SimpleNamespace(data=data, account_number="A-1", device_info=DEVICE)
    description = next(d for d in s.SENSOR_DESCRIPTIONS if d.key == key)
    return s.EonNextEVSensor(coordinator, description)


def test_battery_level() -> None:
    sensor = _sensor(FULL)
    assert sensor.unique_id == "A-1_battery_level"
    assert sensor.name == "Battery Level"
    assert sensor.device_class is SensorDeviceClass.BATTERY
    assert sensor.state_class is SensorStateClass.MEASUREMENT
    assert sensor.native_unit_of_measurement == "%"
    assert sensor.native_value == 65.0
    assert sensor.extra_state_attributes == {"reading_at": READ_AT}


def test_battery_level_read_at() -> None:
    sensor = _sensor(FULL, "battery_level_read_at")
    assert sensor.unique_id == "A-1_battery_level_read_at"
    assert sensor.name == "Battery Level Read At"
    assert sensor.device_class is SensorDeviceClass.TIMESTAMP
    assert sensor.entity_category is EntityCategory.DIAGNOSTIC
    assert sensor.native_value == datetime(2026, 12, 4, 21, 50, tzinfo=UTC)


@pytest.mark.parametrize("timestamp", [None, "", "not a time"])
def test_read_at_is_unknown_without_a_usable_timestamp(timestamp) -> None:
    data = _data({"stateOfCharge": {"value": "65.00", "timestamp": timestamp}})
    assert _sensor(data, "battery_level_read_at").native_value is None


@pytest.mark.parametrize(
    "data",
    [
        None,
        {},
        {"devices": [{"deviceType": "ELECTRIC_VEHICLES"}]},
        _data(None),
        _data({}),
        _data({"stateOfCharge": None}),
        _data({"stateOfCharge": {"value": None}}),
    ],
)
def test_unknown_when_eon_does_not_report_it(data) -> None:
    assert _sensor(data).native_value is None


def test_a_reading_that_is_not_a_number_is_unknown() -> None:
    data = _data({"stateOfCharge": {"value": "x", "timestamp": READ_AT}})
    assert _sensor(data).native_value is None


async def test_setup_creates_it(hass: HomeAssistant) -> None:
    ev = SimpleNamespace(
        has_ev=True,
        data=FULL,
        account_number="A-1",
        device_info=DEVICE,
        # The platform listens for cars added to the account later
        async_add_listener=lambda _update: lambda: None,
    )
    data = SimpleNamespace(
        ev=ev,
        history=None,
        tariffs=SimpleNamespace(data={}),
        consumption=SimpleNamespace(fuels=[]),
        offered=set(),
        account=None,
        meter_info=None,
    )
    added = []
    await s.async_setup_entry(
        hass,
        SimpleNamespace(
            entry_id="E1", runtime_data=data, async_on_unload=lambda _unsub: None
        ),
        added.extend,
    )
    ids = [e.unique_id for e in added]
    assert ids.count("A-1_battery_level") == 1
    assert ids.count("A-1_battery_level_read_at") == 1


def test_the_ev_query_already_asks_for_it() -> None:
    # No extra requests: the main EV poll carries the value
    assert "stateOfCharge { value timestamp }" in QUERY_EV_DATA
