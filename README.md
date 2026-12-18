<p align="center">
  <img src="icon.png" alt="E.ON Next Home" width="160"/>
</p>

<h1 align="center">E.ON Next Home</h1>
<h3 align="center">Home Assistant Integration</h3>

<p align="center">
  <a href="https://github.com/hacs/integration"><img src="https://img.shields.io/badge/HACS-Custom-orange.svg" alt="HACS Custom"/></a>
  <a href="https://github.com/callumeveratt/ha-eon-next-home/releases"><img src="https://img.shields.io/github/v/release/callumeveratt/ha-eon-next-home" alt="GitHub Release"/></a>
  <a href="https://github.com/callumeveratt/ha-eon-next-home/blob/master/LICENSE"><img src="https://img.shields.io/github/license/callumeveratt/ha-eon-next-home" alt="License"/></a>
  <img src="https://img.shields.io/badge/HA-2025.11%2B-blue" alt="Home Assistant 2025.11+"/>
</p>

---

> [!WARNING]
> This integration uses the **private E.ON Next / Kraken API**, reverse-engineered from the E.ON Next Home mobile app. It is not officially supported or endorsed by E.ON Next. It may break without warning if E.ON Next updates their app or API.

> [!NOTE]
> E.ON Next's smart charging backend is built on [Octopus Energy's Kraken platform](https://kraken.tech) — the same technology behind Intelligent Octopus Go. This integration covers **EV smart charging**, **smart meter usage and cost** for the Energy dashboard, and **tariff rates**.

---

## Features

### ⚡ Energy dashboard

If you have a smart meter, the integration imports your half-hourly electricity and gas usage, and what E.ON Next charged for it, into Home Assistant's long-term statistics. No extra hardware is needed.

E.ON Next only receives meter readings once a day, so the data is **1–2 days behind**. That's why it's imported as statistics against the half-hour it belongs to, rather than as a live sensor. On first setup it backfills everything back to when your E.ON Next supply started, which can take a minute. If that first import is interrupted, the next run carries on where it stopped. After that it imports each day's readings soon after E.ON publishes them: a day's readings aren't looked for until 12 hours after it ends, then are checked for every 2 hours until they arrive (every 6 hours while a fuel's readings are stale), and it goes quiet until the next day's are due. Each fuel is checked on its own, so while gas is still to come, electricity isn't fetched again, and if E.ON refuses one fuel's readings the other is still imported. Each query only keeps the half-hours that start within it, so one E.ON also sends from either side isn't counted twice where two queries meet (readings from two meters on one property are both counted). Entering a new API key (re-authenticating) carries on from where the import had got to. Each Home Assistant start also runs an import, and every import re-fetches the last 3 days so late or corrected readings are picked up.

To use it, go to **Settings → Dashboards → Energy**:

1. Under **Electricity grid → Add consumption**, choose **E.ON Next Electricity Consumption**. Under cost, pick **Use an entity tracking the total costs** and choose **E.ON Next Electricity Cost**
2. Under **Gas consumption**, choose **E.ON Next Gas Consumption** and **E.ON Next Gas Cost** the same way

Costs are E.ON Next's own half-hourly figures at your tariff's rates, VAT included. They don't include the standing charge. Recent days will be empty until E.ON Next receives the readings.

Statistics aren't entity states, so they can't be shown on most cards or used in automations. For that, the **Previous Day Consumption** and **Previous Day Cost** sensors hold the totals for the latest whole day of readings, in your local time, including the 23 and 25 hour days when the clocks change. They have no state class, so they don't appear as Energy dashboard sources and nothing is counted twice. They keep their last value through a restart until the next import finishes. With more than one property on the account (for example the old and new home after moving), the total covers every property, and a day is only shown once each property has a whole day of readings for it.

### 🔋 Sensors

