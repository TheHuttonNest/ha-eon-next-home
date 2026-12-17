"""Tests for the account's balance and payment figures (account.py)."""

from __future__ import annotations

import copy
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry
from test_energy import ACCOUNT_BALANCE

from custom_components.eon_next_home import binary_sensor as bs
from custom_components.eon_next_home import coordinator as coord_mod
from custom_components.eon_next_home import sensor as sn
from custom_components.eon_next_home.account import (
    ACCOUNT_RETRY_INTERVAL,
    ACCOUNT_SCAN_INTERVAL,
    QUERY_ACCOUNT_BALANCE,
    EonNextAccountCoordinator,
    parse_account,
)
from custom_components.eon_next_home.const import DOMAIN

T0 = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
NOW = "homeassistant.util.dt.utcnow"
DEVICE = {"identifiers": {(DOMAIN, "A-1_energy")}}
RATE_LIMITED = UpdateFailed(
    "GraphQL errors: Too many requests. (There were too many requests. Please try again later.)"
)
OFFLINE = UpdateFailed("Error communicating with API: Cannot connect")

PARSED = {
    "balance": 123.45,
    "projected_balance": -25.0,
    "should_review_payments": False,
    "can_renew_tariff": True,
    "suggested_payment": 150.0,
    "target_balance": 0.0,
    "reviewed_at": "2026-11-20T09:00:00+00:00",
    "payment": 140.0,
    "payment_frequency": "monthly",
    "payment_every": 1,
    "payment_day": 15,
    "variable_payment": False,
    "payment_holiday": False,
}
NOTHING = dict.fromkeys(PARSED)


# ── Parsing ─────────────────────────────────────────────────────────────────


def _dd(**fields):
    """An ordinary direct debit schedule node, with these fields."""
    return {
        "scheduleType": "DIRECT_DEBIT",
        "reason": "GENERAL_ACCOUNT_PAYMENT",
        **fields,
    }


def _schedules(*nodes):
    return {"account": {"paymentSchedules": {"edges": [{"node": n} for n in nodes]}}}


CARD = {
    "scheduleType": "CARD_PAYMENT",
    "reason": "GENERAL_ACCOUNT_PAYMENT",
    "paymentAmount": 5000,
    "paymentDay": 3,
}
DEBT_PLAN = {
    "scheduleType": "DIRECT_DEBIT",
    "reason": "DEBT_REPAYMENT_PLAN",
    "paymentAmount": 2000,
    "paymentDay": 20,
}


def test_parse_account_in_pounds() -> None:
    assert parse_account(ACCOUNT_BALANCE) == PARSED


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"account": None},
        {"account": {}},
        {
            "account": {
                "balanceDetails": None,
                "paymentAdequacy": None,
                "paymentSchedules": None,
            }
        },
        {"account": {"paymentSchedules": {"edges": []}}},
        {"account": {"paymentSchedules": {"edges": [None]}}},
        {"account": {"paymentSchedules": {"edges": [{"node": None}]}}},
    ],
)
def test_parse_account_with_nothing_given(data) -> None:
    assert parse_account(data) == NOTHING


@pytest.mark.parametrize(
    "pence, pounds",
    [
        (0, 0.0),
        ("-1234", -12.34),
        (1999.0, 19.99),
        # Whole pence: Kraken's amounts are integers, but a stray fraction rounds
        (1.6, 0.02),
        (None, None),
        ("x", None),
        # A boolean isn't an amount, though Python would count True as 1
        (True, None),
    ],
)
def test_amounts_in_pounds(pence, pounds) -> None:
    data = {"account": {"balanceDetails": {"amountAsMinorUnits": pence}}}
    assert parse_account(data)["balance"] == pounds


@pytest.mark.parametrize("value", [None, "true", 1, 0])
def test_only_a_real_boolean_is_a_verdict(value) -> None:
    data = {
        "account": {
            "shouldReviewPayments": value,
            "canRenewTariff": value,
            "paymentSchedules": {
                "edges": [
                    {"node": _dd(isVariablePaymentAmount=value, isPaymentHoliday=value)}
                ]
            },
        }
    }
    parsed = parse_account(data)
    for key in (
        "should_review_payments",
        "can_renew_tariff",
        "variable_payment",
        "payment_holiday",
    ):
        assert parsed[key] is None, key


