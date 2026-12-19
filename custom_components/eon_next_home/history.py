"""Charging history for the linked EV: E.ON's charging sessions and completed slots.

Planned dispatches say what E.ON intends to do; these say what actually happened,
so a night where the car didn't charge (or charged away from home) is visible.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import (
    NO_DEVICE_ERROR,
    RATE_LIMIT_ERROR,
    EonNextEVCoordinator,
    RidesOutBlips,
    _chosen_first,
    _ev_device,
)

_LOGGER = logging.getLogger(__name__)

# Sessions and completed dispatches only change after charging, so there is no
# need to ask as often as the main EV poll
HISTORY_SCAN_INTERVAL = 30  # minutes

# How many recent charging sessions to keep in the attributes
SESSIONS_TO_FETCH = 10

QUERY_CHARGING_HISTORY = f"""
query GetChargingHistory($accountNumber: String!) {{
  devices(accountNumber: $accountNumber) {{
    id
    deviceType
    ... on SmartFlexVehicle {{
      chargingSessions(last: {SESSIONS_TO_FETCH}) {{
        edges {{
          node {{
            start
            end
            stateOfChargeChange
            stateOfChargeFinal
            energyAdded {{ value unit }}
          }}
        }}
      }}
    }}
  }}
  completedDispatches(accountNumber: $accountNumber) {{
    start
    end
    delta
    meta {{ source location }}
  }}
}}
"""

_TO_KWH = {"KILOWATT_HOUR": 1.0, "WATT_HOUR": 0.001, "MEGAWATT_HOUR": 1000.0}


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _kwh(energy: dict[str, Any] | None) -> float | None:
    """An Energy object ({value, unit}) in kWh, or None if it can't be read."""
    if not energy:
        return None
    value = _float(energy.get("value"))
    factor = _TO_KWH.get(energy.get("unit") or "KILOWATT_HOUR")
    if value is None or factor is None:
        return None
    return round(value * factor, 3)


def parse_sessions(data: dict[str, Any]) -> list[dict[str, Any]]:
    """The EV's charging sessions, newest first."""
    ev = _ev_device(data)
    edges = ((ev.get("chargingSessions") or {}).get("edges")) or []
    sessions = []
    for edge in edges:
        node = (edge or {}).get("node") or {}
        if not node.get("start"):
            continue
        sessions.append(
            {
                "start": node.get("start"),
                "end": node.get("end"),
                "energy_kwh": _kwh(node.get("energyAdded")),
                "soc_change": _float(node.get("stateOfChargeChange")),
                "soc_final": _float(node.get("stateOfChargeFinal")),
            }
        )
    sessions.sort(key=lambda s: s["start"], reverse=True)
    return sessions


def parse_completed(data: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Energy E.ON delivered in completed slots over the last 24 hours."""
    since = now - timedelta(hours=24)
    slots = []
    total = 0.0
    for d in data.get("completedDispatches") or []:
        end = dt_util.parse_datetime(d.get("end") or "")
        if not end or not end.tzinfo or end <= since:
            continue
        kwh = _float(d.get("delta"))
        kwh = round(abs(kwh), 3) if kwh is not None else None
        total += kwh or 0.0
        slots.append(
            {
                "start": d.get("start"),
                "end": d.get("end"),
                "energy_kwh": kwh,
                "location": ((d.get("meta") or {}).get("location") or "").lower()
                or None,
            }
        )
    slots.sort(key=lambda s: s["start"] or "")
    return {"total_kwh": round(total, 2), "slots": slots}


class EonNextChargingHistoryCoordinator(
    RidesOutBlips, DataUpdateCoordinator[dict[str, Any]]
):
    """Fetches the EV's recent charging sessions and completed dispatches."""

    def __init__(self, hass: HomeAssistant, ev: EonNextEVCoordinator) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_charging_history",
            update_interval=timedelta(minutes=HISTORY_SCAN_INTERVAL),
        )
        self._ev = ev
        self._car: str | None = ev.ev_device_id

    @callback
    def follow_car(self) -> None:
        """Fetch again as soon as the EV entities move to another car.

        Registered as a listener on the EV coordinator. The sessions shown are
        one car's, so after a switch (in the app, by E.ON, or with the Vehicle
        Choice select) they'd otherwise be the old car's until the next fetch.
        """
        if self._ev.ev_device_id != self._car:
            self._car = self._ev.ev_device_id
            # The old car's sessions go at once, so a fetch that's rate
            # limited can't keep them. The completed slots are the account's,
            # not a car's (E.ON doesn't say which car), so they stay
            if self.data:
                self.data = {**self.data, "sessions": []}
                self.async_update_listeners()
            self.hass.async_create_task(self.async_request_refresh())

    def _meant(self) -> str | None:
        """The car whose sessions to show: the one shown, else one pinned.

        With no car shown (E.ON briefly listed none) a pinned car is still the
        one meant, so another car's sessions are never shown in its place.
        """
        return self._ev.ev_device_id or self._ev.chosen_vehicle_id

    async def _async_update_data(self) -> dict[str, Any]:
        # The sessions shown are the car the EV entities show, whatever order
        # E.ON lists the cars in this time
        car = self._meant()
        try:
            data = await self._ev.async_graphql_query(
                QUERY_CHARGING_HISTORY, {"accountNumber": self._ev.account_number}
            )
        except UpdateFailed as err:
            # While E.ON switches which car it smart-charges, it briefly has
            # none: keep the history shown and look again next time
            return self._ride_out(
                err,
                (NO_DEVICE_ERROR, RATE_LIMIT_ERROR),
                timedelta(minutes=HISTORY_SCAN_INTERVAL),
            )
        self._note_good_poll()
        if self._meant() != car:
            # The car changed while this was out: follow_car has dropped the
            # old car's sessions and asked again, so don't put them back
            return self.data
        devices = data.get("devices") or []
        cars = [d for d in devices if d.get("deviceType") == "ELECTRIC_VEHICLES"]
        # Each car's own sessions (the query already lists every car), built
        # before the check below, which can empty the list. A list with an
        # "id" field, not a dict keyed by ID, so diagnostics redacts the car's
        # device ID like everywhere else
        fleet_sessions = [
            {"id": d["id"], "sessions": parse_sessions({"devices": [d]})}
            for d in cars
            if d.get("id")
        ]
        if (car and not any(d.get("id") == car for d in devices)) or (
            not car and len(cars) > 1
        ):
            # E.ON didn't list the car shown, or no car is shown (E.ON briefly
            # had none) and there are several to guess from: no sessions
            # rather than another car's. follow_car fetches again once a car
            # is shown. With one car it's that car, as before
            data = {**data, "devices": []}
        data = _chosen_first(data, car)
        return {
            "sessions": parse_sessions(data),
            "completed": parse_completed(data, dt_util.utcnow()),
            "fleet_sessions": fleet_sessions,
        }