| Entity | Description | Category |
|--------|-------------|----------|
| Smart Charge Status | Device registration status (`Live` / `Suspended`) | — |
| Smart Charge State | What E.ON's app shows for the car, from Kraken's device state: e.g. `smart_control_capable` (home and plugged in, nothing scheduled yet), `smart_control_in_progress` (smart charging scheduled or running), `smart_control_not_available` (away or unplugged), `lost_connection`. Attribute `suspended` | — |
| Vehicle | Your registered EV name (e.g. Audi Q4 e-tron) | Diagnostic |
| Battery Level | The car's battery level (%) as E.ON last heard it. It isn't live and can be hours old, so check attribute `reading_at` (when it was read). Unknown if E.ON doesn't report it | — |
| Battery Level Read At | When E.ON's battery level reading was taken. Unknown if E.ON doesn't say | Diagnostic |
| Smart Charge Window Start | Start time of the next planned charging window. Attributes `slots` (every planned slot: `start`, `end`, `energy_kwh`, `source`) and `slot_count` | — |
| Smart Charge Window End | End time of the last planned charging window | — |
| Smart Charge Energy | Total kWh planned for the upcoming session | — |
| Smart Charge Planned Cost | What the planned charging will cost (GBP, inc. VAT): smart-charging slots at the off-peak rate, boost and other slots at the rate while they run (weighted by time if the rate changes part-way). Only the car's charge, not the rest of the home. Unknown if a slot can't be priced. Attribute `slots` (each with `rate` and `cost`). Created when you have a car and an electricity tariff with E.ON Next | — |
| Battery Capacity | Vehicle battery size (kWh) | Diagnostic |
| Charger Max Power | Charger rated power (kW) | Diagnostic |
| Last Charging Session | kWh added in the most recent finished charging session (E.ON lists a session once it ends; brief connections that added nothing are skipped). Attributes `start`, `end`, `soc_change`, `soc_final` and `recent_sessions` (the last 10, including any that added nothing). Updated every 30 minutes | — |
| Charged Last 24 Hours | kWh delivered in E.ON's completed charging slots over the last 24 hours. Attribute `slots` (each with `energy_kwh` and `location`: `at_home` / `away`). Updated every 30 minutes. E.ON doesn't say which car a slot was for, so with two cars this covers both | — |

### 📟 Meters

Each fuel gets its own device, **E.ON Next Electricity Meter** and **E.ON Next Gas Meter** (gas only if you have gas with E.ON Next). The device page shows the meter's manufacturer, SMETS version, model code, firmware and serial number, refreshed once a day so a firmware update or meter exchange shows up without a restart.

