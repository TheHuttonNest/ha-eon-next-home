"""Diagnostics for E.ON Next Home (Settings → Devices & services → Download diagnostics).

Everything the integration last read from E.ON Next, with credentials and
anything that identifies the account or the person removed, so it can be
attached to an issue.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import CONF_ACCOUNT_NUMBER, CONF_DEVICE_ID, CONF_TOKEN, CONF_VEHICLE_ID
from .energy import EonNextConfigEntry, EonNextData

# Credentials, the account number, E.ON's IDs for the account's devices, and
# the car's name (it can be one the person chose). The make, model and battery
# size stay: they're what's useful when something doesn't work.
TO_REDACT = {
    CONF_API_KEY,
    CONF_TOKEN,
    CONF_ACCOUNT_NUMBER,
    CONF_DEVICE_ID,
    CONF_VEHICLE_ID,
    "accountNumber",
    "number",
    "id",
    "krakenflexDeviceId",
    "name",
    "title",
    # The meter point numbers (MPAN/MPRN) and meter serials identify the supply
    "mpxn",
    "serial_number",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: EonNextConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics for a config entry."""
    data: EonNextData = entry.runtime_data
    tariffs = data.tariffs.data or {}
    # Known limit: only the values in the entry now. A token that a refresh has
    # since replaced isn't scrubbed if an old error message quoted it. Accepted:
    # it needs Kraken to echo a token in error text, and nothing suggests it does.
    # Longest first, so a value that contains another is replaced whole
    secrets = sorted(
        {
            v
            for k, v in entry.data.items()
            if k in TO_REDACT and isinstance(v, str) and v
        },
        key=len,
        reverse=True,
    )
    return {
        "entry": async_redact_data(
            {
                "title": entry.title,
                "version": entry.version,
                "minor_version": entry.minor_version,
                "data": dict(entry.data),
                "options": dict(entry.options),
            },
            TO_REDACT,
        ),
        "ev": _coordinator(data.ev, secrets),
        "tariffs": {
            **_coordinator(data.tariffs, secrets),
            # FuelTariff objects, as plain data
            "data": async_redact_data(
                {fuel: asdict(t) if t else None for fuel, t in tariffs.items()},
                TO_REDACT,
            ),
        },
        "consumption": _coordinator(data.consumption, secrets),
        "charging_history": _coordinator(data.history, secrets)
        if data.history
        else None,
        # The balance and payments are the person's own finances: only whether
        # they're being read, never the figures
        "account": {**_coordinator(data.account, secrets), "data": REDACTED}
        if data.account
        else None,
        "meter_info": _meter_info(data.meter_info, secrets)
        if data.meter_info
        else None,
    }


def _meter_info(
    coordinator: DataUpdateCoordinator[Any], secrets: list[str]
) -> dict[str, Any]:
    """The meter details coordinator, with its MeterInfo as plain data."""
    info = coordinator.data
    return {
        **_coordinator(coordinator, secrets),
        "data": async_redact_data(asdict(info), TO_REDACT) if info else None,
    }


def _scrub(text: str, secrets: list[str]) -> str:
    """`text` with each secret value replaced by the redaction marker."""
    for secret in secrets:
        text = text.replace(secret, REDACTED)
    return text


def _coordinator(
    coordinator: DataUpdateCoordinator[Any], secrets: list[str]
) -> dict[str, Any]:
    """A coordinator's health and its redacted data."""
    interval = coordinator.update_interval
    error = coordinator.last_exception
    return {
        "last_update_success": coordinator.last_update_success,
        # E.ON's error text can quote the account number or a device ID
        "last_exception": _scrub(repr(error), secrets) if error else None,
        "update_interval_seconds": interval.total_seconds() if interval else None,
        "data": async_redact_data(coordinator.data, TO_REDACT),
    }
