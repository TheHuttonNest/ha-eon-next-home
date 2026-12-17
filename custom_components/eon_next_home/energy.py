"""Tariff and meter-reading coordinators for E.ON Next Home.

Meter readings reach the Kraken API as a daily batch, 1-2 days after the fact,
so they are imported into Home Assistant's long-term statistics against the
half-hour they belong to rather than exposed as a live sensor.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_BACKFILL_PROGRESS,
    CONF_STATISTICS_VERSION,
    CONSUMPTION_BACKFILL_DAYS,
    CONSUMPTION_CHECK_INTERVAL,
    CONSUMPTION_DUE_TOLERANCE,
    CONSUMPTION_OVERLAP_DAYS,
    CONSUMPTION_READINGS_DUE_HOURS,
    CONSUMPTION_RETRY_INTERVAL,
    CONSUMPTION_RIDE_OUT_INTERVAL,
    CONSUMPTION_STALE_CHECK_INTERVAL,
    DOMAIN,
    GATEWAY_TIMEOUT_STATUSES,
    ISSUE_TARIFF_ENDING,
    MEASUREMENT_FILTERS,
    MEASUREMENTS_CHUNK_DAYS,
    MEASUREMENTS_MAX_PAGES,
    MEASUREMENTS_MIN_SPLIT_HOURS,
    MEASUREMENTS_PAGE_SIZE,
    MEASUREMENTS_PROBE_DAYS,
    QUERY_MEASUREMENTS,
    QUERY_TARIFFS,
    READINGS_STALE_HOURS,
    STATISTICS_VERSION,
    TARIFF_ENDING_WARNING_DAYS,
    TARIFF_SCAN_INTERVAL,
)
from .coordinator import (
    RATE_LIMIT_ERROR,
    EonNextEVCoordinator,
    GraphQLError,
    RidesOutBlips,
    TokenRefreshError,
)

if TYPE_CHECKING:
    from .account import EonNextAccountCoordinator
    from .history import EonNextChargingHistoryCoordinator
    from .meter_info import EonNextMeterInfoCoordinator

_LOGGER = logging.getLogger(__name__)

FUELS = ("electricity", "gas")
CURRENCY = "GBP"


@dataclass
class EonNextData:
    """Everything a config entry owns, stored in entry.runtime_data."""

    ev: EonNextEVCoordinator
    tariffs: EonNextTariffCoordinator
    consumption: EonNextConsumptionCoordinator
    # Charging sessions and completed slots (history.py)
    history: EonNextChargingHistoryCoordinator | None = None
    # Smart meter make, model and firmware (meter_info.py)
    meter_info: EonNextMeterInfoCoordinator | None = None
    # Balance and payments (account.py)
    account: EonNextAccountCoordinator | None = None
    # Unique ids of the entities the platforms offered, disabled ones included:
    # a device with none of them on it is no longer in use
    offered: set[str] = field(default_factory=set)


def offer[E: Entity](data: EonNextData, entities: Sequence[E]) -> Sequence[E]:
    """Note the entities a platform is about to add, and pass them on."""
    data.offered.update(e.unique_id for e in entities if e.unique_id)
    return entities


type EonNextConfigEntry = ConfigEntry[EonNextData]


def meter_identifier(account_number: str, fuel: str) -> tuple[str, str]:
    """Device registry identifier for a fuel's meter."""
    return (DOMAIN, f"{account_number}_{fuel}_meter")


# ── Tariffs ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RateWindow:
    """A unit rate that applies between two instants."""

    start: datetime
    end: datetime
    rate: float  # GBP/kWh, VAT included


@dataclass
class FuelTariff:
    """The active import tariff for one fuel."""

    fuel: str
    tariff_type: str
    display_name: str | None
    product_code: str | None
    tariff_code: str | None
    standing_charge: float | None  # GBP/day, VAT included
    unit_rate: float | None = None  # GBP/kWh, for single-rate tariffs
    windows: list[RateWindow] = field(default_factory=list)  # time-of-use tariffs
    ends: datetime | None = None  # when the agreement ends; None if open-ended
    renewed: bool = False  # E.ON holds a later agreement for this fuel

    @property
    def last_day(self) -> date | None:
        """The last day the agreement covers, in Home Assistant's time zone.

        Agreements end at midnight, so that's the day before `ends`.
        """
        if self.ends is None:
            return None
        ends = dt_util.as_local(self.ends)
        return (
            ends.date() - timedelta(days=1) if ends.time() == time.min else ends.date()
        )

    @property
    def is_time_of_use(self) -> bool:
        """Whether the rate depends on the time of day."""
        return bool(self.windows)

    def window_at(self, when: datetime) -> RateWindow | None:
        """Return the time-of-use window covering `when`, if any."""
        return next((w for w in self.windows if w.start <= when < w.end), None)

    def rate_at(self, when: datetime) -> float | None:
        """Return the unit rate in GBP/kWh at `when`."""
        if self.windows:
            window = self.window_at(when)
            return window.rate if window else None
        return self.unit_rate

    def upcoming(self, when: datetime) -> list[RateWindow]:
        """Return the current and future windows."""
        return [w for w in self.windows if w.end > when]

    @property
    def off_peak_rate(self) -> float | None:
        """The cheapest known rate, or None if the tariff has a single rate."""
        rates = {w.rate for w in self.windows}
        return min(rates) if len(rates) > 1 else None