| Entity | Description | Category |
|--------|-------------|----------|
| Current Rate | Unit rate right now (GBP/kWh, inc. VAT). Attributes list the upcoming time-of-use windows | — |
| Effective Rate | Electricity meter only. The rate the whole home is actually paying now: the same as Current Rate, except during one of E.ON's smart-charging slots, when it's the off-peak rate (see Cheap Rate). Use it to price your usage. Attribute `reason`. Only created on tariffs with a cheaper off-peak rate | — |
| Standing Charge | Daily standing charge (GBP/day, inc. VAT) | — |
| Tariff Ends | When your tariff agreement ends (unknown for a tariff with no end date). Agreements end at midnight, so attribute `last_day` is the last day the tariff covers - the day before. Attributes `tariff` and `renewed` (E.ON already shows the tariff that follows it) too. Six weeks before the end, if nothing follows it yet, a repair appears in Settings → System → Repairs; it clears by itself once E.ON shows your next tariff | — |
| Readings Up To | End of the latest half-hour E.ON Next has a reading for | Diagnostic |
| Readings Stale | On when E.ON Next's latest reading for that fuel is more than 4 days (96 hours) old. Readings normally arrive up to 2 days late, so they can be nearly 3 days old on a normal day. Past 4 days a whole day is overdue, which means E.ON has stopped receiving them (a smart meter or DCC problem) or the import is failing, and the Energy dashboard will soon show a gap. Stays available while imports fail. Attributes `readings_up_to`, `stale_after_hours` and `last_import_succeeded` | Diagnostic |
| Previous Day Consumption | kWh used on the latest whole day E.ON Next has readings for (usually yesterday or the day before, as readings are 1–2 days behind). Attributes `date`, `start`, `end` | — |
| Previous Day Cost | What E.ON Next charged for that day (GBP, inc. VAT, excluding the standing charge). Unknown if any half-hour of the day came without a cost. Attributes as above | — |
| Status | Smart meter status, e.g. `commissioned`. Attributes `smets_version`, `payment_mode` and, on the electricity meter, `network_devices` (everything on the meter's home area network: comms hub, in-home display, consumer access device). Disabled by default | Diagnostic |
| Consumer Access Device | Electricity meter only. On when a consumer access device (CAD) is paired with the meter, the usual way to get live readings since E.ON Next's own data is 1 to 2 days behind. Attributes `manufacturer`, `model`. Disabled by default | Diagnostic |
| Data Frequency | Electricity meter only. How often E.ON Next collects your smart meter data (`half_hourly`, `daily` or `monthly`). Disabled by default | Diagnostic |
| MPAN / MPRN | The meter point number. Disabled by default because it identifies your supply | Diagnostic |

### 💷 Account

Account figures are on the **E.ON Next Energy** device. Earlier versions put the rate, standing charge, readings and off-peak entities there too: on upgrade they move to the meter devices with their entity ids and history unchanged. The new meter devices start with the area and labels of E.ON Next Energy.

| Entity | Description | Category |
|--------|-------------|----------|
| Account Balance | Your balance with E.ON Next in £: positive in credit, negative in debit. The account figures are all updated every 6 hours (every 5 minutes until the first read succeeds) | — |
| Projected Balance | Where E.ON expects your balance to be in a year's time, in £ | — |
| Direct Debit | Your current direct debit in £ (for ordinary account payments, if there's also one for, say, a debt repayment plan); unknown on a variable direct debit, which takes each bill as it comes, or if you pay another way. Attributes `payment_frequency` (`monthly`, `weekly` or `planned`), `payment_every` (e.g. 1 for every month), `payment_day`, `variable_payment`, `payment_holiday` and `suggested_payment` (what E.ON's last payment review suggested) | — |
| Payments Need Review | On when E.ON's own review says your direct debit should change. Attributes `payment` (the current one), `suggested_payment`, `target_balance` and `reviewed_at` | — |
| Tariff Renewal Available | On when E.ON says you can renew your tariff | — |

On time-of-use tariffs such as Next Drive, the current rate changes at the exact start and end of each window, including around the clocks changing. Day/night (Economy 7) tariffs aren't supported for rate sensors yet. Usage and cost import still works on those tariffs.

### 💡 Binary Sensors

| Entity | Description |
|--------|-------------|
| Charger Online | Whether the smart charger has an active connection to E.ON Next's servers |
| Smart Charging Scheduled | Whether dispatch windows are currently planned |
| Smart Charge Slot Active | On only while now is inside one of the planned slots (so gaps between split slots read as off). Switches exactly at each slot boundary. Attributes `current_slot_end`, `next_slot_start` |
| Smart Charge Plan Late | On when E.ON's planned charging finishes after the ready-by time, so the car won't be ready in time (changing the target charge and back usually makes E.ON plan again). The deadline is the first ready-by time after the plan's first slot starts, using that day's time. Off when nothing is planned; unknown if E.ON holds no ready-by times. Attributes `plan_end`, `ready_by` and `minutes_late` |
| Smart Charge No Plan | On when the car is plugged in and below its target but E.ON has planned nothing for 15 minutes (it usually plans within a few), so it won't charge. The target is the one for the next ready-by time, capped at the car's own charge limit, so a car that's already full doesn't count. Unknown if E.ON doesn't report the car's charge or holds no target. Changing the target charge and back (the `replan` action) usually makes E.ON plan. Only a poll made once the 15 minutes are up can turn it on (it asks for one then), so it never acts on data from before E.ON had time to plan. Attributes `state_of_charge` (as E.ON last heard it, with `state_of_charge_at`), `target_charge`, `car_charge_limit` and `waiting_since` |
| Smart Charge Device Active | Whether the Kraken device is registered and live |
| Vehicle Link Problem | On when E.ON reports a problem with its link to the car: one of its alert messages, a lost connection or a failed authorisation with the car maker. Until it's fixed E.ON plans no charging. Attributes `details`, `alerts` (message and time) and `reauthentication_supported`. A repair also appears under Settings → Repairs while it's on |
| Ready For Smart Charging | On when E.ON can smart-charge the car now: home, plugged in and controllable (`smart_control_capable`, `smart_control_in_progress` or `boosting`). Off when the app would show the car as unplugged or unavailable, even before any slot is planned. Unknown if E.ON doesn't report a state |
| Off-Peak | On the electricity meter, on during the tariff's cheapest window (e.g. 00:00–06:00 on Next Drive). Only created on tariffs with a cheaper off-peak rate |
| Cheap Rate | On the electricity meter, on whenever the whole home is on the off-peak rate: in the off-peak window, or while one of E.ON's smart-charging slots is running. On [Next Drive Smart](https://www.eonnext.com/tariffs/next-drive/smart) E.ON bills the whole home at the off-peak rate during its smart-charging slots, day or night; boost charging is billed at the normal rate, so boost slots don't count. Slots only count while E.ON's plan can be read: if the car's updates keep failing (past the short blips the integration rides out), the plan last read may be out of date, so only the off-peak window counts until they work again. Effective Rate follows the same rule. Attribute `reason` (`off_peak`, `smart_charge_slot` or none). Only created on tariffs with a cheaper off-peak rate |

### 🔘 Switches

| Entity | Description |
|--------|-------------|
| Boost Charge | Start or cancel an immediate full-rate charge. Goes to the car E.ON reports as linked at that moment (read just before, not taken from the last poll); with no car linked it does nothing |
| Smart Charging | On while E.ON smart-controls the car (normal). Turn off to suspend smart control, the same as pausing it in the E.ON Next app, e.g. while you're away or want to charge on your own terms. Turn back on to resume. Like Boost Charge, it acts on the car E.ON reports as linked at that moment |

### 🔢 Numbers

| Entity | Description | Range | Category |
|--------|-------------|-------|----------|
| Target Charge | Target state of charge for autopilot charging | 10–100 % (step 5) | Config |

### 🕐 Times

| Entity | Description | Category |
|--------|-------------|----------|
| Ready By | Time the car should be fully charged by | Config |

E.ON keeps the target charge and ready-by time together, so changing one sends the other back as E.ON holds it right now (read fresh, not from the last poll). Every change is then read back from E.ON: if E.ON doesn't keep it, you get an error saying what it shows instead.

### 🚗 Two or more cars

The E.ON Next app can hold more than one car on an account, and E.ON smart-charges whichever one is plugged in. The entities above follow one car: the first E.ON lists. Once the account has two or more cars, every car also gets its own device, **E.ON _make model_** (numbered, in order of E.ON device ID, if two cars share a make and model), with:

| Entity | Description |
|--------|-------------|
| Smart Charge | That car's smart-charge state (e.g. `smart_control_in_progress`). Attributes: whether its smart charging is suspended, its charge limit and battery size, its planned slots and the energy planned |
| Battery Level | That car's state of charge as E.ON last read it (`reading_at` says when) |
| Smart Charge Window Start / End | Start of that car's next planned slot and end of its last one |
| Last Charging Session | Energy added in that car's latest session that added any, with `recent_sessions` |
| Target Charge, Ready By | That car's own preferences. A change takes the same path as the controls above (read fresh, read back, `preferences_changed` fired with that car's `device_id`), but goes to that car |
| Smart Charging, Boost Charge | Suspend or resume smart charging, or start or cancel a boost, for that car only |

