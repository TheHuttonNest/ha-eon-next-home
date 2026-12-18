"""Constants for the E.ON Next Home integration."""

DOMAIN = "eon_next_home"
ATTRIBUTION = "Data provided by E.ON Next"

# Kraken GraphQL endpoint (used for auth and data)
GRAPHQL_URL = "https://api.eonnext-kraken.energy/v1/graphql/"

# Config entry data keys (in addition to CONF_API_KEY from HA)
CONF_TOKEN = "token"
CONF_TOKEN_EXPIRY = "token_expiry"  # Unix timestamp
CONF_ACCOUNT_NUMBER = "account_number"
CONF_DEVICE_ID = "device_id"
# The car chosen with the Vehicle Choice select, for accounts with more than one
# car registered for smart charging. Absent: the first car E.ON lists, as before
CONF_VEHICLE_ID = "vehicle_id"
# Set on entries made before 1.6 (by the minor-version migration): the device
# keeps taking its name from the car E.ON is linked to, as it always did, so
# nothing is renamed. New entries name the device DEVICE_NAME instead, which
# doesn't change when E.ON is linked to another car
CONF_NAME_DEVICE_AFTER_VEHICLE = "name_device_after_vehicle"
DEVICE_NAME = "E.ON Next"
CONF_STATISTICS_VERSION = "statistics_version"
# Per fuel, how far a full re-import has got, so a failed one resumes there
CONF_BACKFILL_PROGRESS = "backfill_progress"

# Polling interval — configurable via the integration's options flow
CONF_SCAN_INTERVAL = "scan_interval"
DEFAULT_SCAN_INTERVAL = 15  # minutes
MIN_SCAN_INTERVAL = 2  # hard floor — below this risks rate-limiting

# Adaptive polling (opt-in): poll every MIN_SCAN_INTERVAL minutes for a short
# while after the car is plugged in or unplugged or E.ON changes its plan (when
# E.ON is working out what to do); the scan interval the rest of the time
CONF_ADAPTIVE_POLLING = "adaptive_polling"
ADAPTIVE_BUSY_MINUTES = 15  # how long the faster polling lasts after a change

# Smart Charge No Plan: how long a plugged-in car below its target may go
# without a plan before it counts (E.ON usually plans within a few minutes)
NO_PLAN_GRACE_MINUTES = 15

# ── GraphQL ────────────────────────────────────────────────────────────────────
# E.ON Next moved customer sign-in to Auth0 in Oct 2026 and removed email/password
# from obtainKrakenToken, so we authenticate with the account's live API key.
MUTATION_OBTAIN_TOKEN = """
mutation ObtainKrakenToken($input: ObtainJSONWebTokenInput!) {
  obtainKrakenToken(input: $input) {
    token
    payload
  }
}
"""

QUERY_ACCOUNTS = """
query {
  viewer {
    accounts {
      number
    }
  }
}
"""

# Kraken has deprecated the queries this integration first used
# (registeredKrakenflexDevice, vehicleChargingPreferences and plannedDispatches,
# all past their removal dates on E.ON's API) in favour of `devices` and
# `flexPlannedDispatches`. Planned dispatches are per device, so they need the EV's
# device ID: once it is known one request fetches everything.
_EV_DEVICE_FIELDS = """
  devices(accountNumber: $accountNumber) {
    id
    name
    deviceType
    status {
      current currentState isSuspended
      ... on SmartFlexVehicleStatus { stateOfCharge { value timestamp } stateOfChargeLimit { upperSocLimit } }
      ... on SmartFlexChargePointStatus { stateOfCharge { value timestamp } stateOfChargeLimit { upperSocLimit } }
    }
    preferences { schedules { dayOfWeek time max } }
    alerts { message publishedAt }
    reAuthenticationState { isEligible }
    ... on SmartFlexVehicle {
      make
      model
      vehicleBatterySize
      chargePointPowerOutput
    }
  }
"""

# Deprecated too (removal on or after 2027-01-23). Kept in its own fragment so it
# can be dropped from the request the moment E.ON removes it, without taking the
# rest of the EV data down with it.
_OCPP_FIELDS = """
  ocppConnection(accountNumber: $accountNumber) {
    isConnected
  }
"""

