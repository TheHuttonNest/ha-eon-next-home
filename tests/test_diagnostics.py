"""Tests for the diagnostics download: useful, and nothing secret or personal in it."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.const import CONF_API_KEY
from homeassistant.helpers.json import JSONEncoder
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.eon_next_home.const import (
    CONF_ACCOUNT_NUMBER,
    CONF_DEVICE_ID,
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    CONF_TOKEN_EXPIRY,
    CONF_VEHICLE_ID,
    DOMAIN,
)
from custom_components.eon_next_home.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.eon_next_home.energy import EonNextData, FuelTariff, RateWindow
from custom_components.eon_next_home.meter_info import parse_meter_info

R = "**REDACTED**"
UTC = datetime.fromisoformat("2026-12-05T00:00:00+00:00").tzinfo

EV_DATA = {
    "devices": [
        {
            "id": "00000000-0002-4300-8080-0000000134a6",
            "name": "Dad's Enyaq",
            "deviceType": "ELECTRIC_VEHICLES",
            "status": {
                "current": "LIVE",
                "currentState": "SMART_CONTROL_IN_PROGRESS",
                "isSuspended": False,
            },
            "preferences": {
                "schedules": [{"dayOfWeek": "MONDAY", "time": "04:00:00", "max": 100.0}]
            },
            "alerts": [],
            "make": "Skoda",
            "model": "Enyaq",
            "vehicleBatterySize": 77.0,
        }
    ],
    "flexPlannedDispatches": [
        {"start": "2026-12-05T01:30:00+00:00", "end": "2026-12-05T04:00:00+00:00"}
    ],
    "registeredKrakenflexDevice": {
        "krakenflexDeviceId": "00000000-0002-4300-8080-0000000134a6",
        "status": "Live",
    },
}


def _coordinator(data, *, ok=True, exception=None, interval=timedelta(minutes=15)):
    return SimpleNamespace(
        data=data,
        last_update_success=ok,
        last_exception=exception,
        update_interval=interval,
    )


@pytest.fixture
def entry(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="A-E923A55B",
        data={
            CONF_API_KEY: "sk_live_secret",
            CONF_TOKEN: "jwt-secret",
            CONF_TOKEN_EXPIRY: 1796400000,
            CONF_ACCOUNT_NUMBER: "A-E923A55B",
            CONF_DEVICE_ID: "00000000-0002-4300-8080-0000000134a6",
            CONF_VEHICLE_ID: "00000000-0002-4300-8080-00000001409a",
        },
        options={CONF_SCAN_INTERVAL: 5},
    )
    entry.add_to_hass(hass)
    return entry


METER_INFO = {
    "account": {
        "electricityAgreements": [{"meterPoint": {"mpan": "1200000000001"}}],
        "properties": [
            {
                "electricityMeterPoints": [
                    {
                        "mpan": "1200000000001",
                        "meters": [
                            {
                                "serialNumber": "21E0000001",
                                "meterType": "S2A",
                                "smartDevices": [
                                    {
                                        "type": "ESME",
                                        "status": "COMMISSIONED",
                                        "manufacturer": "1063 - Landis and Gyr",
                                        "model": "00010001",
                                        "firmwareVersion": "10203040",
                                    }
                                ],
                            }
                        ],
                    }
                ]
            }
        ],
    },
    "smartMeterDataPreferences": {"readingFrequency": "HALF_HOURLY"},
}


def _load(hass, entry, history=True, account=True):
    tariff = FuelTariff(
        fuel="electricity",
        tariff_type="ElectricityTariffType",
        display_name="Next Drive",
        product_code="NEXT-DRIVE",
        tariff_code="E-1R-NEXT-DRIVE-C",
        standing_charge=0.5,
        windows=[
            RateWindow(
                datetime(2026, 12, 5, 0, 0, tzinfo=UTC),
                datetime(2026, 12, 5, 6, 0, tzinfo=UTC),
                0.067,
            )
        ],
    )
    entry.runtime_data = EonNextData(
        ev=_coordinator(EV_DATA),
        tariffs=_coordinator(
            {"electricity": tariff, "gas": None}, interval=timedelta(hours=1)
        ),
        consumption=_coordinator(
            {"electricity": datetime(2026, 12, 4, 23, 30, tzinfo=UTC)},
            ok=False,
            exception=TimeoutError("gateway"),
            interval=None,
        ),
        history=_coordinator(
            {"sessions": [{"energyAdded": 14.8, "accountNumber": "A-E923A55B"}]}
        )
        if history
        else None,
        account=_coordinator(
            {"balance": 4321.09, "payment": 876.54}, interval=timedelta(hours=6)
        )
        if account
        else None,
        meter_info=_coordinator(
            parse_meter_info(METER_INFO), interval=timedelta(days=1)
        ),
    )


async def test_secrets_and_identifiers_are_removed(hass, entry) -> None:
    _load(hass, entry)
    result = await async_get_config_entry_diagnostics(hass, entry)

    text = json.dumps(result, cls=JSONEncoder)
    for secret in (
        "sk_live_secret",
        "jwt-secret",
        "A-E923A55B",
        "0000000134a6",
        "00000001409a",
        "Dad's Enyaq",
    ):
        assert secret not in text

    assert result["entry"] == {
        "title": R,
        "version": entry.version,
        "minor_version": entry.minor_version,
        "data": {
            CONF_API_KEY: R,
            CONF_TOKEN: R,
            CONF_TOKEN_EXPIRY: 1796400000,
            CONF_ACCOUNT_NUMBER: R,
            CONF_DEVICE_ID: R,
            CONF_VEHICLE_ID: R,
        },
        "options": {CONF_SCAN_INTERVAL: 5},
    }


async def test_what_helps_diagnose_a_problem_is_kept(hass, entry) -> None:
    _load(hass, entry)
    result = await async_get_config_entry_diagnostics(hass, entry)

    ev = result["ev"]
    assert ev["last_update_success"] is True
    assert ev["last_exception"] is None
    assert ev["update_interval_seconds"] == 900
    device = ev["data"]["devices"][0]
    assert device["id"] == R and device["name"] == R
    assert (
        device["make"] == "Skoda"
        and device["model"] == "Enyaq"
        and device["vehicleBatterySize"] == 77.0
    )
    assert device["status"]["currentState"] == "SMART_CONTROL_IN_PROGRESS"
    assert device["preferences"] == {
        "schedules": [{"dayOfWeek": "MONDAY", "time": "04:00:00", "max": 100.0}]
    }
    assert ev["data"]["flexPlannedDispatches"] == EV_DATA["flexPlannedDispatches"]
    assert ev["data"]["registeredKrakenflexDevice"] == {
        "krakenflexDeviceId": R,
        "status": "Live",
    }
    # Redaction works on a copy: the integration's own data is untouched
    assert EV_DATA["devices"][0]["name"] == "Dad's Enyaq"

    assert result["tariffs"]["update_interval_seconds"] == 3600
    assert "data" in result["tariffs"]
    electricity = result["tariffs"]["data"]["electricity"]
    assert electricity["tariff_code"] == "E-1R-NEXT-DRIVE-C"
    assert electricity["display_name"] == "Next Drive"
    assert electricity["windows"] == [
        {
            "start": datetime(2026, 12, 5, 0, 0, tzinfo=UTC),
            "end": datetime(2026, 12, 5, 6, 0, tzinfo=UTC),
            "rate": 0.067,
        }
    ]
    assert result["tariffs"]["data"]["gas"] is None

    consumption = result["consumption"]
    assert consumption == {
        "last_update_success": False,
        "last_exception": "TimeoutError('gateway')",
        "update_interval_seconds": None,
        "data": {"electricity": datetime(2026, 12, 4, 23, 30, tzinfo=UTC)},
    }
    assert result["charging_history"]["data"] == {
        "sessions": [{"energyAdded": 14.8, "accountNumber": R}]
    }


async def test_without_charging_history(hass, entry) -> None:
    _load(hass, entry, history=False)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["charging_history"] is None


async def test_before_the_first_tariff_read(hass, entry) -> None:
    _load(hass, entry)
    entry.runtime_data.tariffs.data = None
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["tariffs"]["data"] == {}


async def test_identifiers_in_an_error_message_are_removed(hass, entry) -> None:
    _load(hass, entry)
    entry.runtime_data.ev.last_exception = RuntimeError(
        "No account A-E923A55B; device 00000000-0002-4300-8080-0000000134a6; "
        "car 00000000-0002-4300-8080-00000001409a; token jwt-secret"
    )
    result = await async_get_config_entry_diagnostics(hass, entry)

    assert (
        result["ev"]["last_exception"]
        == f"RuntimeError('No account {R}; device {R}; car {R}; token {R}')"
    )
    text = json.dumps(result, cls=JSONEncoder)
    for secret in (
        "sk_live_secret",
        "jwt-secret",
        "A-E923A55B",
        "0000000134a6",
        "00000001409a",
    ):
        assert secret not in text


async def test_meter_details_without_meter_identifiers(hass, entry) -> None:
    _load(hass, entry)
    result = await async_get_config_entry_diagnostics(hass, entry)

    meter = result["meter_info"]["data"]["meters"]["electricity"]
    assert (meter["mpxn"], meter["serial_number"]) == (R, R)
    assert meter["smets"] == "SMETS2"
    assert meter["device"]["firmware"] == "10203040"
    assert result["meter_info"]["data"]["reading_frequency"] == "HALF_HOURLY"
    text = json.dumps(result, cls=JSONEncoder)
    for secret in ("1200000000001", "21E0000001"):
        assert secret not in text


async def test_account_figures_never_appear(hass, entry) -> None:
    _load(hass, entry)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["account"] == {
        "last_update_success": True,
        "last_exception": None,
        "update_interval_seconds": 21600,
        "data": R,
    }
    text = json.dumps(result, cls=JSONEncoder)
    assert "4321" not in text and "876" not in text


async def test_without_account_figures(hass, entry) -> None:
    _load(hass, entry, account=False)
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["account"] is None


async def test_each_cars_identifiers_are_removed(hass, entry) -> None:
    """Per-car data (several cars on one account) is redacted like the rest."""
    _load(hass, entry)
    car = {
        "id": "CAR-DEVICE-ID",
        "name": "Mum's Raval",
        "deviceType": "ELECTRIC_VEHICLES",
        "make": "CUPRA",
    }
    slot = {"start": "2026-12-17T18:00:00+00:00", "type": "SMART"}
    entry.runtime_data.ev.data = {
        **EV_DATA,
        "devices": [*EV_DATA.get("devices", []), car],
        "ev_fleet": [{"id": "CAR-DEVICE-ID", "plan": [slot]}],
    }
    entry.runtime_data.history.data = {
        "fleet_sessions": [{"id": "CAR-DEVICE-ID", "sessions": [{"energy_kwh": 0.38}]}]
    }
    result = await async_get_config_entry_diagnostics(hass, entry)

    text = json.dumps(result, cls=JSONEncoder)
    assert "CAR-DEVICE-ID" not in text
    assert "Mum's Raval" not in text
    # What helps diagnose a problem is kept
    assert result["ev"]["data"]["ev_fleet"][0]["plan"] == [slot]
    sessions = result["charging_history"]["data"]["fleet_sessions"][0]["sessions"]
    assert sessions == [{"energy_kwh": 0.38}]