The account also gets **Car Charging Now**: the car with an E.ON slot running now, or `none`. It changes as a slot starts or ends, not at the next poll. `managed_by_eon` names the car E.ON is smart-controlling, slot or not.

A car added to the account later gets its device after the next poll, with no reload. Each other car's plan is one extra read per poll, skipped while E.ON reports that car as away or unplugged (`SMART_CONTROL_NOT_AVAILABLE`), when it has no plan. Every control sends that car's own device ID, so a change can never land on the other car, and nothing here switches or suspends a car you didn't change. With one car, none of this is added: the entities above already cover it.

### 🚗 Selects

| Entity | Description | Category |
|--------|-------------|----------|
| Vehicle Choice | Which car the EV entities and actions follow, when E.ON has more than one registered on the account: **Automatic** (the car E.ON is smart charging) or a car you pin | Config |

E.ON can keep more than one car registered for smart charging on one account. On **Automatic**, the default, the integration follows the car E.ON is smart charging: when E.ON starts managing one car's charging (smart charging in progress, or boosting), the EV entities move to that car, and they stay on it after it's unplugged until E.ON takes on another. Automatic sends nothing to E.ON. With one car it simply follows that car.

Choosing a car instead pins it: polling, the Last Charging Session sensor, the Target Charge and Ready By entities, the Boost Charge and Smart Charging switches, and the actions with their `expected_vehicle_id` check all follow that car. The choice is kept across restarts (and re-authentication). E.ON is asked for its cars before the choice is made, so a car it no longer lists can't be chosen, and if E.ON stops listing the chosen car later the integration goes back to Automatic. The `vehicle_ids` attribute gives each car's ID, `following` names the car the entities follow now, and `chosen` is true while a car is pinned.

E.ON plans charging for one car at a time, and on some accounts it won't move to the plugged-in car while another car's smart charging is on. So with more than one car, choosing a car also hands smart charging to it: the integration suspends E.ON smart charging on the other cars, then resumes it on this one, sending only what needs changing. If any step fails, the cars are put back as E.ON had them and the choice isn't made; a car whose state E.ON didn't report is left alone rather than guessed, and the error says if anything couldn't be put back. With a single car, choosing it changes nothing at E.ON. See [Two cars, one charger](#two-cars-one-charger).

### ▶️ Actions

| Action | What it does |
|--------|--------------|
| `eon_next_home.set_charge_preferences` | Sets the target charge (`target_charge`, 10–100% in steps of 5), the ready-by time (`ready_by`, hours and minutes: seconds are dropped) or both in one call, then checks E.ON kept them. A value you leave out stays as E.ON holds it. Returns what E.ON now holds, with the `vehicle_id` of the car it went to |
| `eon_next_home.replan` | Asks E.ON to plan the charging again by moving the target charge 5% and straight back, the same trick that works by hand in the app when E.ON's slots don't line up with the ready-by time. Returns what E.ON holds afterwards, with the `vehicle_id` of the car it went to. Refuses if E.ON holds no charging preferences, rather than creating some. If the target changes in the meantime (set in the E.ON Next app, say), the replan stops with an error and keeps that target: before the nudge, nothing is sent; after it, the old target isn't put back over the new one (unless the new one is the nudged value itself, which can't be told apart from the nudge). Either way the change itself makes E.ON plan again |

