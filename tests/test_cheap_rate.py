"""Tests for the electricity meter's Cheap Rate and Effective Rate.

On Next Drive Smart, E.ON bills the whole home at the off-peak rate in the
overnight window and while one of its smart-charging slots is running (boost
charging is billed at the normal rate). These two entities say when that is,
and what rate the home is really paying.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.eon_next_home import binary_sensor as bs
from custom_components.eon_next_home import energy_entity
from custom_components.eon_next_home import sensor as sn
from custom_components.eon_next_home.energy import FuelTariff, RateWindow

UTC = dt_util.UTC
NOW = datetime(2026, 12, 5, 14, 0, tzinfo=UTC)
OFF_PEAK, PEAK = 0.065, 0.34322
DEVICE = {"identifiers": {("eon_next_home", "A-1")}}


def _tariff(windows=None):
    if windows is None:
        windows = [
            RateWindow(
                datetime(2026, 12, 5, 0, 0, tzinfo=UTC),
                datetime(2026, 12, 5, 6, 0, tzinfo=UTC),
                OFF_PEAK,
            ),
            RateWindow(
                datetime(2026, 12, 5, 6, 0, tzinfo=UTC),
                datetime(2026, 12, 6, 0, 0, tzinfo=UTC),
                PEAK,
            ),
        ]
    return FuelTariff(
        fuel="electricity",
        tariff_type="ElectricityTariffType",
        display_name="Next Drive Smart",
        product_code="NDS",
        tariff_code="E-1R-NDS-C",
        standing_charge=0.5,
        windows=windows,
    )


def _slot(start, end, source="smart-charge"):
    return {"start": start, "end": end, "meta": {"source": source}}


def _coordinators(tariff, slots=()):
    listeners = []
    tariffs = SimpleNamespace(
        data={"electricity": tariff},
        account_number="A-1",
        meter_device_info=lambda fuel: DEVICE,
        last_update_success=True,
        async_add_listener=lambda *a, **k: lambda: None,
    )
    ev = SimpleNamespace(
        data={"plannedDispatches": list(slots)},
        last_update_success=True,
        async_add_listener=lambda cb, *a: (
            listeners.append(cb) or (lambda: listeners.remove(cb))
        ),
        listeners=listeners,
    )
    return tariffs, ev


def _at(when):
    return patch("homeassistant.util.dt.utcnow", return_value=when)


DAYTIME_SLOT = _slot("2026-12-05T13:30:00+00:00", "2026-12-05T14:30:00+00:00")


@pytest.mark.parametrize(
    "when, slots, on, reason, rate",
    [
        # Overnight window
        (datetime(2026, 12, 5, 2, 0, tzinfo=UTC), [], True, "off_peak", OFF_PEAK),
        # Overnight window and a slot: off-peak is the reason
        (
            datetime(2026, 12, 5, 2, 0, tzinfo=UTC),
            [_slot("2026-12-05T01:30:00+00:00", "2026-12-05T04:00:00+00:00")],
            True,
            "off_peak",
            OFF_PEAK,
        ),
        # Daytime, no slot
        (NOW, [], False, None, PEAK),
        # Daytime smart slot: whole home at the off-peak rate
        (NOW, [DAYTIME_SLOT], True, "smart_charge_slot", OFF_PEAK),
        # A boost slot doesn't count
        (
            NOW,
            [
                _slot(
                    "2026-12-05T13:30:00+00:00",
                    "2026-12-05T14:30:00+00:00",
                    "bump-charge",
                )
            ],
            False,
            None,
            PEAK,
        ),
        # Slot over / not started yet (end is exclusive, start inclusive)
        (datetime(2026, 12, 5, 14, 30, tzinfo=UTC), [DAYTIME_SLOT], False, None, PEAK),
        (
            datetime(2026, 12, 5, 13, 30, tzinfo=UTC),
            [DAYTIME_SLOT],
            True,
            "smart_charge_slot",
            OFF_PEAK,
        ),
        (
            datetime(2026, 12, 5, 13, 29, 59, tzinfo=UTC),
            [DAYTIME_SLOT],
            False,
            None,
            PEAK,
        ),
        # Slots that can't be placed in time, or with no type
        (NOW, [_slot("2026-12-05T13:30:00", "2026-12-05T14:30:00")], False, None, PEAK),
        (
            NOW,
            [
                {
                    "start": "2026-12-05T13:30:00+00:00",
                    "end": "2026-12-05T14:30:00+00:00",
                }
            ],
            False,
            None,
            PEAK,
        ),
        (
            NOW,
            [_slot("", "2026-12-05T14:30:00+00:00"), _slot(None, None)],
            False,
            None,
            PEAK,
        ),
    ],
)
def test_cheap_rate_and_effective_rate(when, slots, on, reason, rate) -> None:
    tariffs, ev = _coordinators(_tariff(), slots)
    cheap = bs.EonNextCheapRateBinarySensor(tariffs, ev)
    effective = sn.EonNextEffectiveRateSensor(tariffs, ev)
    with _at(when):
        assert cheap.is_on is on
        assert cheap.extra_state_attributes == {"reason": reason}
        assert effective.native_value == rate
        assert effective.extra_state_attributes == {"reason": reason}


def test_identity() -> None:
    tariffs, ev = _coordinators(_tariff())
    cheap = bs.EonNextCheapRateBinarySensor(tariffs, ev)
    effective = sn.EonNextEffectiveRateSensor(tariffs, ev)
    assert cheap.unique_id == "A-1_electricity_cheap_rate"
    assert cheap.name == "Cheap Rate"
    assert effective.unique_id == "A-1_electricity_effective_rate"
    assert effective.name == "Effective Rate"
    assert effective.native_unit_of_measurement == "GBP/kWh"
    assert cheap.device_info is DEVICE and effective.device_info is DEVICE


def test_without_an_off_peak_rate_or_a_tariff() -> None:
    # One rate all day: nothing is cheaper
    flat = _tariff(
        [
            RateWindow(
                datetime(2026, 12, 5, 0, 0, tzinfo=UTC),
                datetime(2026, 12, 6, 0, 0, tzinfo=UTC),
                PEAK,
            )
        ]
    )
    tariffs, ev = _coordinators(flat, [DAYTIME_SLOT])
    cheap = bs.EonNextCheapRateBinarySensor(tariffs, ev)
    effective = sn.EonNextEffectiveRateSensor(tariffs, ev)
    with _at(NOW):
        assert cheap.is_on is None
        assert cheap.extra_state_attributes == {"reason": None}
        assert effective.native_value == PEAK

    tariffs, ev = _coordinators(None, [DAYTIME_SLOT])
    cheap = bs.EonNextCheapRateBinarySensor(tariffs, ev)
    effective = sn.EonNextEffectiveRateSensor(tariffs, ev)
    with _at(NOW):
        assert cheap.is_on is None
        assert effective.native_value is None
        assert effective.extra_state_attributes == {"reason": None}


def test_a_plan_that_cant_be_read_doesnt_make_it_cheap() -> None:
    # The EV updates are failing (beyond the blips they ride out): the last plan
    # read may have changed since, so only the tariff's own hours count
    tariffs, ev = _coordinators(_tariff(), [DAYTIME_SLOT])
    ev.last_update_success = False
    cheap = bs.EonNextCheapRateBinarySensor(tariffs, ev)
    effective = sn.EonNextEffectiveRateSensor(tariffs, ev)
    with _at(NOW):
        assert cheap.is_on is False
        assert cheap.extra_state_attributes == {"reason": None}
        assert effective.native_value == PEAK
    # The overnight window doesn't depend on the plan
    with _at(datetime(2026, 12, 5, 2, 0, tzinfo=UTC)):
        assert cheap.is_on is True
        assert cheap.extra_state_attributes == {"reason": "off_peak"}


def test_no_ev_data_means_no_slots() -> None:
    tariffs, ev = _coordinators(_tariff())
    ev.data = None
    with _at(NOW):
        assert bs.EonNextCheapRateBinarySensor(tariffs, ev).is_on is False
    assert energy_entity.smart_slots(None) == []


def test_a_gap_in_the_rate_windows_isnt_mistaken_for_off_peak() -> None:
    # No window covers 07:00 (rate unknown); a smart slot still makes it cheap
    windows = [
        RateWindow(
            datetime(2026, 12, 5, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 5, 6, 0, tzinfo=UTC),
            OFF_PEAK,
        ),
        RateWindow(
            datetime(2026, 12, 5, 8, 0, tzinfo=UTC),
            datetime(2026, 12, 6, 0, 0, tzinfo=UTC),
            PEAK,
        ),
    ]
    tariffs, ev = _coordinators(_tariff(windows))
    with _at(datetime(2026, 12, 5, 7, 0, tzinfo=UTC)):
        assert bs.EonNextCheapRateBinarySensor(tariffs, ev).is_on is False
        assert sn.EonNextEffectiveRateSensor(tariffs, ev).native_value is None
    tariffs, ev = _coordinators(
        _tariff(windows),
        [_slot("2026-12-05T06:30:00+00:00", "2026-12-05T07:30:00+00:00")],
    )
    with _at(datetime(2026, 12, 5, 7, 0, tzinfo=UTC)):
        assert bs.EonNextCheapRateBinarySensor(tariffs, ev).is_on is True
        assert sn.EonNextEffectiveRateSensor(tariffs, ev).native_value == OFF_PEAK


def test_smart_slots_sorted_and_filtered() -> None:
    data = {
        "plannedDispatches": [
            _slot("2026-12-05T20:00:00+00:00", "2026-12-05T21:00:00+00:00"),
            _slot(
                "2026-12-05T13:00:00+00:00", "2026-12-05T14:00:00+00:00", "bump-charge"
            ),
            _slot("2026-12-05T10:00:00+00:00", "2026-12-05T11:00:00+00:00"),
        ]
    }
    assert [s.hour for s, _ in energy_entity.smart_slots(data)] == [10, 20]
    # Every slot, boost included, for Smart Charge Slot Active and Plan Late
    assert [s.hour for s, _ in energy_entity.smart_slots(data, smart_only=False)] == [
        10,
        13,
        20,
    ]


def _setup_data(tariff):
    """hass.data for an account with no EV and only the given electricity tariff."""
    return SimpleNamespace(
        ev=SimpleNamespace(
            has_ev=False,
            data=None,
            last_update_success=True,
            async_add_listener=lambda *a, **k: lambda: None,
        ),
        tariffs=SimpleNamespace(
            data={"electricity": tariff} if tariff else {},
            account_number="A-1",
            meter_device_info=lambda fuel: DEVICE,
            last_update_success=True,
            async_add_listener=lambda *a, **k: lambda: None,
        ),
        consumption=SimpleNamespace(fuels=[]),
        offered=set(),
        history=None,
        meter_info=None,
        account=None,
    )


@pytest.mark.parametrize(
    "tariff, off_peak, cheap",
    [
        # Two rates: all three
        (_tariff(), True, True),
        # Time-of-use windows but one distinct rate: Off-Peak and Cheap Rate
        # would be unknown for good, so none of the three
        (
            _tariff(
                [
                    RateWindow(
                        datetime(2026, 12, 5, 0, 0, tzinfo=UTC),
                        datetime(2026, 12, 5, 6, 0, tzinfo=UTC),
                        PEAK,
                    ),
                    RateWindow(
                        datetime(2026, 12, 5, 6, 0, tzinfo=UTC),
                        datetime(2026, 12, 6, 0, 0, tzinfo=UTC),
                        PEAK,
                    ),
                ]
            ),
            False,
            False,
        ),
        # Flat tariff
        (_tariff([]), False, False),
        # No electricity tariff
        (None, False, False),
    ],
)
async def test_the_new_entities_need_an_off_peak_rate(
    hass, tariff, off_peak, cheap
) -> None:
    data = _setup_data(tariff)
    entry = SimpleNamespace(entry_id="E1", runtime_data=data)
    added = []
    await bs.async_setup_entry(hass, entry, added.extend)
    await sn.async_setup_entry(hass, entry, added.extend)
    kinds = {type(e) for e in added}
    assert (bs.EonNextOffPeakBinarySensor in kinds) is off_peak
    assert (bs.EonNextCheapRateBinarySensor in kinds) is cheap
    assert (sn.EonNextEffectiveRateSensor in kinds) is cheap
    # Both follow the EV coordinator as well as the tariff
    for e in added:
        if isinstance(
            e, (bs.EonNextCheapRateBinarySensor, sn.EonNextEffectiveRateSensor)
        ):
            assert e._ev is data.ev


async def test_updates_follow_the_ev_and_wake_at_each_slot_boundary(hass) -> None:
    tariffs, ev = _coordinators(
        _tariff(),
        [DAYTIME_SLOT, _slot("2026-12-05T20:00:00+00:00", "2026-12-05T21:00:00+00:00")],
    )
    cheap = bs.EonNextCheapRateBinarySensor(tariffs, ev)
    cheap.hass = hass
    cheap.entity_id = "binary_sensor.electricity_cheap_rate"
    tracked = []

    def track(_hass, action, when):
        tracked.append(when)
        return lambda: tracked.append(("cancelled", when))

    with (
        _at(NOW),
        patch.object(energy_entity, "async_track_point_in_utc_time", side_effect=track),
        patch.object(cheap, "async_write_ha_state") as write,
    ):
        await cheap.async_added_to_hass()
        # The tariff's next change (midnight) and the slot's end (14:30)
        assert datetime(2026, 12, 5, 14, 30, tzinfo=UTC) in tracked
        assert len(ev.listeners) == 1

        # A new plan from the EV coordinator: re-plan the wake-up, show the new state
        tracked.clear()
        ev.data = {
            "plannedDispatches": [
                _slot("2026-12-05T15:00:00+00:00", "2026-12-05T16:00:00+00:00")
            ]
        }
        ev.listeners[0]()
        assert tracked == [
            ("cancelled", datetime(2026, 12, 5, 14, 30, tzinfo=UTC)),
            datetime(2026, 12, 5, 15, 0, tzinfo=UTC),
        ]
        write.assert_called_once()

        # At the slot boundary: show the state and plan the next one
        tracked.clear()
        write.reset_mock()
        with _at(datetime(2026, 12, 5, 15, 0, tzinfo=UTC)):
            cheap._at_slot_boundary(datetime(2026, 12, 5, 15, 0, tzinfo=UTC))
            assert cheap.is_on is True
        assert tracked == [datetime(2026, 12, 5, 16, 0, tzinfo=UTC)]
        write.assert_called_once()

        # No more slots: nothing to wake for
        tracked.clear()
        ev.data = {"plannedDispatches": []}
        ev.listeners[0]()
        assert tracked == [("cancelled", datetime(2026, 12, 5, 16, 0, tzinfo=UTC))]

        await cheap.async_will_remove_from_hass()
        assert cheap._unsub_slot is None


async def test_removing_cancels_a_pending_wake_up(hass) -> None:
    tariffs, ev = _coordinators(_tariff(), [DAYTIME_SLOT])
    cheap = bs.EonNextCheapRateBinarySensor(tariffs, ev)
    cheap.hass = hass
    cancelled = []
    with (
        _at(NOW),
        patch.object(
            energy_entity,
            "async_track_point_in_utc_time",
            side_effect=lambda *a: lambda: cancelled.append(True),
        ),
    ):
        cheap._schedule_slot()
        await cheap.async_will_remove_from_hass()
    assert cancelled and cancelled[0] is True
    assert cheap._unsub_slot is None


def test_the_next_slot_boundary_is_in_the_future() -> None:
    tariffs, ev = _coordinators(_tariff(), [DAYTIME_SLOT])
    cheap = bs.EonNextCheapRateBinarySensor(tariffs, ev)
    cheap.hass = object()
    seen = []
    with (
        _at(NOW + timedelta(hours=1)),
        patch.object(
            energy_entity,
            "async_track_point_in_utc_time",
            side_effect=lambda *a: seen.append(a[2]) or (lambda: None),
        ),
    ):
        cheap._schedule_slot()
    # The slot is over: nothing to schedule
    assert seen == []
