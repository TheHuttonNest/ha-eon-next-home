"""The E.ON Next Home integration."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.update_coordinator import UpdateFailed

from .account import EonNextAccountCoordinator
from .const import (
    ATTR_CONFIG_ENTRY_ID,
    ATTR_EXPECTED_VEHICLE_ID,
    ATTR_READY_BY,
    ATTR_TARGET_CHARGE,
    ATTR_WAIT_FOR_PLAN,
    CONF_ACCOUNT_NUMBER,
    CONF_NAME_DEVICE_AFTER_VEHICLE,
    DOMAIN,
    SERVICE_REPLAN,
    SERVICE_SET_CHARGE_PREFERENCES,
)
from .coordinator import EonNextEVCoordinator, vehicle_link_issue_id
from .energy import (
    EonNextConfigEntry,
    EonNextConsumptionCoordinator,
    EonNextData,
    EonNextTariffCoordinator,
    tariff_ending_issue_id,
)
from .history import EonNextChargingHistoryCoordinator
from .meter_info import (
    EonNextMeterInfoCoordinator,
    device_identifiers,
    place_new_meter_devices,
)

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _in_steps_of_5(value: int) -> int:
    """The target charge moves in 5% steps, as the entity and the action's slider do."""
    if value % 5:
        raise vol.Invalid(f"target_charge must be a multiple of 5, not {value}")
    return value


