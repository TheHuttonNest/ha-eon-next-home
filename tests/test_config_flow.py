"""Tests for the config flow: setup, account choice, reauth, reconfigure, options."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant import config_entries
from homeassistant.const import CONF_API_KEY
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.eon_next_home.auth import InvalidAuthError
from custom_components.eon_next_home.const import (
    CONF_ACCOUNT_NUMBER,
    CONF_ADAPTIVE_POLLING,
    CONF_BACKFILL_PROGRESS,
    CONF_DEVICE_ID,
    CONF_NAME_DEVICE_AFTER_VEHICLE,
    CONF_SCAN_INTERVAL,
    CONF_STATISTICS_VERSION,
    CONF_TOKEN,
    CONF_TOKEN_EXPIRY,
    CONF_VEHICLE_ID,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

FLOW = "custom_components.eon_next_home.config_flow"
KEY = "sk_live_test"


@pytest.fixture(autouse=True)
def _no_real_setup(recorder_mock, enable_custom_integrations):
    """Creating or updating an entry would otherwise set the integration up."""
    with patch(
        "custom_components.eon_next_home.async_setup_entry",
        AsyncMock(return_value=True),
    ):
        yield


def _http_error(status, content_type="application/json; charset=utf-8"):
    """An HTTP error as auth.async_check_response raises it."""
    return aiohttp.ClientResponseError(
        MagicMock(), (), status=status, headers={"Content-Type": content_type}
    )


def _api(accounts=("A-1",), token_error=None, accounts_error=None):
    """Patch the two API calls the flow makes to check a key."""
    obtain = AsyncMock(return_value=("token", 2000000000), side_effect=token_error)
    listing = AsyncMock(return_value=list(accounts), side_effect=accounts_error)
    return (
        patch(f"{FLOW}.async_obtain_token", obtain),
        patch(f"{FLOW}.async_get_account_numbers", listing),
    )


async def _start(hass):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def _submit(hass, result, user_input, **api):
    obtain, listing = _api(**api)
    with obtain, listing:
        return await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input
        )


def _entry(hass, **data):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="A-1",
        minor_version=2,
        data={CONF_ACCOUNT_NUMBER: "A-1", CONF_API_KEY: "sk_live_old", **data},
    )
    entry.add_to_hass(hass)
    return entry


async def test_the_form_asks_for_the_api_key(hass) -> None:
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert not result["errors"]


async def test_a_login_with_one_account_creates_the_entry(hass) -> None:
    result = await _submit(hass, await _start(hass), {CONF_API_KEY: f"  {KEY}  "})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "E.ON Next Home (A-1)"
    assert result["data"] == {
        CONF_API_KEY: KEY,  # stripped
        CONF_TOKEN: "token",
        CONF_TOKEN_EXPIRY: 2000000000,
        CONF_ACCOUNT_NUMBER: "A-1",
    }
    assert result["result"].unique_id == "A-1"


async def test_a_login_with_several_accounts_asks_which(hass) -> None:
    result = await _submit(
        hass, await _start(hass), {CONF_API_KEY: KEY}, accounts=("A-1", "A-2")
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "account"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCOUNT_NUMBER: "A-2"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "E.ON Next Home (A-2)"
    assert result["data"][CONF_ACCOUNT_NUMBER] == "A-2"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (aiohttp.ClientConnectionError(), "cannot_connect"),
        (InvalidAuthError("rejected"), "invalid_auth"),
        (RuntimeError("boom"), "unknown"),
        # Any network failure is a connection problem, not a bad key
        (TimeoutError(), "cannot_connect"),
        (aiohttp.ConnectionTimeoutError(), "cannot_connect"),
        (aiohttp.ClientPayloadError("dropped"), "cannot_connect"),
        # E.ON's CDN refusing the request (an HTML 403) says nothing about the key
        (_http_error(403, "text/html"), "cannot_connect"),
        # Transient: a rate limit or E.ON being down
        (_http_error(429), "cannot_connect"),
        (_http_error(503), "cannot_connect"),
        # E.ON's API itself refusing the key
        (_http_error(401), "invalid_auth"),
        (_http_error(403), "invalid_auth"),
        # Any other 4xx is unexpected (most likely a bug here)
        (_http_error(400), "unknown"),
        (_http_error(404), "unknown"),
    ],
)
@pytest.mark.parametrize("failing", ["token", "accounts"])
async def test_a_failed_check_shows_the_error_then_recovers(
    hass, error, reason, failing
) -> None:
    result = await _submit(
        hass,
        await _start(hass),
        {CONF_API_KEY: KEY},
        **{f"{failing}_error": error},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": reason}

    result = await _submit(hass, result, {CONF_API_KEY: KEY})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_the_same_account_cannot_be_added_twice(hass) -> None:
    _entry(hass)
    result = await _submit(hass, await _start(hass), {CONF_API_KEY: KEY})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_choosing_an_account_already_set_up_aborts(hass) -> None:
    _entry(hass)
    result = await _submit(
        hass, await _start(hass), {CONF_API_KEY: KEY}, accounts=("A-1", "A-2")
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCOUNT_NUMBER: "A-1"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


# --- reauth


async def _reauth(hass, entry, user_input=None, **api):
    flow = await entry.start_reauth_flow(hass)
    assert flow["type"] is FlowResultType.FORM
    assert flow["step_id"] == "reauth_confirm"
    if user_input is None:
        return flow
    obtain, listing = _api(**api)
    with (
        obtain,
        listing,
        patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)),
    ):
        return await hass.config_entries.flow.async_configure(
            flow["flow_id"], user_input
        )


async def test_reauth_replaces_the_credentials(hass) -> None:
    entry = _entry(
        hass, email="old@example.com", password="pw", **{CONF_DEVICE_ID: "D"}
    )
    result = await _reauth(hass, entry, {CONF_API_KEY: "sk_live_new"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    # Replaced, not merged: the pre-API-key credentials are gone
    assert entry.data == {
        CONF_API_KEY: "sk_live_new",
        CONF_TOKEN: "token",
        CONF_TOKEN_EXPIRY: 2000000000,
        CONF_ACCOUNT_NUMBER: "A-1",
        CONF_DEVICE_ID: "D",
    }


async def test_reauth_keeps_the_chosen_car(hass) -> None:
    entry = _entry(hass, **{CONF_VEHICLE_ID: "CAR2"})
    await _reauth(hass, entry, {CONF_API_KEY: "sk_live_new"})
    assert entry.data[CONF_VEHICLE_ID] == "CAR2"


async def test_reauth_without_a_chosen_car_adds_none(hass) -> None:
    entry = _entry(hass)
    await _reauth(hass, entry, {CONF_API_KEY: "sk_live_new"})
    assert CONF_VEHICLE_ID not in entry.data


async def test_reauth_keeps_the_car_named_device_flag(hass) -> None:
    entry = _entry(hass, **{CONF_NAME_DEVICE_AFTER_VEHICLE: True})
    await _reauth(hass, entry, {CONF_API_KEY: "sk_live_new"})
    assert entry.data[CONF_NAME_DEVICE_AFTER_VEHICLE] is True


async def test_reauth_keeps_how_far_the_readings_import_got(hass) -> None:
    # A new key for the same account: losing these would start a two-year
    # re-import, or a part-done one again from the beginning
    progress = {"gas": "2026-01-01T00:00:00+00:00"}
    entry = _entry(
        hass,
        **{CONF_STATISTICS_VERSION: 1, CONF_BACKFILL_PROGRESS: progress},
    )
    await _reauth(hass, entry, {CONF_API_KEY: "sk_live_new"})
    assert entry.data[CONF_STATISTICS_VERSION] == 1
    assert entry.data[CONF_BACKFILL_PROGRESS] == progress


async def test_reauth_adds_no_import_state_an_entry_never_had(hass) -> None:
    entry = _entry(hass)
    await _reauth(hass, entry, {CONF_API_KEY: "sk_live_new"})
    assert CONF_STATISTICS_VERSION not in entry.data
    assert CONF_BACKFILL_PROGRESS not in entry.data


async def test_reauth_refuses_a_key_for_a_different_account(hass) -> None:
    entry = _entry(hass)
    result = await _reauth(
        hass, entry, {CONF_API_KEY: "sk_live_new"}, accounts=("A-9",)
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert entry.data[CONF_API_KEY] == "sk_live_old"


async def test_reauth_shows_an_error_for_a_bad_key(hass) -> None:
    entry = _entry(hass)
    result = await _reauth(
        hass,
        entry,
        {CONF_API_KEY: "sk_live_bad"},
        token_error=InvalidAuthError("rejected"),
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data[CONF_API_KEY] == "sk_live_old"


# --- reconfigure


async def _reconfigure(hass, entry, user_input=None, **api):
    obtain, listing = _api(**api)
    with obtain, listing:
        result = await entry.start_reconfigure_flow(hass)
        if user_input is not None and result["type"] is FlowResultType.FORM:
            with patch.object(
                hass.config_entries, "async_reload", AsyncMock(return_value=True)
            ):
                result = await hass.config_entries.flow.async_configure(
                    result["flow_id"], user_input
                )
    return result


async def test_reconfigure_offers_the_accounts_on_the_login(hass) -> None:
    entry = _entry(hass)
    result = await _reconfigure(hass, entry, accounts=("A-1", "A-2"))
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"


async def test_reconfigure_keeping_the_same_account_changes_nothing(hass) -> None:
    # The form starts on the entry's own account; submitting it as it is used
    # to be refused as a duplicate of the entry itself
    entry = _entry(hass, **{CONF_DEVICE_ID: "dev1"})
    before = dict(entry.data)
    obtain, listing = _api(accounts=("A-1", "A-2"))
    with (
        obtain,
        listing,
        patch.object(
            hass.config_entries, "async_reload", AsyncMock(return_value=True)
        ) as reload,
    ):
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ACCOUNT_NUMBER: "A-1"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert dict(entry.data) == before
    reload.assert_not_awaited()


async def test_reconfigure_switches_account_and_drops_the_cached_device(hass) -> None:
    entry = _entry(hass, **{CONF_DEVICE_ID: "D", CONF_VEHICLE_ID: "D"})
    result = await _reconfigure(
        hass, entry, {CONF_ACCOUNT_NUMBER: "A-2"}, accounts=("A-1", "A-2")
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.unique_id == "A-2"
    assert entry.title == "E.ON Next Home (A-2)"
    assert entry.data[CONF_ACCOUNT_NUMBER] == "A-2"
    assert CONF_DEVICE_ID not in entry.data
    # The chosen car was the old account's too
    assert CONF_VEHICLE_ID not in entry.data


async def test_reconfigure_refuses_an_account_already_set_up(hass) -> None:
    entry = _entry(hass)
    other = MockConfigEntry(
        domain=DOMAIN, unique_id="A-2", data={CONF_ACCOUNT_NUMBER: "A-2"}
    )
    other.add_to_hass(hass)
    result = await _reconfigure(
        hass, entry, {CONF_ACCOUNT_NUMBER: "A-2"}, accounts=("A-1", "A-2")
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_ACCOUNT_NUMBER] == "A-1"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (aiohttp.ClientConnectionError(), "cannot_connect"),
        (InvalidAuthError("rejected"), "invalid_auth"),
        (RuntimeError("boom"), "unknown"),
    ],
)
async def test_reconfigure_aborts_when_the_saved_key_no_longer_works(
    hass, error, reason
) -> None:
    result = await _reconfigure(hass, _entry(hass), token_error=error)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


# --- options


async def test_options_show_the_current_values_and_save_changes(hass) -> None:
    entry = _entry(hass)
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    defaults = {str(key): key.default() for key in result["data_schema"].schema}
    assert defaults == {
        CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
        CONF_ADAPTIVE_POLLING: False,
    }

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SCAN_INTERVAL: 30, CONF_ADAPTIVE_POLLING: True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_SCAN_INTERVAL: 30, CONF_ADAPTIVE_POLLING: True}


async def test_options_reject_an_interval_below_the_minimum(hass) -> None:
    entry = _entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(InvalidData, match="scan_interval"):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_SCAN_INTERVAL: 1, CONF_ADAPTIVE_POLLING: False}
        )


async def test_reconfigure_starts_the_new_accounts_import_afresh(hass) -> None:
    # The new account's readings mustn't resume from where the old one's got to
    entry = _entry(
        hass,
        **{
            CONF_STATISTICS_VERSION: 1,
            CONF_BACKFILL_PROGRESS: {"gas": "2026-01-01T00:00:00+00:00"},
        },
    )
    await _reconfigure(
        hass, entry, {CONF_ACCOUNT_NUMBER: "A-2"}, accounts=("A-1", "A-2")
    )
    assert entry.data[CONF_ACCOUNT_NUMBER] == "A-2"
    # As for a fresh setup: no version, so the new account is imported in full
    assert CONF_BACKFILL_PROGRESS not in entry.data
    assert CONF_STATISTICS_VERSION not in entry.data