_DISPATCH_FIELDS = """
  flexPlannedDispatches(deviceId: $deviceId) {
    start
    end
    type
    energyAddedKwh
  }
"""

QUERY_EV_DATA = (
    "query GetEVData($accountNumber: String!) {"
    + _EV_DEVICE_FIELDS
    + _OCPP_FIELDS
    + "}"
)

QUERY_EV_DATA_WITH_DISPATCHES = (
    "query GetEVDataAndDispatches($accountNumber: String!, $deviceId: String!) {"
    + _EV_DEVICE_FIELDS
    + _OCPP_FIELDS
    + _DISPATCH_FIELDS
    + "}"
)

# The same two without ocppConnection, used once E.ON rejects that field
QUERY_EV_DATA_NO_OCPP = (
    "query GetEVData($accountNumber: String!) {" + _EV_DEVICE_FIELDS + "}"
)

QUERY_EV_DATA_WITH_DISPATCHES_NO_OCPP = (
    "query GetEVDataAndDispatches($accountNumber: String!, $deviceId: String!) {"
    + _EV_DEVICE_FIELDS
    + _DISPATCH_FIELDS
    + "}"
)

QUERY_DISPATCHES = "query GetDispatches($deviceId: String!) {" + _DISPATCH_FIELDS + "}"

# flexPlannedDispatches.type -> the meta.source values plannedDispatches used, which
# the boost switch and the slot attributes report
DISPATCH_TYPE_SOURCES = {
    "SMART": "smart-charge",
    "BOOST": "bump-charge",
    "TEST": "test-charge",
}

WEEKDAYS = ("MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY")
WEEKEND = ("SATURDAY", "SUNDAY")

# ── Energy (meter readings and tariffs) ────────────────────────────────────────
# Tariffs change rarely; unitRates on a half-hourly tariff covers today and tomorrow.
TARIFF_SCAN_INTERVAL = 60  # minutes
# Raise a repair this long before a fixed-term tariff ends, unless E.ON already
# holds a follow-on agreement for that fuel
TARIFF_ENDING_WARNING_DAYS = 42
# Meter readings arrive as a daily batch, a day's worth for each fuel at a
# time: on the account this was tuned on, 12-20 hours after the day ends for
# electricity and 20-36 hours for gas. So a fuel's next day isn't looked for until this long after
# it ends, then is checked for every CONSUMPTION_CHECK_INTERVAL until it
# arrives. Each HA start also runs an import.
CONSUMPTION_READINGS_DUE_HOURS = 12
CONSUMPTION_CHECK_INTERVAL = 2 * 60  # minutes
# A fuel whose readings are already stale (a smart meter, DCC or consent
# problem) or that has none yet isn't expecting them any time soon, so while
# only such fuels are waiting the checks are this far apart
CONSUMPTION_STALE_CHECK_INTERVAL = 6 * 60  # minutes
# A scheduled import can start a moment before the time it was set for; a
# fuel due within this is imported with it
CONSUMPTION_DUE_TOLERANCE = 1  # minutes
# A rate-limited import keeps showing the last "readings up to" for up to
# twice this since the last good import (see RidesOutBlips), as a day's
# readings can turn up at any time of day
CONSUMPTION_RIDE_OUT_INTERVAL = 24 * 60  # minutes
# Each run re-imports this many days so late or corrected half-hours are picked up.
CONSUMPTION_OVERLAP_DAYS = 3
# How far back the first import looks. The API simply returns nothing before supply start.
CONSUMPTION_BACKFILL_DAYS = 730
# Kraken rejects pages over its limit with KT-CT-1202; 1000 is accepted.
MEASUREMENTS_PAGE_SIZE = 1000
# A week of half-hours fits in one page, so this many means E.ON's paging has
# gone wrong (a cursor that never ends): the import stops and tries again later.
MEASUREMENTS_MAX_PAGES = 20
# Long ranges that span a tariff change can come back without cost data, so
# readings are fetched a week at a time, and a week that still lacks costs is
# fetched again a day at a time.
MEASUREMENTS_CHUNK_DAYS = 7

# Looking for the first reading across the whole backfill window in one query
# makes E.ON's gateway time out (HTTP 504) on long histories, so it is done a
# window at a time, oldest first
MEASUREMENTS_PROBE_DAYS = 30