def _pence_to_pounds(value: Any) -> float | None:
    # Rates have up to 5 decimal places in pence (e.g. 6.28005), so keep 7 in pounds
    return None if value is None else round(float(value) / 100, 7)


def _parse_tariff(
    fuel: str,
    agreements: list[dict[str, Any]],
    all_agreements: list[dict[str, Any]] | None = None,
) -> FuelTariff | None:
    """Pick the active import agreement and convert it to a FuelTariff.

    all_agreements (past, active and future) is only used to tell whether a
    follow-on agreement already exists for when the active one ends.
    """
    agreement = next(
        (a for a in agreements if a.get("tariff") and not a["tariff"].get("isExport")),
        None,
    )
    if agreement is None:
        return None
    tariff = agreement["tariff"]

    tariff_type = tariff.get("__typename", "GasTariffType" if fuel == "gas" else "")
    parsed = FuelTariff(
        fuel=fuel,
        tariff_type=tariff_type,
        display_name=tariff.get("displayName"),
        product_code=tariff.get("productCode"),
        tariff_code=tariff.get("tariffCode"),
        standing_charge=_pence_to_pounds(tariff.get("standingCharge")),
        unit_rate=_pence_to_pounds(tariff.get("unitRate")),
    )
    for rate in tariff.get("unitRates") or []:
        start = dt_util.parse_datetime(
            rate.get("validFrom")
            or ""  # pragma: no mutate: parse_datetime("") and ("XXXX") are both None
        )
        end = dt_util.parse_datetime(
            rate.get("validTo")
            or ""  # pragma: no mutate: parse_datetime("") and ("XXXX") are both None
        )
        if start and end and rate.get("value") is not None:
            parsed.windows.append(
                RateWindow(start, end, _pence_to_pounds(rate["value"]))
            )
    parsed.windows.sort(key=lambda w: w.start)
    parsed.ends = dt_util.parse_datetime(
        agreement.get("validTo")
        or ""  # pragma: no mutate: parse_datetime("") and ("XXXX") are both None
    )
    if parsed.ends:
        parsed.renewed = any(_starts_by(a, parsed.ends) for a in all_agreements or [])

    if parsed.unit_rate is None and not parsed.windows:
        # Day/night and other multi-register tariffs don't say when each rate applies
        _LOGGER.warning(
            "E.ON Next %s tariff %s (%s) isn't supported for rate sensors yet",
            fuel,
            parsed.tariff_code,
            tariff_type,
        )
    return parsed


def _starts_by(agreement: dict[str, Any], ends: datetime) -> bool:
    """Whether this is an import agreement that starts once `ends` has come."""
    if agreement.get("isRevoked") or (agreement.get("tariff") or {}).get("isExport"):
        return False
    start = dt_util.parse_datetime(
        agreement.get("validFrom")
        or ""  # pragma: no mutate: parse_datetime("") and ("XXXX") are both None
    )
    return start is not None and start >= ends


def tariff_ending_issue_id(account_number: str, fuel: str) -> str:
    """The repair issue raised when this account's tariff for `fuel` is ending."""
    return f"{ISSUE_TARIFF_ENDING}_{account_number}_{fuel}"