To make sure the settings only ever go to a particular car, pass its ID as `expected_vehicle_id` to either action. E.ON is checked just before every write, including both steps of a replan, and if it's linked to another car (or none) the action stops without changing anything. Each car's ID is the `vehicle_id` attribute of the Vehicle sensor while E.ON is linked to that car: with two cars on one account, link each in the E.ON Next app once to note its ID. If E.ON switches car between the two steps of a replan, the first car is left 5% off its target and the action's error says so.

Without it, both actions write to the car E.ON reports as linked at that moment, read just before the write, rather than the one seen at the last poll, and with no car linked they change nothing. A replan sends both steps to the car it first found, with or without `expected_vehicle_id`, so a switch part-way through can never send one car's target to the other. With `wait_for_plan`, the plan waited for is that of the car written to.

Both take an optional `config_entry_id`, only needed if you have more than one E.ON Next account set up. For example, to charge to 100% by 04:00:

```yaml
action: eon_next_home.set_charge_preferences
data:
  target_charge: 100
  ready_by: "04:00"
```

Both also take `wait_for_plan`. With it on, the action waits for E.ON to re-plan: it checks E.ON's planned slots every 30 seconds, for up to 10 minutes, until they change and two checks in a row agree. The response then has a `plan` with `changed`, `settled`, `start` (first slot), `end` (last slot), `energy_kwh` and the `slots`. `changed` is false if E.ON kept the same slots, or didn't re-plan in time; a slot finishing during the wait doesn't count as a change. `settled` is true when the last two plans read agreed (a check that fails is skipped), and false when the wait ran out on a plan read only once (E.ON may still have been part-way through re-planning, so it's worth checking again later). If E.ON's plan couldn't be read before the change (a timeout or rate limit), the change is still made and `changed` is null: the plan from the integration's last poll stands in to tell when E.ON has re-planned, but it may be out of date, so the two aren't compared. If E.ON switches to another car during the wait, the action stops with an error, as the new car's plan can't be compared. For example, to say when the car will charge:

```yaml
- action: eon_next_home.set_charge_preferences
  data:
    target_charge: 80
    ready_by: "07:00"
    wait_for_plan: true
  response_variable: result
- action: notify.mobile_app_phone
  data:
    message: >
      {% if result.plan.start %}Charging {{ result.plan.energy_kwh }} kWh from
      {{ as_timestamp(result.plan.start) | timestamp_custom('%H:%M') }}{% else %}Nothing planned yet{% endif %}
```

### 📣 Events

`eon_next_home_plan_changed` fires whenever a poll finds E.ON's planned charging slots have changed: a slot added, removed or moved. A slot whose kWh alone changes doesn't count, as E.ON recalculates that as the car charges, and nor does a slot finishing, as E.ON drops each slot from the plan once it's over. A plan that is suddenly emptied is only announced once the next poll finds it empty too, as E.ON clears the old slots before adding new ones; so a cleared plan is announced a poll later than other changes. The event data has `start`, `end`, `energy_kwh` and `slots` (as `wait_for_plan` returns them), the same as `previous_start`, `previous_end`, `previous_energy_kwh` and `previous_slots`, and `vehicle`, `device_id` and `config_entry_id`. As with the event below, nothing fires on the first poll or when E.ON switches to another car.

`eon_next_home_preferences_changed` fires whenever the target charge or ready-by time changes. `changed_by` says who changed it:

- `home_assistant`: this integration, once E.ON has confirmed the change
- `outside_home_assistant`: the E.ON Next app, or E.ON itself. E.ON sometimes resets a car to its own defaults (e.g. 80% by 08:00) after syncing with it, which this catches at the next poll, or straight away if it happens to a change Home Assistant has just made

The event data also has `target_charge`, `ready_by`, `same_every_day`, `previous_target_charge`, `previous_ready_by`, `vehicle`, `device_id` and `config_entry_id`. Nothing fires on the first poll after start-up or when E.ON switches to another car. To put your settings back when E.ON changes them:

```yaml
triggers:
  - trigger: event
    event_type: eon_next_home_preferences_changed
    event_data:
      changed_by: outside_home_assistant
actions:
  - action: eon_next_home.set_charge_preferences
    data:
      target_charge: 100
      ready_by: "04:00"
```

---

## Installation

### Via the Marketplace (Recommended)