def test_a_variable_direct_debit_has_no_fixed_amount() -> None:
    # As E.ON gave it on 7 Dec 2026 for an account paying each bill as it comes
    parsed = parse_account(
        _schedules(_dd(paymentAmount=0, isVariablePaymentAmount=True))
    )
    assert parsed["payment"] is None
    assert parsed["variable_payment"] is True


@pytest.mark.parametrize("variable", [False, None])
def test_a_fixed_direct_debit_keeps_its_amount(variable) -> None:
    data = _schedules(_dd(paymentAmount=0, isVariablePaymentAmount=variable))
    assert parse_account(data)["payment"] == 0.0


def test_the_direct_debit_is_picked_over_other_ways_of_paying() -> None:
    parsed = parse_account(_schedules(CARD, _dd(paymentAmount=14000, paymentDay=15)))
    assert (parsed["payment"], parsed["payment_day"]) == (140.0, 15)


def test_ordinary_payments_are_preferred_over_a_debt_repayment_plan() -> None:
    data = _schedules(DEBT_PLAN, _dd(paymentAmount=14000, paymentDay=15))
    parsed = parse_account(data)
    assert (parsed["payment"], parsed["payment_day"]) == (140.0, 15)


def test_another_direct_debit_is_used_without_an_ordinary_one() -> None:
    parsed = parse_account(_schedules(CARD, DEBT_PLAN))
    assert (parsed["payment"], parsed["payment_day"]) == (20.0, 20)


@pytest.mark.parametrize(
    "nodes",
    [
        (CARD,),
        ({**CARD, "scheduleType": "BACS_TRANSFER"},),
        ({**CARD, "scheduleType": None},),
        # No scheduleType at all: can't tell it's a direct debit
        ({"paymentAmount": 14000, "paymentDay": 15},),
    ],
)
def test_without_a_direct_debit_it_is_unknown(nodes) -> None:
    parsed = parse_account(_schedules(*nodes))
    for key in (
        "payment",
        "payment_frequency",
        "payment_every",
        "payment_day",
        "variable_payment",
        "payment_holiday",
    ):
        assert parsed[key] is None, key


def test_a_frequency_that_isnt_text_is_unknown() -> None:
    data = _schedules(_dd(paymentFrequency=3))
    assert parse_account(data)["payment_frequency"] is None


def test_the_query() -> None:
    assert "query GetAccountBalance($accountNumber: String!)" in QUERY_ACCOUNT_BALANCE
    assert "account(accountNumber: $accountNumber)" in QUERY_ACCOUNT_BALANCE
    # Every ledger that counts towards the balance, as E.ON's schema advises
    assert (
        "balanceDetails(includeAllLedgers: true) { amountAsMinorUnits }"
        in QUERY_ACCOUNT_BALANCE
    )
    # The schedules in force now, to pick the direct debit from
    assert "paymentSchedules(active: true, first: 10)" in QUERY_ACCOUNT_BALANCE
    for field in (
        "scheduleType",
        "reason",
        "projectedBalance",
        "shouldReviewPayments",
        "canRenewTariff",
        "suggestedDirectDebitAmount",
        "targetBalance",
        "reviewedAt",
        "paymentAmount",
        "paymentFrequency",
        "paymentFrequencyMultiplier",
        "paymentDay",
        "isVariablePaymentAmount",
        "isPaymentHoliday",
    ):
        assert field in QUERY_ACCOUNT_BALANCE, field


# ── Coordinator ─────────────────────────────────────────────────────────────


@pytest.fixture
async def ev(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="A-1",
        data={
            "account_number": "A-1",
            "api_key": "k",
            "token": "t",
            "token_expiry": int(time.time()) + 10_000,
        },
    )
    entry.add_to_hass(hass)
    c = coord_mod.EonNextEVCoordinator(hass, entry)
    yield c
    await c._session.close()