class EonNextTariffCoordinator(
    RidesOutBlips, DataUpdateCoordinator[dict[str, FuelTariff | None]]
):
    """Fetches the active electricity and gas tariffs.

    Keeps the last tariffs through a rate limit (see RidesOutBlips).
    """

    def __init__(self, hass: HomeAssistant, ev: EonNextEVCoordinator) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_tariffs",
            update_interval=timedelta(minutes=TARIFF_SCAN_INTERVAL),
        )
        self._ev = ev
        self.account_number = ev.account_number
        self.property_ids: list[str] = []
        # Set once the meter details coordinator exists, so devices start with
        # their make, model and firmware
        self.meter_info: EonNextMeterInfoCoordinator | None = None

    @property
    def device_info(self) -> DeviceInfo:
        """DeviceInfo for the account (balance and payments)."""
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.account_number}_energy")},
            name="E.ON Next Energy",
            manufacturer="E.ON Next",
            model="Account",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url="https://home.eonnext.com",
        )

    def meter_device_info(self, fuel: str) -> DeviceInfo:
        """DeviceInfo for a fuel's meter, which holds that fuel's tariff and readings."""
        # Only details E.ON reported, so a missing one never blanks the device.
        # Built in one call: newer Home Assistant makes DeviceInfo a dataclass.
        details = self.meter_info.device_details(fuel) if self.meter_info else {}
        return DeviceInfo(
            identifiers={meter_identifier(self.account_number, fuel)},
            name=f"E.ON Next {fuel.capitalize()} Meter",
            configuration_url="https://home.eonnext.com",
            **{k: v for k, v in details.items() if v is not None},
        )

    async def _async_update_data(self) -> dict[str, FuelTariff | None]:
        """Fetch the active agreements."""
        try:
            data = await self._ev.async_graphql_query(
                QUERY_TARIFFS, {"accountNumber": self.account_number}
            )
        except UpdateFailed as err:
            return self._ride_out(
                err, (RATE_LIMIT_ERROR,), timedelta(minutes=TARIFF_SCAN_INTERVAL)
            )
        self._note_good_poll()
        account = data.get("account") or {}
        self.property_ids = [
            p["id"] for p in account.get("properties") or [] if p.get("id")
        ]
        tariffs = {
            "electricity": _parse_tariff(
                "electricity",
                account.get("electricityAgreements") or [],
                account.get("allElectricityAgreements") or [],
            ),
            "gas": _parse_tariff(
                "gas",
                account.get("gasAgreements") or [],
                account.get("allGasAgreements") or [],
            ),
        }
        for fuel, tariff in tariffs.items():
            self._update_ending_issue(fuel, tariff)
        return tariffs

    def _update_ending_issue(self, fuel: str, tariff: FuelTariff | None) -> None:
        """Raise a repair in the weeks before a tariff ends with nothing to follow it.

        Cleared once a follow-on agreement appears, the end date moves out of
        the window, or the tariff has ended.
        """
        issue_id = tariff_ending_issue_id(self.account_number, fuel)
        now = dt_util.utcnow()
        if (
            tariff
            and tariff.ends
            and not tariff.renewed
            and now < tariff.ends <= now + timedelta(days=TARIFF_ENDING_WARNING_DAYS)
        ):
            last_day = tariff.last_day
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_TARIFF_ENDING,
                translation_placeholders={
                    "fuel": fuel,
                    "tariff": tariff.display_name or "your tariff",
                    "last_day": f"{last_day.day} {last_day:%B %Y}",
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)


# ── Meter readings → long-term statistics ──────────────────────────────────────


def statistic_id(account_number: str, fuel: str, kind: str) -> str:
    """Return the external statistic ID, e.g. eon_next_home:a_1234abcd_electricity_consumption."""
    slug = account_number.lower().replace("-", "_")
    return f"{DOMAIN}:{slug}_{fuel}_{kind}"


def _metadata(
    stat_id: str, name: str, unit: str, unit_class: str | None
) -> StatisticMetaData:
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=name,
        source=DOMAIN,
        statistic_id=stat_id,
        unit_class=unit_class,
        unit_of_measurement=unit,
    )


@dataclass(frozen=True)
class Reading:
    """One half-hour of consumption."""

    start: datetime
    end: datetime
    kwh: float
    cost: float | None  # GBP, VAT included, excluding standing charge
    # Which property the reading is for, so each one's days are tracked separately
    property_id: str = field(default="", compare=False)


def _parse_reading(node: dict[str, Any]) -> Reading | None:
    start = dt_util.parse_datetime(
        node.get("startAt")
        or ""  # pragma: no mutate: parse_datetime("") and ("XXXX") are both None
    )
    end = dt_util.parse_datetime(
        node.get("endAt")
        or ""  # pragma: no mutate: parse_datetime("") and ("XXXX") are both None
    )
    if not start or not end or node.get("value") is None:
        return None
    cost = next(
        (
            float(s["costInclTax"]["estimatedAmount"]) / 100
            for s in (node.get("metaData") or {}).get("statistics") or []
            if s.get("type") == "CONSUMPTION_COST" and s.get("costInclTax")
        ),
        None,
    )
    return Reading(
        dt_util.as_utc(start), dt_util.as_utc(end), float(node["value"]), cost
    )