SET_CHARGE_PREFERENCES_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
            vol.Optional(ATTR_EXPECTED_VEHICLE_ID): vol.All(
                cv.string, vol.Strip, vol.Length(min=1)
            ),
            vol.Optional(ATTR_TARGET_CHARGE): vol.All(
                vol.Coerce(int), vol.Range(min=10, max=100), _in_steps_of_5
            ),
            vol.Optional(ATTR_READY_BY): cv.time,
            vol.Optional(ATTR_WAIT_FOR_PLAN, default=False): cv.boolean,
        }
    ),
    cv.has_at_least_one_key(ATTR_TARGET_CHARGE, ATTR_READY_BY),
)
REPLAN_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_EXPECTED_VEHICLE_ID): vol.All(
            cv.string, vol.Strip, vol.Length(min=1)
        ),
        vol.Optional(ATTR_WAIT_FOR_PLAN, default=False): cv.boolean,
    }
)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TIME,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions (once, for every account)."""

    async def _set_charge_preferences(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinator_for(hass, call)
        ready_by = call.data.get(ATTR_READY_BY)

        async def write(vehicle_id: str | None) -> dict[str, Any]:
            held = await coordinator.async_set_charge_preferences(
                target_soc=call.data.get(ATTR_TARGET_CHARGE),
                expected_vehicle_id=vehicle_id,
                ready_by=ready_by.strftime("%H:%M") if ready_by else None,
            )
            # E.ON re-plans after a change; pick the new slots up
            await coordinator.async_request_refresh()
            return held

        return await _with_plan(coordinator, call, write)

    async def _replan(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinator_for(hass, call)

        async def write(vehicle_id: str | None) -> dict[str, Any]:
            return await coordinator.async_replan(vehicle_id)

        return await _with_plan(coordinator, call, write)

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_CHARGE_PREFERENCES,
        _set_charge_preferences,
        schema=SET_CHARGE_PREFERENCES_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REPLAN,
        _replan,
        schema=REPLAN_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    return True


async def _with_plan(
    coordinator: EonNextEVCoordinator,
    call: ServiceCall,
    write: Callable[[str | None], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """Make the write; with wait_for_plan, also wait for E.ON's new plan.

    The plan is read before the write so a change E.ON makes straight away
    still counts. The wait happens after the write has released its lock, so
    the entities can be changed meanwhile. If the plan can't be read before
    the write, the write is still made; the last poll's plan then decides
    when to stop waiting if it was for the car the write went to, and the
    plan is returned without a comparison. The plan waited for is always
    that of the car written to, as read back from E.ON.

    write is given the car it must go to (None for whichever is linked).
    """
    expected = call.data.get(ATTR_EXPECTED_VEHICLE_ID)
    if not call.data[ATTR_WAIT_FOR_PLAN]:
        return await write(expected)
    # The car the plan is for, read fresh. The write is held to the same car,
    # so the plan waited for is always that of the car written to: if E.ON
    # switches car first, the write is refused and nothing is changed
    vehicle_id = expected
    before: list[dict[str, Any]] | None = None
    compared = True
    polled_car: str | None = None
    try:
        if vehicle_id is None:
            vehicle_id = await coordinator.async_linked_vehicle_id()
        before = await coordinator.async_planned_dispatches(vehicle_id)
    except UpdateFailed as err:
        # Still make the write, as without wait_for_plan. The last poll's plan
        # stands in to tell when E.ON has re-planned (so the old plan, or one
        # caught mid-clear, isn't returned), but it may be out of date, so the
        # plan is returned without a comparison (changed is None)
        _LOGGER.debug("Couldn't read E.ON Next's plan before the change: %s", err)
        compared = False
        # Taken now, before the write asks for a refresh
        polled_car = vehicle_id or coordinator.device_id
        before = coordinator.polled_plan(polled_car)
    result = await write(vehicle_id)
    # Wait for the plan of the car the write went to, as read back from E.ON:
    # if the linked car couldn't be read first, the write found it itself, and
    # it may not be the car seen at the last poll
    device_id = result.get("vehicle_id") or vehicle_id
    if device_id != polled_car and not compared:
        # The last poll's plan only stands in if it was for that car
        before = None
    plan = await coordinator.async_wait_for_new_plan(
        before, device_id, compared=compared
    )
    await coordinator.async_request_refresh()
    return {**result, "plan": plan}


def _coordinator_for(hass: HomeAssistant, call: ServiceCall) -> EonNextEVCoordinator:
    """The EV coordinator an action is for: the one named, or the only one loaded."""
    loaded: dict[str, EonNextData] = {
        entry.entry_id: entry.runtime_data
        for entry in hass.config_entries.async_entries(DOMAIN)
        if hasattr(entry, "runtime_data")
    }
    entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
    if entry_id:
        if entry_id not in loaded:
            raise ServiceValidationError(
                f"E.ON Next account {entry_id} isn't set up or hasn't finished loading"
            )
        return loaded[entry_id].ev
    if not loaded:
        raise ServiceValidationError(
            "E.ON Next isn't set up or hasn't finished loading"
        )
    if len(loaded) > 1:
        raise ServiceValidationError(
            "More than one E.ON Next account is set up; choose one with config_entry_id"
        )
    return next(iter(loaded.values())).ev


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Bring an older config entry up to date.

    1.2 (minor version 2): the device used to be named after the car E.ON is
    linked to, renaming itself (and every entity's friendly name) when E.ON
    switched cars. New entries use a fixed name; entries made before keep the
    old behaviour so nothing of the user's is renamed.
    """
    if entry.version > 1:
        # Made by a newer version of the integration: can't be read safely
        return False
    if entry.minor_version < 2:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_NAME_DEVICE_AFTER_VEHICLE: True},
            minor_version=2,
        )
        _LOGGER.debug("Migrated E.ON Next entry %s to version 1.2", entry.entry_id)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: EonNextConfigEntry) -> bool:
    """Set up E.ON Next Home from a config entry."""
    coordinator = EonNextEVCoordinator(hass, entry)
    # The coordinator owns its HTTP session. Registered before the first
    # refresh because HA also runs unload callbacks when setup is retried.
    entry.async_on_unload(coordinator.async_close_session)
    entry.async_on_unload(
        hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, coordinator.async_close_session
        )
    )

    # Perform the first refresh. If this fails it raises and the entry is retried
    # later rather than silently adding entities with no data.
    await coordinator.async_config_entry_first_refresh()

    # Tariffs decide which energy entities exist (e.g. gas), so load them first too
    tariffs = EonNextTariffCoordinator(hass, coordinator)
    await tariffs.async_config_entry_first_refresh()

    consumption = EonNextConsumptionCoordinator(hass, entry, coordinator, tariffs)
    # Keep the statistics import running even if the "data up to" sensors are
    # disabled; a coordinator with no listeners stops polling.
    entry.async_on_unload(consumption.async_add_listener(_noop))
    # The first run may backfill months of readings, so don't hold up setup for it
    entry.async_create_background_task(
        hass, consumption.async_refresh(), f"{DOMAIN}_consumption_import"
    )

    # The balance and payments are extra information too: like the history
    # below, they're unknown until the first answer rather than holding up setup
    account = EonNextAccountCoordinator(hass, coordinator)
    entry.async_create_background_task(
        hass, account.async_refresh(), f"{DOMAIN}_account"
    )

    # Accounts without an EV (energy-only customers) have no history to fetch
    history = None
    if not coordinator.has_ev:
        # The EV entities are only created when an EV exists, so reload once one
        # shows up. The listener also keeps the EV coordinator polling.
        reloading = False  # pragma: no mutate: None is falsy like False

        @callback
        def _reload_when_ev_appears() -> None:
            nonlocal reloading
            if coordinator.has_ev and not reloading:
                reloading = True
                _LOGGER.info(
                    "An EV has appeared on the account; reloading to add its entities"
                )
                hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))

        entry.async_on_unload(coordinator.async_add_listener(_reload_when_ev_appears))
    else:
        # History is extra information, so don't hold up setup for it: its sensors
        # show unknown until the first answer, and a failure just retries on schedule
        history = EonNextChargingHistoryCoordinator(hass, coordinator)
        entry.async_create_background_task(
            hass, history.async_refresh(), f"{DOMAIN}_charging_history"
        )
        entry.async_on_unload(coordinator.async_add_listener(history.follow_car))

    # Meter details only describe the meter devices, so a failure doesn't stop
    # setup. It is awaited so the devices start with their make and model.
    meter_info = EonNextMeterInfoCoordinator(hass, entry, coordinator, tariffs)
    await meter_info.async_refresh()
    # The daily refresh keeps the meter devices current, so it runs even when
    # no entity listens to it
    entry.async_on_unload(meter_info.async_add_listener(_noop))

    entry.runtime_data = EonNextData(
        ev=coordinator,
        tariffs=tariffs,
        consumption=consumption,
        history=history,
        meter_info=meter_info,
        account=account,
    )

    existing = device_identifiers(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    place_new_meter_devices(hass, entry, coordinator.account_number, existing)

    # Reload the entry whenever the user saves new options (e.g. scan interval).
    # Update listeners also fire when entry data changes, such as every token
    # refresh, so compare the options rather than reloading on every change.
    options = dict(entry.options)

    async def _async_reload_on_options_change(
        hass: HomeAssistant, entry: EonNextConfigEntry
    ) -> None:
        if dict(entry.options) != options:
            await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_async_reload_on_options_change))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: EonNextConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: EonNextConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Let the user delete a device only once none of our entities use it.

    A device is left behind when, say, the account stops taking gas: its
    entities stay in the registry but are no longer offered, so a device with
    none of the current entities on it is safe to delete. Disabled entities
    count, as they are still offered. While the entry isn't loaded we can't
    tell which are current, so nothing can be deleted then.
    """
    if entry.state is not ConfigEntryState.LOADED:
        return False
    offered = entry.runtime_data.offered
    registered = er.async_entries_for_device(
        er.async_get(hass), device.id, include_disabled_entities=True
    )
    return not any(
        e.unique_id in offered
        for e in registered
        if e.config_entry_id == entry.entry_id
    )


async def async_remove_entry(hass: HomeAssistant, entry: EonNextConfigEntry) -> None:
    """Clear this entry's repair issues when the integration is removed."""
    ir.async_delete_issue(hass, DOMAIN, vehicle_link_issue_id(entry.entry_id))
    account = entry.data.get(CONF_ACCOUNT_NUMBER)
    if account:
        for fuel in ("electricity", "gas"):
            ir.async_delete_issue(hass, DOMAIN, tariff_ending_issue_id(account, fuel))


@callback
def _noop() -> None:
    """Coordinator listener that does nothing."""