async def _poll(account, ev, at, result):
    query = (
        AsyncMock(side_effect=result)
        if isinstance(result, Exception)
        else AsyncMock(return_value=result)
    )
    with patch.object(ev, "async_graphql_query", query), patch(NOW, return_value=at):
        await account.async_refresh()
    return query


async def test_coordinator_polls_every_six_hours(hass, ev) -> None:
    account = EonNextAccountCoordinator(hass, ev)
    assert ACCOUNT_SCAN_INTERVAL == 360
    assert account.update_interval == timedelta(hours=6)
    assert account.name == f"{DOMAIN}_account"
    assert account.account_number == "A-1"


async def test_coordinator_fetches_and_parses(hass, ev) -> None:
    account = EonNextAccountCoordinator(hass, ev)
    query = await _poll(account, ev, T0, ACCOUNT_BALANCE)
    query.assert_awaited_once_with(QUERY_ACCOUNT_BALANCE, {"accountNumber": "A-1"})
    assert account.last_update_success
    assert account.data == PARSED


async def test_keeps_its_figures_through_a_rate_limit(hass, ev) -> None:
    account = EonNextAccountCoordinator(hass, ev)
    await _poll(account, ev, T0, ACCOUNT_BALANCE)
    shown = account.data
    await _poll(account, ev, T0 + timedelta(hours=6), RATE_LIMITED)
    assert account.last_update_success
    assert account.data is shown


@pytest.mark.parametrize(("hours", "kept"), [(11.9, True), (12, False)])
async def test_rides_out_one_missed_poll(hass, ev, hours, kept) -> None:
    account = EonNextAccountCoordinator(hass, ev)
    await _poll(account, ev, T0, ACCOUNT_BALANCE)
    await _poll(account, ev, T0 + timedelta(hours=hours), RATE_LIMITED)
    assert account.last_update_success is kept


async def test_still_fails_on_other_errors(hass, ev) -> None:
    account = EonNextAccountCoordinator(hass, ev)
    await _poll(account, ev, T0, ACCOUNT_BALANCE)
    await _poll(account, ev, T0 + timedelta(hours=6), OFFLINE)
    assert not account.last_update_success


async def test_a_rate_limit_on_the_first_poll_is_a_failure(hass, ev) -> None:
    account = EonNextAccountCoordinator(hass, ev)
    await _poll(account, ev, T0, RATE_LIMITED)
    assert not account.last_update_success


@pytest.mark.parametrize("error", [RATE_LIMITED, OFFLINE])
async def test_a_failed_first_read_is_retried_in_minutes(hass, ev, error) -> None:
    account = EonNextAccountCoordinator(hass, ev)
    await _poll(account, ev, T0, error)
    assert ACCOUNT_RETRY_INTERVAL == 5
    assert account.update_interval == timedelta(minutes=5)
    await _poll(account, ev, T0 + timedelta(minutes=5), error)
    assert account.update_interval == timedelta(minutes=5)
    # ...then every 6 hours once it has read the figures
    await _poll(account, ev, T0 + timedelta(minutes=10), ACCOUNT_BALANCE)
    assert account.last_update_success
    assert account.update_interval == timedelta(hours=6)


@pytest.mark.parametrize("error", [RATE_LIMITED, OFFLINE])
async def test_a_later_failure_keeps_the_six_hour_interval(hass, ev, error) -> None:
    account = EonNextAccountCoordinator(hass, ev)
    await _poll(account, ev, T0, ACCOUNT_BALANCE)
    await _poll(account, ev, T0 + timedelta(hours=6), error)
    assert account.update_interval == timedelta(hours=6)


# ── Entities ────────────────────────────────────────────────────────────────


def _coordinator(data):
    return SimpleNamespace(
        data=data,
        account_number="A-1",
        last_update_success=True,
        async_add_listener=lambda *a, **k: lambda: None,
    )


def _sensors(data):
    c = _coordinator(data)
    return {
        d.key: sn.EonNextAccountSensor(c, DEVICE, d)
        for d in sn.ACCOUNT_SENSOR_DESCRIPTIONS
    }