# When E.ON's gateway times out (502/503/504) a query is split in half and
# retried, down to this many hours, before the import gives up for this run
MEASUREMENTS_MIN_SPLIT_HOURS = 6
GATEWAY_TIMEOUT_STATUSES = (502, 503, 504)

# After a failed import, try again this soon instead of waiting until the next
# day's readings are due
CONSUMPTION_RETRY_INTERVAL = 60  # minutes

# Readings normally arrive up to 2 days late, so "readings up to" can be
# nearly 72 hours old on a normal day. Past this,
# a whole day is overdue and the "Readings Stale" binary sensor turns on (a
# smart meter, DCC or consent problem, or the import failing)
READINGS_STALE_HOURS = 96

# Bump to make every install re-import its full history once (e.g. after a
# fix to how readings are fetched).
STATISTICS_VERSION = 2

# All rates and standing charges are in pence, VAT included.
_TARIFF_FIELDS = "displayName productCode tariffCode standingCharge isExport"

QUERY_TARIFFS = f"""
query GetTariffs($accountNumber: String!) {{
  account(accountNumber: $accountNumber) {{
    properties {{
      id
    }}
    electricityAgreements(active: true) {{
      validFrom
      validTo
      tariff {{
        __typename
        ... on StandardTariff {{ {_TARIFF_FIELDS} unitRate }}
        ... on HalfHourlyTariff {{ {_TARIFF_FIELDS} unitRates {{ validFrom validTo value }} }}
        ... on DayNightTariff {{ {_TARIFF_FIELDS} }}
        ... on ThreeRateTariff {{ {_TARIFF_FIELDS} }}
        ... on FourRateEvTariff {{ {_TARIFF_FIELDS} }}
        ... on PrepayTariff {{ {_TARIFF_FIELDS} }}
      }}
    }}
    gasAgreements(active: true) {{
      validFrom
      validTo
      tariff {{ {_TARIFF_FIELDS} unitRate }}
    }}
    allElectricityAgreements: electricityAgreements {{
      validFrom
      isRevoked
      tariff {{ ... on TariffType {{ isExport }} }}
    }}
    allGasAgreements: gasAgreements {{
      validFrom
      isRevoked
    }}
  }}
}}
"""

# Half-hourly readings with E.ON Next's own costing. Values are kWh (gas is
# converted from m³ by Kraken); costInclTax.estimatedAmount is in pence despite
# being labelled GBP.
QUERY_MEASUREMENTS = """
query GetMeasurements(
  $propertyId: ID!, $startAt: DateTime!, $endAt: DateTime!,
  $filters: [UtilityFiltersInput], $first: Int!, $after: String
) {
  property(id: $propertyId) {
    measurements(
      startAt: $startAt, endAt: $endAt, timezone: "Europe/London",
      utilityFilters: $filters, first: $first, after: $after
    ) {
      pageInfo {
        hasNextPage
        endCursor
      }
      edges {
        node {
          value
          ... on IntervalMeasurementType {
            startAt
            endAt
          }
          metaData {
            statistics {
              type
              costInclTax {
                estimatedAmount
              }
            }
          }
        }
      }
    }
  }
}
"""

MEASUREMENT_FILTERS = {
    "electricity": {
        "electricityFilters": {
            "readingFrequencyType": "THIRTY_MIN_INTERVAL",
            "readingDirection": "CONSUMPTION",
        }
    },
    "gas": {"gasFilters": {"readingFrequencyType": "THIRTY_MIN_INTERVAL"}},
}

# Writes the EV's charging preferences (replaces setVehicleChargePreferences, whose
# removal date has passed). Takes one schedule per day of the week, and Kraken
# rejects a write whose days differ, so every day gets the same values.
MUTATION_SET_DEVICE_PREFS = """
mutation SetDevicePreferences($input: SmartFlexDevicePreferencesInput!) {
  setDevicePreferences(input: $input) {
    id
  }
}
"""

# Read back after every write: E.ON can accept a change and still not keep it
# (it sometimes resets the car to its own defaults), so a write is only
# confirmed once E.ON shows the new schedules
QUERY_DEVICE_PREFERENCES = """
query GetDevicePreferences($accountNumber: String!) {
  devices(accountNumber: $accountNumber) {
    id
    name
    deviceType
    status { isSuspended currentState }
    preferences { schedules { dayOfWeek time max } }
  }
}
"""