@dataclass
class DayTotal:
    """Consumption and cost for one local calendar day, across every property."""

    day: date
    kwh: float = 0.0
    cost: float | None = 0.0  # None if any half-hour came without a cost
    # Distinct (start, end) periods seen for each property, so a day only
    # counts as complete for a property once every half-hour of it is in
    periods: dict[str, set[tuple[datetime, datetime]]] = field(default_factory=dict)

    @property
    def start(self) -> datetime:
        """Local midnight at the start of the day, in UTC."""
        # UTC, because subtracting two times in the same local zone ignores a clock change
        return dt_util.as_utc(dt_util.start_of_local_day(self.day))

    @property
    def end(self) -> datetime:
        """Local midnight at the end of the day (23 or 25 hours on when the clocks change)."""
        return dt_util.as_utc(dt_util.start_of_local_day(self.day + timedelta(days=1)))

    def is_complete_for(self, property_id: str) -> bool:
        """Whether one property's readings cover the whole day, with no gap.

        Periods are joined up rather than added, so two that overlap can't make
        up for a missing half-hour elsewhere in the day.
        """
        reached = self.start
        for start, end in sorted(self.periods.get(property_id, set())):
            if start > reached:
                return False
            reached = max(reached, end)
        return reached >= self.end


def _tally_days(days: dict[date, DayTotal], readings: list[Reading]) -> None:
    """Add each reading to the local day it starts in."""
    for reading in readings:
        day = dt_util.as_local(reading.start).date()
        total = days.setdefault(day, DayTotal(day))
        total.kwh += reading.kwh
        total.cost = (
            None
            if total.cost is None or reading.cost is None
            else total.cost + reading.cost
        )
        total.periods.setdefault(reading.property_id, set()).add(
            (reading.start, reading.end)
        )


def _latest_complete_day(days: dict[date, DayTotal]) -> DayTotal | None:
    """Return the most recent day that every property has a whole day of readings for.

    With more than one property on the account (say the old and new home
    after moving), one can be a day ahead of the other, so a day only counts
    once it is complete for each property that has a complete day in these
    readings. A property with no complete day at all (just started, or its
    supply ended part-way through a day) can't hold the others back.
    """
    properties = {p for total in days.values() for p in total.periods}
    tracked = {
        p
        for p in properties
        if any(total.is_complete_for(p) for total in days.values())
    }
    return next(
        (
            days[d]
            for d in sorted(days, reverse=True)
            if tracked and all(days[d].is_complete_for(p) for p in tracked)
        ),
        None,
    )


def _floor_hour(when: datetime) -> datetime:
    return when.replace(minute=0, second=0, microsecond=0)