[![Open this repository in the Marketplace](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=callumeveratt&repository=ha-eon-next-home&category=integration)

Click **Download**, then restart Home Assistant.

Or by hand:

1. Open **Settings → Marketplace** (HACS on Home Assistant before 2026.11)
2. From the **⋮** menu choose **Custom repositories**, and add `https://github.com/callumeveratt/ha-eon-next-home` as an **Integration**
3. Find **E.ON Next Home** and click **Download**
4. Restart Home Assistant

### Manual

1. Download this repository as a ZIP and extract it
2. Copy the `custom_components/eon_next_home/` folder into your HA config directory at `config/custom_components/eon_next_home/`
3. Restart Home Assistant

---

## Setup

1. Go to **Settings → Devices & Services → Add Integration**
2. Search for **E.ON Next Home**
3. Enter your E.ON Next account **API key** (starts with `sk_live_`)
4. Click **Submit** — the integration will authenticate and discover your account. If your login can see more than one account (for example a solar export account), you will be asked to choose one. To switch later, use **Reconfigure** on the integration

> Your API key is stored locally in Home Assistant's config store and is only used to authenticate with the E.ON Next API.

### Getting your API key

In October 2026 E.ON Next moved sign-in to a new verification-code login and stopped accepting email and password from integrations. You now need an account API key (it starts with `sk_live_`). E.ON Next's website and app don't display it, but a short script can get it using the sign-in your browser already has. It only talks to E.ON Next's own API.

An account has **one** live API key, and E.ON only shows it in full **once**, when it's created. If you already use one elsewhere (e.g. Predbat or EnergyDock) and saved it, use that same key.

Use a computer for this, because phone and tablet browsers have no console.

1. Sign in at [eonnext.com/dashboard](https://www.eonnext.com/dashboard)
2. Open the browser console (F12, then the **Console** tab). Chrome and Firefox may ask you to type `allow pasting` before you can paste
3. Open **Show the script** below, copy it with the copy button in the code block's top right corner, paste it into the console and press Enter

<details>
<summary>Show the script</summary>

<!-- Kept identical to scripts/get_api_key.js by tests/test_readme_snippet.py -->
```js
// Get your E.ON Next account API key for the E.ON Next Home integration.
//
// Sign in at https://www.eonnext.com/dashboard on a computer, open the
// browser console (F12, then Console), paste this whole script and press Enter.
//
// It reuses the sign-in your browser already has and only talks to E.ON
// Next's own API. If the account has no key it offers to create one. E.ON
// only shows a key in full once, when it's created, so if one already exists
// it tells you how it starts and offers to replace it.
(async () => {
  const API = "https://api.eonnext-kraken.energy/v1/graphql/";
  // The E.ON Next website's own public sign-in app ID. It's the same for every
  // customer and only tells us where the website saved your sign-in.
  const CLIENT_ID = "OrFeFacHUoXK2afczePYMLCRMXpwRxzW";

  const notExpired = (jwt) => {
    try {
      const b64 = jwt.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
      return JSON.parse(atob(b64)).exp * 1000 > Date.now() + 30000;
    } catch {
      return false;
    }
  };

  // Same order the E.ON Next website uses: its Kraken token, then the Auth0 id token.
  const candidates = [localStorage.getItem("jwtToken")];
  for (const key of Object.keys(localStorage)) {
    if (key.startsWith(`@@auth0spajs@@::${CLIENT_ID}`) && key.endsWith("@@user@@")) {
      try {
        candidates.push(JSON.parse(localStorage.getItem(key)).id_token);
      } catch {}
    }
  }
  const token = candidates.find((t) => t && notExpired(t));
  if (!token) {
    alert("No E.ON Next sign-in found. Sign in at www.eonnext.com/dashboard, reload the page, then run this again.");
    return;
  }

  const graphql = async (query) => {
    const res = await fetch(API, {
      method: "POST",
      headers: { Authorization: token, "Content-Type": "application/json" },
      body: JSON.stringify({ query }),
    });
    const body = await res.json();
    if (body.errors) throw new Error(body.errors.map((e) => e.message).join("; "));
    return body.data;
  };

  const show = async (key) => {
    let copied = false;
    try {
      await navigator.clipboard.writeText(key);
      copied = true;
    } catch {}
    const advice = [
      "Paste it into Home Assistant when E.ON Next Home asks for an API key.",
      "Save it in your password manager now: E.ON won't show it in full again,",
      "and anyone with it can read and change your account.",
    ];
    console.log(
      "\n\nYour E.ON Next API key:\n\n%c" + key + "%c\n\n" + advice.join("\n") + "\n\n",
      "font-size:1.4em;font-weight:bold;font-family:monospace;padding:4px 8px;border:1px solid",
      "",
    );
    prompt(
      (copied ? "Your API key has been copied to the clipboard. " : "Copy your API key from the box below. ") +
        "It's also shown in the console.\n\n" + advice.join(" "),
      key,
    );
  };

  try {
    const { viewer } = await graphql("{ viewer { liveSecretKey } }");
    const current = viewer.liveSecretKey;
    if (current && !current.includes("*")) {
      await show(current);
      return;
    }
    if (current) {
      // E.ON hides all but the start of an existing key, e.g. sk_live_AbCd*****
      const hint = current.replace(/\*+$/, "");
      const answer = prompt(
        `This account already has an API key starting ${hint}\n\n` +
          "E.ON only shows a key in full once, when it's created. If you saved it " +
          "(check your password manager for a key starting like this), press Cancel " +
          "and use that.\n\n" +
          "Otherwise you can replace it. The old key stops working straight away " +
          "everywhere it's used (Home Assistant, Predbat and so on).\n\n" +
          "To replace it, type REPLACE below and press OK. Press Cancel to keep it.",
      );
      if ((answer || "").trim().toUpperCase() !== "REPLACE") {
        console.log("Your existing API key was not changed.");
        return;
      }
    } else if (
      !confirm(
        "This account has no API key yet.\n\n" +
          "Press OK to create one now, or Cancel to stop without changing anything.",
      )
    ) {
      console.log("No API key created.");
      return;
    }
    const data = await graphql("mutation { regenerateSecretKey { key } }");
    await show(data.regenerateSecretKey.key);
  } catch (err) {
    alert(`E.ON Next returned an error: ${err.message}`);
  }
})();
```

</details>

What happens next:

- **No key yet:** you're asked first. Press **OK** to create one, or **Cancel** to stop
- **Key already exists:** E.ON only shows how it starts, e.g. `sk_live_AbCd`, so you can find it in your password manager. If you can't, type `REPLACE` and press **OK** to create a new one. The old key stops working straight away everywhere it's used
- Your new key is shown in a box ready to copy. It's also copied to the clipboard and printed on its own line in the console

Paste the key into Home Assistant, and **save it in your password manager**. E.ON won't show it in full again, and anyone with it can read and change your account. Please read the script before running it, as you should with anything you paste into a browser.

<details>
<summary>Prefer Python? Use scripts/get_api_key.py instead</summary>

1. Sign in at [eonnext.com](https://www.eonnext.com) and open your browser's developer tools (F12) on the **Network** tab
2. Click around your account until a request to `api.eonnext-kraken.energy/v1/graphql/` appears, and copy the value of its **Authorization** request header (it's valid for about an hour)
3. Run the script and paste the header when asked:

   ```bash
   python scripts/get_api_key.py
   ```

4. Copy the `sk_live_…` key it prints into Home Assistant. Add `--regenerate` to replace an existing key

</details>

### Upgrading from 1.1.4 or earlier

After updating, Home Assistant will show a **Re-authenticate** card for E.ON Next Home under **Settings → Devices & Services**. Enter your API key there. Your entities and history are kept, and the old saved email and password are removed.

### Device name

The integration's device is called **E.ON Next**, so its entities are named e.g. "E.ON Next Target Charge" and keep their names if you link E.ON to another car. Installs set up before this change keep the device named after the car, as before, so nothing you have is renamed. You can rename the device yourself in **Settings → Devices & Services** either way.

### Removing an old device

If the integration stops providing a device, for example the gas meter after your account stops taking gas, the device stays with its entities showing as unavailable. To remove it, open the device in **Settings → Devices & Services → E.ON Next Home** and choose **⋮ → Delete**. Only a device none of the integration's current entities use can be deleted, and only while the integration is loaded. Your Energy dashboard history isn't affected.

### Two cars, one charger

E.ON smart charging plans for one car at a time, but it can hold more than one car registered on the account. Usually it moves to the car that's plugged in by itself, within minutes, and with **Vehicle Choice** on **Automatic** the integration's entities follow it, so your automations and dashboards always show the car being charged.

**1. Check E.ON has both cars**

Open **E.ON Next Vehicle Choice** in Home Assistant. If it lists both cars, E.ON has both registered. If it lists only one, add the second car in the E.ON Next app. If the app won't add a second car while one is registered, this setup can't be used yet: removing a car in the app deletes it from E.ON.

**2. Leave Vehicle Choice on Automatic**

Then plug in. Once E.ON is managing the car's charging, the EV entities move to it.

**3. Let E.ON see the car**

E.ON plans for a car once it sees it draw power. If no plan appears a few minutes after you plug in, start charging briefly from the charger's or car's app, then pause it again. If your charger is in Home Assistant you can automate this.

**4. Only if E.ON doesn't move to the plugged-in car**

On some accounts E.ON keeps to the car it was planning for, and the plugged-in car never gets a plan. Then hand smart charging over when a car is plugged in. For each car you need something in Home Assistant that turns on when that car is plugged in: usually a "charging cable connected" or "plugged in" binary sensor from the car's own integration.

[![Open your Home Assistant instance and show the blueprint import dialog with a specific blueprint pre-filled.](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fcallumeveratt%2Fha-eon-next-home%2Fblob%2Fmaster%2Fblueprints%2Fautomation%2Feon_next_home%2Fswitch_to_car_on_charger.yaml)

Import the **switch smart charging to the car on the charger** blueprint, then create an automation from it for each car:

| Input | What to pick |
|-------|--------------|
| Car plugged in | That car's plugged-in binary sensor |
| Car | That car's name exactly as the **Vehicle Choice** list shows it |
| Vehicle Choice | **E.ON Next Vehicle Choice** |

When a car is plugged in, its automation sets **Vehicle Choice** to it, which suspends smart charging on the other car and resumes it on this one. This pins the car: set **Vehicle Choice** back to **Automatic** to stop handing over.

**Things to know**

- This has been tried with a Tesla Model 3 and a Skoda Enyaq sharing an Easee charger, and no other cars or chargers. The hand-over uses E.ON's own pause and resume, which aren't specific to a make, but if your cars behave differently please open an issue saying what you see.
- Only one car can be smart charged at a time.
- With the hand-over automations, the car that isn't chosen charges only if you start it yourself, at your normal rate, and if the plugged-in sensor names the wrong car (for example, a car's cloud data is out of date), E.ON is switched to that car until the sensor corrects itself.
- E.ON keeps the target charge and ready-by time per car, but re-linking a car, or E.ON itself, can reset them to its default of 80% by 08:00.
- The **Charged Last 24 Hours** sensor covers both cars, because E.ON doesn't say which car a slot was for.

### Removing the integration

1. Go to **Settings → Devices & Services** and open **E.ON Next Home**
2. Click the **⋮** menu on the entry and choose **Delete**
3. If you installed through the Marketplace, open **Settings → Marketplace** (HACS on Home Assistant before 2026.11), find **E.ON Next Home**, click **⋮** → **Remove**, then restart Home Assistant. For a manual install, delete `config/custom_components/eon_next_home/` and restart

The imported electricity and gas statistics stay in your history after removal, so past days in the Energy dashboard aren't lost. Remove them from **Settings → Dashboards → Energy** if you no longer want them shown. Your API key keeps working for anything else that uses it.

---

## Requirements

- An E.ON Next account
- For EV features: an EV registered for smart charging, with a compatible smart charger connected to the E.ON Next Home app (e.g. Ohme Home Pro)
- For the Energy dashboard: a smart meter sending half-hourly readings
- Home Assistant **2025.11** or newer (needed for the long-term statistics import)

---

## How it works

- All reads and writes use the **Kraken GraphQL API** (`api.eonnext-kraken.energy`) — the same endpoint E.ON Next's app backend is built on
- EV data is polled on a configurable interval (default **15 minutes**, minimum 2 minutes). Tariffs are refreshed hourly, meter readings as each day's are due (see above) and meter details (make, model, firmware) once a day
- The scan interval can be changed at any time via the **Configure** button on the integration card in **Settings → Devices & Services**
- ⚠️ Setting the interval too low may cause E.ON Next to rate-limit or block your account — 15 minutes is recommended
- **Adaptive polling** (an option on the same screen, off by default) polls every 2 minutes for 15 minutes after the car is plugged in or unplugged, E.ON changes its plan or the target charge or ready-by time is set from Home Assistant, so a new plan or a problem shows quickly. The rest of the time it uses the scan interval
- Setting the **Target Charge** or **Ready By** entities (or the `set_charge_preferences` action) writes back to the API immediately via the `setDevicePreferences` mutation, then reads the preferences back to confirm E.ON kept them
- Authentication exchanges your API key for short-lived Kraken access tokens (≈1 hour), which are renewed automatically
- If E.ON Next rejects the API key (e.g. it was replaced by generating a new one), Home Assistant will prompt you to enter the new key
- All API calls are made over HTTPS

---

## Contributions

Pull requests are welcome. If you find a bug or want to request a feature (e.g. solar or export), please open an [issue](https://github.com/callumeveratt/ha-eon-next-home/issues).

When reporting a bug, attach the integration's diagnostics: **Settings → Devices & services → E.ON Next Home → ⋮ → Download diagnostics**. It holds what the integration last read from E.ON Next (the car's status and charging plan, tariff rates, when each part last updated and any error) with the API key, access token, account number, E.ON's device IDs and the car's name removed.

---

## Disclaimer

This project is not affiliated with, endorsed by, or officially connected to E.ON Next or Octopus Energy. Use at your own risk.
