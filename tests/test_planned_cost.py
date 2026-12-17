"""Tests for Smart Charge Planned Cost.

What E.ON's planned charging will cost: smart-charging slots at the off-peak
rate (billed for the whole home on Next Drive Smart while one runs), boost and
test slots at the rate in force while they run.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.util import dt as dt_util

from custom_components.eon_next_home import sensor as sn
from custom_components.eon_next_home.const import DOMAIN
from custom_components.eon_next_home.energy import FuelTariff, RateWindow

UTC = dt_util.UTC
OFF_PEAK, PEAK = 0.065, 0.34322
TARIFF_DEVICE = {"identifiers": {(DOMAIN, "A-1_energy")}}
CAR_DEVICE = {"identifiers": {(DOMAIN, "A-1")}}


def _at(hour, minute=0, day=6):
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def _tariff(windows=None, unit_rate=None):
    if windows is None:
        windows = [
            RateWindow(_at(0), _at(7), OFF_PEAK),
            RateWindow(_at(7), _at(0, day=7), PEAK),
            RateWindow(_at(0, day=7), _at(7, day=7), OFF_PEAK),
        ]
    return FuelTariff(
        fuel="electricity",
        tariff_type="ElectricityTariffType",
        display_name="Next Drive Smart",
        product_code="NDS",
        tariff_code="E-1R-NDS-C",
        standing_charge=0.5,
        unit_rate=unit_rate,
        windows=windows,
    )


def _slot(start, end, kwh, source="smart-charge"):
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "delta": kwh,
        "meta": {"source": source},
    }


def _sensor(tariff, slots=(), ev_data=..., ev_ok=True, tariff_ok=True):
    tariffs = SimpleNamespace(
        data={"electricity": tariff},
        account_number="A-1",
        device_info=TARIFF_DEVICE,
        meter_device_info=lambda fuel: TARIFF_DEVICE,
        last_update_success=tariff_ok,
        async_add_listener=lambda *a, **k: lambda: None,
    )
    ev = SimpleNamespace(
        data={"plannedDispatches": list(slots)} if ev_data is ... else ev_data,
        device_info=CAR_DEVICE,
        last_update_success=ev_ok,
        async_add_listener=lambda *a, **k: lambda: None,
    )
    return sn.EonNextPlannedCostSensor(tariffs, ev)


def test_the_sensor() -> None:
    sensor = _sensor(_tariff())
    assert sensor.name == "Smart Charge Planned Cost"
    assert sensor.unique_id == "A-1_electricity_smart_charge_planned_cost"
    assert sensor.device_info is CAR_DEVICE
    assert sensor.device_class is SensorDeviceClass.MONETARY
    assert sensor.native_unit_of_measurement == "GBP"
    assert sensor.suggested_display_precision == 2
    assert sensor.icon == "mdi:cash-clock"


def test_smart_slots_are_priced_off_peak_even_in_the_day() -> None:
    sensor = _sensor(
        _tariff(), [_slot(_at(2), _at(4), "-20.0"), _slot(_at(15), _at(16), "-7.5")]
    )
    # (20 + 7.5) kWh at 6.5p
    assert sensor.native_value == 1.79
    assert sensor.extra_state_attributes == {
        "slots": [
            {
                "start": _at(2).isoformat(),
                "end": _at(4).isoformat(),
                "energy_kwh": 20.0,
                "source": "smart-charge",
                "rate": OFF_PEAK,
                "cost": 1.3,
            },
            {
                "start": _at(15).isoformat(),
                "end": _at(16).isoformat(),
                "energy_kwh": 7.5,
                "source": "smart-charge",
                "rate": OFF_PEAK,
                "cost": 0.49,
            },
        ]
    }


@pytest.mark.parametrize("source", ["bump-charge", "test-charge", None])
def test_other_slots_are_priced_at_the_rate_while_they_run(source) -> None:
    sensor = _sensor(_tariff(), [_slot(_at(18), _at(18, 30), -3, source)])
    slot = sensor.extra_state_attributes["slots"][0]
    assert (slot["rate"], slot["cost"]) == (PEAK, 1.03)
    assert sensor.native_value == 1.03


def test_a_slot_over_a_rate_change_is_priced_by_time() -> None:
    # 06:00-08:00: an hour off-peak, an hour peak
    sensor = _sensor(_tariff(), [_slot(_at(6), _at(8), -10, "bump-charge")])
    slot = sensor.extra_state_attributes["slots"][0]
    assert slot["rate"] == round((OFF_PEAK + PEAK) / 2, 7)
    assert slot["cost"] == round(10 * round((OFF_PEAK + PEAK) / 2, 7), 2)


def test_a_slot_over_two_rate_changes() -> None:
    # 23:00-01:00 over midnight: an hour each. 06:00-07:10: 60 min off-peak,
    # 10 min peak, an average with more places than the 7 kept
    sensor = _sensor(
        _tariff(),
        [
            _slot(_at(23, day=6), _at(1, day=7), -6, "bump-charge"),
            _slot(_at(6), _at(7, 10), -6, "bump-charge"),
        ],
    )
    first, second = sensor.extra_state_attributes["slots"]
    assert first["rate"] == round((PEAK + OFF_PEAK) / 2, 7)
    assert second["rate"] == 0.1047457


def test_a_flat_tariff_prices_every_slot_at_its_rate() -> None:
    sensor = _sensor(
        _tariff([], unit_rate=0.25),
        [_slot(_at(2), _at(4), -10), _slot(_at(15), _at(16), -2, "bump-charge")],
    )
    assert [s["rate"] for s in sensor.extra_state_attributes["slots"]] == [0.25, 0.25]
    assert sensor.native_value == 3.0


def test_one_rate_in_every_window_prices_smart_slots_at_it() -> None:
    windows = [
        RateWindow(_at(0), _at(12), PEAK),
        RateWindow(_at(12), _at(0, day=7), PEAK),
    ]
    sensor = _sensor(_tariff(windows), [_slot(_at(2), _at(4), -10)])
    assert sensor.extra_state_attributes["slots"][0]["rate"] == PEAK


def test_nothing_planned_costs_nothing() -> None:
    sensor = _sensor(_tariff(), [])
    assert sensor.native_value == 0
    assert sensor.extra_state_attributes == {"slots": []}


@pytest.mark.parametrize(
    "slot",
    [
        # No energy figure
        _slot(_at(2), _at(4), None),
        _slot(_at(2), _at(4), "lots"),
        # Can't be placed in time
        {
            "start": "2026-12-06T15:00:00",
            "end": "2026-12-06T16:00:00",
            "delta": -2,
            "meta": {"source": "bump-charge"},
        },
        {
            "start": "",
            "end": _at(16).isoformat(),
            "delta": -2,
            "meta": {"source": "bump-charge"},
        },
        {
            "start": _at(15).isoformat(),
            "end": None,
            "delta": -2,
            "meta": {"source": "bump-charge"},
        },
        # Outside the known rates
        _slot(_at(12, day=8), _at(13, day=8), -2, "bump-charge"),
        # Partly outside them
        _slot(_at(6, day=7), _at(8, day=7), -2, "bump-charge"),
    ],
)
def test_a_slot_that_cannot_be_priced_leaves_the_total_unknown(slot) -> None:
    sensor = _sensor(_tariff(), [_slot(_at(2), _at(4), -10), slot])
    assert sensor.native_value is None
    priced = sensor.extra_state_attributes["slots"]
    assert priced[0]["cost"] == 0.65
    assert priced[1]["cost"] is None


def test_a_smart_slot_that_cannot_be_placed_is_not_priced() -> None:
    # As for Electricity Cheap Rate: a slot that can't be placed in time isn't trusted
    slot = {
        "start": "2026-12-06T15:00:00",
        "end": "2026-12-06T16:00:00",
        "delta": -2,
        "meta": {"source": "smart-charge"},
    }
    priced = _sensor(_tariff(), [slot]).extra_state_attributes["slots"][0]
    assert priced["rate"] is None


def test_a_slot_with_no_length_takes_the_rate_at_its_start() -> None:
    sensor = _sensor(
        _tariff(),
        [
            _slot(_at(18), _at(18), -1, "bump-charge"),
            _slot(_at(18), _at(17), -1, "bump-charge"),
        ],
    )
    assert [s["rate"] for s in sensor.extra_state_attributes["slots"]] == [PEAK, PEAK]


def test_no_plan_read_yet_is_unknown() -> None:
    sensor = _sensor(_tariff(), ev_data=None)
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {"slots": []}


def test_no_tariff_is_unknown() -> None:
    sensor = _sensor(None, [_slot(_at(2), _at(4), -10)])
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {"slots": []}


@pytest.mark.parametrize(
    "ev_ok, tariff_ok, available",
    [(True, True, True), (False, True, False), (True, False, False)],
)
def test_available_only_while_both_can_be_read(ev_ok, tariff_ok, available) -> None:
    assert _sensor(_tariff(), ev_ok=ev_ok, tariff_ok=tariff_ok).available is available


def test_the_total_adds_the_rounded_slot_costs() -> None:
    # Each slot costs 1.004, shown as 1.00: the total is 3.00 as the slots show, not 3.01
    sensor = _sensor(
        _tariff([], unit_rate=1.0), [_slot(_at(15), _at(16), -1.004, "bump-charge")] * 3
    )
    assert [s["cost"] for s in sensor.extra_state_attributes["slots"]] == [
        1.0,
        1.0,
        1.0,
    ]
    assert sensor.native_value == 3.0


def _setup_data(tariff, has_ev):
    return SimpleNamespace(
        ev=SimpleNamespace(
            has_ev=has_ev,
            data=None,
            account_number="A-1",
            device_info=CAR_DEVICE,
            async_add_listener=lambda *a, **k: lambda: None,
        ),
        tariffs=SimpleNamespace(
            data={"electricity": tariff} if tariff else {},
            account_number="A-1",
            device_info=TARIFF_DEVICE,
            meter_device_info=lambda fuel: TARIFF_DEVICE,
            last_update_success=True,
            async_add_listener=lambda *a, **k: lambda: None,
        ),
        consumption=SimpleNamespace(fuels=[]),
        offered=set(),
        meter_info=None,
        account=None,
        history=None,
    )


@pytest.mark.parametrize(
    "tariff, has_ev, created",
    [
        (_tariff(), True, True),
        # A flat tariff can still be priced
        (_tariff([], unit_rate=0.25), True, True),
        (_tariff(), False, False),
        (None, True, False),
    ],
)
async def test_created_with_a_car_and_an_electricity_tariff(
    hass, tariff, has_ev, created
) -> None:
    data = _setup_data(tariff, has_ev)
    added = []
    await sn.async_setup_entry(
        hass,
        SimpleNamespace(
            entry_id="E1", runtime_data=data, async_on_unload=lambda _unsub: None
        ),
        added.extend,
    )
    found = [e for e in added if isinstance(e, sn.EonNextPlannedCostSensor)]
    assert len(found) == int(created)
    if created:
        assert found[0]._ev is data.ev