def _whole_hours(span: timedelta) -> int:
    return int(span.total_seconds() // 3600)  # pragma: no mutate: same for x > 0


class PagingError(UpdateFailed):
    """E.ON's pages for a readings query never came to an end."""


def _only_this_fuel(err: UpdateFailed) -> bool:
    """Whether a failed fuel import leaves the other fuel worth trying.

    Only when E.ON answered this fuel's query with an error of its own, or its
    paging went wrong. Anything else (no connection, a timeout, an HTTP error,
    no token, a CDN pause, rate limiting) would only fail again for the next
    fuel, and cost more requests doing so.
    """
    return isinstance(err, (GraphQLError, PagingError)) and RATE_LIMIT_ERROR not in str(
        err
    )


def _is_gateway_timeout(err: UpdateFailed) -> bool:
    """Whether a failed query was too slow: E.ON's gateway (502/503/504) or ours.

    The request timeout (auth.REQUEST_TIMEOUT) can run out before E.ON's
    gateway gives up, and either way a smaller range is the answer. Not when
    the query may never have been sent, so a smaller one can't help: getting a
    token failed, or the connection couldn't be made in time.
    """
    if isinstance(err, TokenRefreshError):
        return False
    cause = err.__cause__
    return (
        isinstance(cause, TimeoutError)
        and not isinstance(cause, aiohttp.ConnectionTimeoutError)
    ) or (
        isinstance(cause, aiohttp.ClientResponseError)
        and cause.status in GATEWAY_TIMEOUT_STATUSES
    )


class EonNextConsumptionCoordinator(
    RidesOutBlips, DataUpdateCoordinator[dict[str, datetime | None]]
):
    """Imports half-hourly meter readings as external statistics.

    The data is the end of the latest imported reading per fuel, which the
    "data up to" sensors show so users can see how far behind E.ON Next is.
    A rate limit keeps those (see RidesOutBlips): nothing new was imported,
    so they are still right.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        ev: EonNextEVCoordinator,
        tariffs: EonNextTariffCoordinator,
    ) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_consumption",
            update_interval=timedelta(minutes=CONSUMPTION_CHECK_INTERVAL),
        )
        self._entry = entry
        self._ev = ev
        self._tariffs = tariffs
        self.account_number = ev.account_number
        self._import_lock = asyncio.Lock()
        # The latest whole day of readings per fuel, for the previous day sensors
        self.previous_day: dict[str, DayTotal] = {}
        # Whether the last import failed, even if a rate limit was ridden out
        # (which keeps last_update_success true): the Readings Stale sensors
        # report it as last_import_succeeded
        self.import_failed = False
        # When each fuel was last imported since HA started, so a check for
        # one fuel's readings doesn't fetch the other's again
        self._last_import: dict[str, datetime] = {}
        # How far each fuel's readings went at its last successful import. A
        # failed run doesn't update self.data, so this keeps a fuel imported
        # alongside one that failed from being fetched again at the retry
        self._imported_to: dict[str, datetime | None] = {}

    def meter_device_info(self, fuel: str) -> DeviceInfo:
        """Readings belong to the fuel's meter device, like its tariff."""
        return self._tariffs.meter_device_info(fuel)

    @property
    def fuels(self) -> list[str]:
        """Fuels the account is supplied with."""
        return [f for f in FUELS if (self._tariffs.data or {}).get(f)]

    async def _async_update_data(self) -> dict[str, datetime | None]:
        """Import any new readings for each fuel."""
        async with self._import_lock:
            # Imports from an older version may have gaps, so start them again
            full = self._entry.data.get(CONF_STATISTICS_VERSION, 1) < STATISTICS_VERSION
            previous = {**(self.data or {}), **self._imported_to}
            now = dt_util.utcnow()
            # Only the fuels whose readings are due; all of them on the first
            # import, a full one, or a refresh asked for when none is due
            due = [
                fuel
                for fuel in self.fuels
                if full
                or self._due_at(fuel, previous.get(fuel), now)
                <= now + timedelta(minutes=CONSUMPTION_DUE_TOLERANCE)
            ] or self.fuels
            latest = {fuel: previous.get(fuel) for fuel in self.fuels}
            failed: UpdateFailed | None = None
            for fuel in due:
                try:
                    latest[fuel] = await self._async_import_fuel(fuel, full)
                    self._last_import[fuel] = dt_util.utcnow()
                    self._imported_to[fuel] = latest[fuel]
                except UpdateFailed as err:
                    if not _only_this_fuel(err):
                        # What stops the run decides how it's retried (a rate
                        # limit is ridden out), whatever failed before it
                        failed = err
                        break
                    failed = failed or err
                    _LOGGER.debug(
                        "E.ON Next refused the %s readings; importing the rest: %s",
                        fuel,
                        err,
                    )
            if failed is not None:
                # Progress is saved a week at a time, so an hour from now the
                # import carries on from where it stopped
                self.update_interval = timedelta(minutes=CONSUMPTION_RETRY_INTERVAL)
                self.import_failed = True
                kept = self._ride_out(
                    failed,
                    (RATE_LIMIT_ERROR,),
                    timedelta(minutes=CONSUMPTION_RIDE_OUT_INTERVAL),
                )
                # A fuel imported before the rate limit shows its new readings
                return {**kept, **latest}
            self.update_interval = self._next_check(latest)
            self.import_failed = False
            self._note_good_poll()
            if full:
                data = {**self._entry.data, CONF_STATISTICS_VERSION: STATISTICS_VERSION}
                data.pop(CONF_BACKFILL_PROGRESS, None)
                self.hass.config_entries.async_update_entry(self._entry, data=data)
            return latest

    def _due_at(self, fuel: str, up_to: datetime | None, now: datetime) -> datetime:
        """When `fuel` should next be imported, given how far its readings go.

        Its next day of readings is due CONSUMPTION_READINGS_DUE_HOURS after
        the day "readings up to" falls in ends, so if only part of a day has
        arrived, the rest is due on the same footing. Once due, it's checked
        for every CONSUMPTION_CHECK_INTERVAL until it arrives; if its readings
        are stale or it has none yet, every CONSUMPTION_STALE_CHECK_INTERVAL.
        A fuel not imported since HA started is due now.
        """
        last = self._last_import.get(fuel)
        if last is None:
            return now
        if up_to is None or up_to < now - timedelta(hours=READINGS_STALE_HOURS):
            return last + timedelta(minutes=CONSUMPTION_STALE_CHECK_INTERVAL)
        # The end of the day up_to falls in: the next local midnight, in Home
        # Assistant's time zone like the Previous Day sensors, so a part-day
        # import waits only for the rest of that day, and the days the clocks
        # change come out right
        day_end = dt_util.start_of_local_day(
            dt_util.as_local(up_to).date() + timedelta(days=1)
        )
        next_day = day_end + timedelta(hours=CONSUMPTION_READINGS_DUE_HOURS)
        if last < next_day:
            return next_day
        # Already checked since they were due: again in a while
        return last + timedelta(minutes=CONSUMPTION_CHECK_INTERVAL)

    def _next_check(self, latest: dict[str, datetime | None]) -> timedelta:
        """How long until the next import: until the first fuel is due."""
        now = dt_util.utcnow()
        due = [self._due_at(fuel, latest.get(fuel), now) for fuel in self.fuels]
        if not due:
            return timedelta(minutes=CONSUMPTION_STALE_CHECK_INTERVAL)
        return min(due) - now

    def _save_backfill_progress(self, fuel: str, done_until: datetime) -> None:
        """Record that a full re-import of `fuel` is written up to `done_until`."""
        progress = dict(self._entry.data.get(CONF_BACKFILL_PROGRESS) or {})
        progress[fuel] = done_until.isoformat()
        self.hass.config_entries.async_update_entry(
            self._entry, data={**self._entry.data, CONF_BACKFILL_PROGRESS: progress}
        )

    async def _async_import_fuel(self, fuel: str, full: bool) -> datetime | None:
        """Fetch readings since the last import (with overlap) and write statistics.

        Statistics are written a week at a time. A full re-import also records
        how far it got, so if a request fails part-way the next run carries on
        from there instead of fetching the whole history again.
        """
        consumption_id = statistic_id(self.account_number, fuel, "consumption")
        cost_id = statistic_id(self.account_number, fuel, "cost")
        now = dt_util.utcnow()

        resume_from = None  # pragma: no mutate: None and "" are both falsy
        if full:
            saved = (self._entry.data.get(CONF_BACKFILL_PROGRESS) or {}).get(fuel)
            resume_from = dt_util.parse_datetime(saved) if saved else None

        if resume_from:
            fetch_from = resume_from
            bases = await self._async_sums_before(fetch_from, {consumption_id, cost_id})
            _LOGGER.info("Resuming E.ON Next %s backfill from %s", fuel, fetch_from)
        else:
            last = await get_instance(self.hass).async_add_executor_job(
                get_last_statistics, self.hass, 1, consumption_id, True, {"sum"}
            )
            if last.get(consumption_id) and not full:
                last_start = dt_util.utc_from_timestamp(
                    last[consumption_id][0]["start"]
                )
                fetch_from = last_start - timedelta(days=CONSUMPTION_OVERLAP_DAYS)
                bases = await self._async_sums_before(
                    fetch_from, {consumption_id, cost_id}
                )
            else:
                fetch_from = (now - timedelta(days=CONSUMPTION_BACKFILL_DAYS)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                bases = {}
                _LOGGER.info(
                    "Backfilling E.ON Next %s readings; this can take a minute", fuel
                )

        sums = {
            consumption_id: bases.get(consumption_id, 0.0),
            cost_id: bases.get(cost_id, 0.0),
        }
        latest: datetime | None = None
        total = uncosted = 0
        days: dict[date, DayTotal] = {}
        async for window_end, readings in self._async_iter_readings(
            fuel, fetch_from, now
        ):
            total += len(readings)
            uncosted += sum(r.cost is None for r in readings)
            _tally_days(days, readings)
            if readings:
                self._write_statistics(fuel, readings, sums, consumption_id, cost_id)
                batch_end = max(r.end for r in readings)
                latest = batch_end if latest is None else max(latest, batch_end)
            if full:
                # Floor to the hour so a resumed run re-fetches any partial hour
                self._save_backfill_progress(fuel, _floor_hour(window_end))

        if uncosted:
            _LOGGER.warning(
                "E.ON Next returned %d of %d %s half-hours without a cost; "
                "they are imported with no cost",
                uncosted,
                total,
                fuel,
            )
        # Each import re-reads the last few days, so the latest whole day is
        # always among these readings. If nothing came back, keep the last one
        if previous_day := _latest_complete_day(days):
            self.previous_day[fuel] = previous_day
        if latest is None:
            return self.data.get(fuel) if self.data else None
        return latest

    def _write_statistics(
        self,
        fuel: str,
        readings: list[Reading],
        sums: dict[str, float],
        consumption_id: str,
        cost_id: str,
    ) -> None:
        """Write one batch of readings as hourly statistics, advancing `sums`."""
        # Long-term statistics are hourly, so add each pair of half-hours together
        hourly_kwh: dict[datetime, float] = defaultdict(float)
        hourly_cost: dict[datetime, float] = defaultdict(float)
        for reading in readings:
            hour = _floor_hour(reading.start)
            hourly_kwh[hour] += reading.kwh
            if reading.cost is not None:
                hourly_cost[hour] += reading.cost

        kwh_rows: list[StatisticData] = []
        cost_rows: list[StatisticData] = []
        for hour in sorted(hourly_kwh):
            sums[consumption_id] += hourly_kwh[hour]
            sums[cost_id] += hourly_cost.get(hour, 0.0)
            kwh_rows.append(
                StatisticData(
                    start=hour,
                    state=round(hourly_kwh[hour], 3),
                    sum=round(sums[consumption_id], 3),
                )
            )
            cost_rows.append(
                StatisticData(
                    start=hour,
                    state=round(hourly_cost.get(hour, 0.0), 4),
                    sum=round(sums[cost_id], 4),
                )
            )

        label = fuel.capitalize()
        async_add_external_statistics(
            self.hass,
            _metadata(
                consumption_id,
                f"E.ON Next {label} Consumption",
                UnitOfEnergy.KILO_WATT_HOUR,
                "energy",
            ),
            kwh_rows,
        )
        async_add_external_statistics(
            self.hass,
            _metadata(cost_id, f"E.ON Next {label} Cost", CURRENCY, None),
            cost_rows,
        )
        _LOGGER.debug(
            "Imported %d hours of E.ON Next %s readings from %s",
            len(kwh_rows),
            fuel,
            kwh_rows[0]["start"],
        )

    async def _async_sums_before(
        self, when: datetime, stat_ids: set[str]
    ) -> dict[str, float]:
        """Return each statistic's running sum just before `when`."""
        rows = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            when - timedelta(days=30),
            when,
            stat_ids,
            "hour",
            None,
            {"sum"},
        )
        return {
            stat: float(values[-1]["sum"] or 0.0)
            for stat, values in rows.items()
            if values
        }

    async def _async_iter_readings(
        self, fuel: str, start: datetime, end: datetime
    ) -> AsyncIterator[tuple[datetime, list[Reading]]]:
        """Yield (window end, readings) a week at a time, across every property."""
        # Skip straight to the first reading so a backfill doesn't walk
        # through years of empty weeks before supply started
        firsts: dict[str, datetime] = {}
        for property_id in self._tariffs.property_ids:
            first = await self._async_find_first_reading(property_id, fuel, start, end)
            if first:
                firsts[property_id] = first
        if not firsts:
            return

        # Whole hours, so no hour is split between two windows
        chunk_start = _floor_hour(max(start, min(firsts.values())))
        while chunk_start < end:
            chunk_end = min(chunk_start + timedelta(days=MEASUREMENTS_CHUNK_DAYS), end)
            readings: list[Reading] = []
            for property_id, first in firsts.items():
                if first >= chunk_end:
                    continue
                chunk = await self._async_query_split_on_timeout(
                    property_id, fuel, chunk_start, chunk_end, MEASUREMENTS_PAGE_SIZE
                )
                if any(r.cost is None for r in chunk):
                    chunk = await self._async_refetch_by_day(
                        property_id, fuel, chunk_start, chunk_end
                    )
                readings += [replace(r, property_id=property_id) for r in chunk]
            yield chunk_end, readings
            chunk_start = chunk_end
            if chunk_start < end:
                await asyncio.sleep(1)  # be gentle during a backfill

    async def _async_refetch_by_day(
        self, property_id: str, fuel: str, start: datetime, end: datetime
    ) -> list[Reading]:
        """Fetch a range one day at a time, which Kraken costs even across a tariff change."""
        readings: list[Reading] = []
        day_start = start
        while day_start < end:
            await asyncio.sleep(1)
            day_end = min(day_start + timedelta(days=1), end)
            readings += await self._async_query_split_on_timeout(
                property_id, fuel, day_start, day_end, MEASUREMENTS_PAGE_SIZE
            )
            day_start = day_end
        return readings

    async def _async_find_first_reading(
        self, property_id: str, fuel: str, start: datetime, end: datetime
    ) -> datetime | None:
        """Return the start of the earliest reading between `start` and `end`.

        Asking for the first reading across the whole range in one query makes
        E.ON's gateway time out on a two-year backfill (HTTP 504), so this
        looks one window at a time, oldest first, and stops at the first
        window that has anything in it. If a window times out, the window is
        halved (down to MEASUREMENTS_MIN_SPLIT_HOURS) and kept at that size
        for the rest of the search.
        """
        window = timedelta(days=MEASUREMENTS_PROBE_DAYS)
        smallest = timedelta(hours=MEASUREMENTS_MIN_SPLIT_HOURS)
        window_start = start
        while window_start < end:
            window_end = min(window_start + window, end)
            try:
                first = await self._async_query_measurements(
                    property_id, fuel, window_start, window_end, 1
                )
            except UpdateFailed as err:
                if not _is_gateway_timeout(err) or window / 2 < smallest:
                    raise
                window = timedelta(hours=_whole_hours(window) // 2)
                _LOGGER.info(
                    "E.ON Next timed out looking for the first %s reading; "
                    "searching %s at a time instead",
                    fuel,
                    window,
                )
                await asyncio.sleep(2)
                continue
            if first:
                return first[0].start
            window_start = window_end
            if window_start < end:
                await asyncio.sleep(1)  # be gentle during a backfill
        return None

    async def _async_query_split_on_timeout(
        self, property_id: str, fuel: str, start: datetime, end: datetime, limit: int
    ) -> list[Reading]:
        """Query a range, halving it and retrying if E.ON's gateway times out.

        A 502/503/504 here comes from the nginx gateway in front of Kraken
        giving up on a slow query, not from a bad request, so a smaller range
        usually succeeds. Ranges are split on whole hours so no hour is ever
        divided between two queries, down to MEASUREMENTS_MIN_SPLIT_HOURS;
        below that the error is raised and the import tries again later.
        """
        try:
            readings = await self._async_query_measurements(
                property_id, fuel, start, end, limit
            )
        except UpdateFailed as err:
            if not _is_gateway_timeout(err):
                raise
            half_hours = _whole_hours(end - start) // 2
            if half_hours < MEASUREMENTS_MIN_SPLIT_HOURS:
                raise
            middle = start + timedelta(hours=half_hours)
            _LOGGER.info(
                "E.ON Next timed out on %s readings %s to %s; retrying as two smaller queries",
                fuel,
                start,
                end,
            )
            await asyncio.sleep(2)
            first_half = await self._async_query_split_on_timeout(
                property_id, fuel, start, middle, limit
            )
            await asyncio.sleep(1)
            return first_half + await self._async_query_split_on_timeout(
                property_id, fuel, middle, end, limit
            )
        # Only the half-hours that start in this range: one E.ON also sends from
        # either side of it belongs to the neighbouring range, so it would
        # otherwise be counted twice where two ranges meet (window, day or split
        # boundaries). Readings carry no meter, so this is how a repeat is told
        # apart from a second meter's reading for the same half-hour
        kept = [r for r in readings if start <= r.start < end]
        if len(kept) < len(readings):
            _LOGGER.debug(
                "Left out %d %s readings from outside %s to %s",
                len(readings) - len(kept),
                fuel,
                start,
                end,
            )
        return kept

    async def _async_query_measurements(
        self, property_id: str, fuel: str, start: datetime, end: datetime, limit: int
    ) -> list[Reading]:
        """Return up to `limit` readings per page, following pages until done."""
        readings: list[Reading] = []
        after: str | None = None
        cursors: set[str] = set()
        for _ in range(MEASUREMENTS_MAX_PAGES):
            data = await self._ev.async_graphql_query(
                QUERY_MEASUREMENTS,
                {
                    "propertyId": property_id,
                    "startAt": start.isoformat(),
                    "endAt": end.isoformat(),
                    "filters": [MEASUREMENT_FILTERS[fuel]],
                    "first": limit,
                    "after": after,
                },
            )
            measurements = (data.get("property") or {}).get("measurements") or {}
            for edge in measurements.get("edges") or []:
                if reading := _parse_reading(edge.get("node") or {}):
                    readings.append(reading)
            page = measurements.get("pageInfo") or {}
            if limit == 1 or not page.get("hasNextPage") or not page.get("endCursor"):
                return readings
            after = page["endCursor"]
            # A cursor seen before would only fetch the same pages round again
            if after in cursors:
                raise PagingError(
                    f"E.ON Next's {fuel} readings for {start} to {end} kept "
                    f"returning to the same page"
                )
            cursors.add(after)
        raise PagingError(
            f"E.ON Next's {fuel} readings for {start} to {end} ran past "
            f"{MEASUREMENTS_MAX_PAGES} pages"
        )