def _binary_sensors(data):
    c = _coordinator(data)
    return {
        d.key: bs.EonNextAccountBinarySensor(c, DEVICE, d)
        for d in bs.ACCOUNT_BINARY_SENSOR_DESCRIPTIONS
    }


def test_sensors() -> None:
    sensors = _sensors(PARSED)
    assert {k: (s.name, s.native_value) for k, s in sensors.items()} == {
        "balance": ("Account Balance", 123.45),
        "projected_balance": ("Projected Balance", -25.0),
        "payment": ("Direct Debit", 140.0),
    }
    for key, sensor in sensors.items():
        assert sensor.unique_id == f"A-1_{key}"
        assert sensor.device_info == DEVICE
        assert sensor.device_class is SensorDeviceClass.MONETARY
        assert sensor.native_unit_of_measurement == "GBP"
        assert sensor.suggested_display_precision == 2
        assert sensor.state_class is None
        assert sensor.has_entity_name is True
    assert sensors["balance"].extra_state_attributes is None
    assert sensors["projected_balance"].extra_state_attributes is None
    assert sensors["payment"].extra_state_attributes == {
        "payment_frequency": "monthly",
        "payment_every": 1,
        "payment_day": 15,
        "variable_payment": False,
        "payment_holiday": False,
        "suggested_payment": 150.0,
    }


def test_binary_sensors() -> None:
    data = {**PARSED, "should_review_payments": True}
    sensors = _binary_sensors(data)
    review, renew = sensors["should_review_payments"], sensors["can_renew_tariff"]
    assert (review.name, review.is_on) == ("Payments Need Review", True)
    assert review.device_class is BinarySensorDeviceClass.PROBLEM
    assert review.extra_state_attributes == {
        "payment": 140.0,
        "suggested_payment": 150.0,
        "target_balance": 0.0,
        "reviewed_at": "2026-11-20T09:00:00+00:00",
    }
    assert (renew.name, renew.is_on) == ("Tariff Renewal Available", True)
    assert renew.device_class is None
    assert renew.extra_state_attributes is None
    for key, sensor in sensors.items():
        assert sensor.unique_id == f"A-1_{key}"
        assert sensor.device_info == DEVICE
        assert sensor.has_entity_name is True


def test_binary_sensors_can_be_off() -> None:
    data = {**PARSED, "can_renew_tariff": False}
    sensors = _binary_sensors(data)
    assert sensors["should_review_payments"].is_on is False
    assert sensors["can_renew_tariff"].is_on is False


@pytest.mark.parametrize("data", [None, {}, NOTHING])
def test_everything_unknown_without_figures(data) -> None:
    for sensor in _sensors(data).values():
        assert sensor.native_value is None
    assert set(_sensors(data)["payment"].extra_state_attributes.values()) == {None}
    for sensor in _binary_sensors(data).values():
        assert sensor.is_on is None
    review = _binary_sensors(data)["should_review_payments"]
    assert set(review.extra_state_attributes.values()) == {None}


def _hass_data(account):
    return SimpleNamespace(
        ev=SimpleNamespace(has_ev=False, data=None),
        tariffs=SimpleNamespace(data={}, device_info=DEVICE),
        consumption=SimpleNamespace(fuels=[]),
        offered=set(),
        meter_info=None,
        history=None,
        account=account,
    )


@pytest.mark.parametrize("with_account", [True, False])
async def test_setup_adds_the_account_entities(hass, with_account) -> None:
    account = _coordinator(copy.deepcopy(PARSED)) if with_account else None
    entry = SimpleNamespace(entry_id="E1", runtime_data=_hass_data(account))
    added = []
    await sn.async_setup_entry(hass, entry, added.extend)
    await bs.async_setup_entry(hass, entry, added.extend)
    kinds = [type(e) for e in added]
    expected = 3 if with_account else 0
    assert kinds.count(sn.EonNextAccountSensor) == expected
    assert kinds.count(bs.EonNextAccountBinarySensor) == (2 if with_account else 0)
    for e in added:
        assert e.coordinator is account
        assert e.device_info == DEVICE