# Input type: SmartControlInput { deviceId: ID!, action: SmartControlAction! }
# SmartControlAction enum values: SUSPEND | UNSUSPEND
MUTATION_SMART_CONTROL = """
mutation UpdateSmartControl($deviceId: ID!, $action: SmartControlAction!) {
  updateDeviceSmartControl(input: { deviceId: $deviceId, action: $action }) {
    id
  }
}
"""

# Used when E.ON reports no preferences to fill a value the caller didn't give
DEFAULT_TARGET_SOC = 80
DEFAULT_READY_BY = "07:00"

# Fired when the target charge or ready-by time changes. changed_by is
# "home_assistant" (a write from this integration, once E.ON confirms it) or
# "outside_home_assistant" (the E.ON Next app, or E.ON itself)
EVENT_PREFERENCES_CHANGED = f"{DOMAIN}_preferences_changed"
# Fired when a poll finds E.ON's planned charging slots have changed
EVENT_PLAN_CHANGED = f"{DOMAIN}_plan_changed"

SERVICE_SET_CHARGE_PREFERENCES = "set_charge_preferences"
SERVICE_REPLAN = "replan"
ATTR_EXPECTED_VEHICLE_ID = "expected_vehicle_id"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_TARGET_CHARGE = "target_charge"
ATTR_READY_BY = "ready_by"
ATTR_WAIT_FOR_PLAN = "wait_for_plan"

# wait_for_plan: E.ON usually re-plans within a few minutes of a change
PLAN_WAIT_MINUTES = 10
PLAN_CHECK_SECONDS = 30
PLAN_CHECKS = PLAN_WAIT_MINUTES * 60 // PLAN_CHECK_SECONDS

# SmartFlexDeviceState values in which Kraken can smart-charge the car right now
# (at home, plugged in and controllable). Any other state means E.ON can't plan:
# e.g. SMART_CONTROL_NOT_AVAILABLE (away or unplugged), LOST_CONNECTION, SMART_CONTROL_OFF.
SMART_CONTROL_READY_STATES = frozenset(
    {"SMART_CONTROL_CAPABLE", "SMART_CONTROL_IN_PROGRESS", "BOOSTING"}
)

# SmartFlexDeviceState values in which E.ON is managing the car's charging now:
# the car it is smart charging, which the Automatic vehicle choice follows.
# SMART_CONTROL_CAPABLE isn't one: it says the car can be controlled, not that it is.
SMART_CONTROL_MANAGED_STATES = frozenset({"SMART_CONTROL_IN_PROGRESS", "BOOSTING"})

# Away or unplugged. E.ON has had no plan for a car in this state, so another
# car's plan isn't read while it's in it: one request a poll saved per car
SMART_CONTROL_NOT_AVAILABLE = "SMART_CONTROL_NOT_AVAILABLE"

# SmartFlexDeviceState values meaning E.ON can no longer control the vehicle until
# the user reconnects it (re-authorises it with the car maker) in the E.ON Next app
VEHICLE_LINK_BROKEN_STATES = frozenset({"AUTHENTICATION_FAILED", "LOST_CONNECTION"})

ISSUE_VEHICLE_LINK = "vehicle_link_problem"
ISSUE_TARIFF_ENDING = "tariff_ending"

# Input type: SmartControlInput { deviceId: ID!, action: SmartControlAction! }
# SmartControlAction enum values: SUSPEND | UNSUSPEND
MUTATION_SMART_CONTROL = """
mutation UpdateSmartControl($deviceId: ID!, $action: SmartControlAction!) {
  updateDeviceSmartControl(input: { deviceId: $deviceId, action: $action }) {
    id
  }
}
"""

# Input type: UpdateBoostChargeInput { deviceId: String!, action: UpdateBoostChargeAction! }
# UpdateBoostChargeAction enum values: BOOST | CANCEL
MUTATION_BOOST_CHARGE = """
mutation BoostCharge($deviceId: String!, $action: UpdateBoostChargeAction!) {
  updateBoostCharge(input: { deviceId: $deviceId, action: $action }) {
    __typename
  }
}
"""
