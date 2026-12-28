# Virtual PV for Home Assistant

> **Created by AI:** this integration, including its code, tests and documentation, was written by an AI (Claude, by Anthropic) under human direction. Please check the results before relying on them.

> **Independent community project:** not made, reviewed or supported by Home Assistant or Open-Meteo.

> **Non-commercial use only with the free weather service:** the weather data comes from Open-Meteo, whose free service is limited to non-commercial use, see [Open-Meteo terms](#open-meteo-terms).

**What would my house have imported and exported if a PV system of size X were on the roof, live, minute by minute?**

Virtual PV takes your house's **real grid measurement** and a **modelled PV system**. From those it produces **virtual grid counters**: import and export as if the PV system existed. These counters work in the Energy dashboard. They are also meant as input for [battery_sim](https://github.com/hif2k1/battery_sim), which adds a virtual battery.

**Status:** version 0.8.0, an early version. It works with any number of PV planes per system, entered with simple values or from the datasheets, and supports excluded and added loads, an export limit, the saved grid energy, a history back-fill and diagnostics. How close the values are to reality: see [Accuracy](#accuracy).

## Installation

Needs Home Assistant 2026.10.4 or newer.

**With the Marketplace** (Home Assistant 2026.11 or newer, it replaces HACS):
1. Settings → Marketplace → *Add from link* → paste `https://github.com/WisniewskiP/ha-virtual-pv`, type *Integration*. This needs the Marketplace's GitHub connection.
2. Download **Virtual PV** and restart Home Assistant if it asks you to.

If you copied the folder by hand before, the Marketplace replaces that copy; your systems and settings stay.

**With HACS** (Home Assistant 2026.10):
1. HACS → "⋮" → *Custom repositories* → add `https://github.com/WisniewskiP/ha-virtual-pv` as type *Integration*.
2. Download **Virtual PV** and restart Home Assistant.

**By hand:** copy `custom_components/virtual_pv` into your Home Assistant's `config/custom_components/` and restart.

Then add it, see [Setup](#setup).

## How it works

1. **Weather:** every 15 min, per plane, Open-Meteo's 15-minute `global_tilted_irradiance` (irradiance on the tilted plane) and `temperature_2m`.
   - Open-Meteo does the transposition onto your plane, so no pvlib is needed.
   - Values are averages over the preceding 15 min, so each is placed at the middle of its interval and interpolated linearly.
2. **PV model per plane:**
   ```
   Tcell = Tair + G/800 · 25 K
   P_dc  = kWp · G/1000 · (1 + γ·(Tcell − 25)) · (1 − losses) · calibration
   P_ac  = min(Σ P_dc · η_inv, AC limit)
   ```
   This is a simple plane. A plane [from a datasheet](#from-datasheet) uses the same formula with three differences: `NOCT − 20` instead of 25 K, its own inverter efficiency, and the ageing of the modules:
   ```
   P_dc  = … · (1 − first-year loss − yearly loss · years after the first)
   ```
   - Defaults: losses 14 % (PVGIS default, includes the inverter), γ = −0.37 %/K, calibration 1.0.
   - **Inverter efficiency η_inv** is configurable per system, for the simple planes; the default is **100 %**, because the 14 % already covers the inverter.
     - If your plane losses exclude the inverter, set the inverter's efficiency, e.g. 96 %.
     - The efficiency applies before the AC limit.
   - Efficiencies elsewhere: each plane has its losses and temperature coefficient.
     - The battery's charge/discharge efficiency is set in battery_sim.
3. **House load:** `grid import − grid export + existing PV − excluded loads + added loads` (never below 0).
   - Example: exclude the real wallbox and add the car's charging "as planned" by an optimiser.
   - An existing PV sensor that is `unknown`/`unavailable` counts as 0 W. Balcony inverters go offline at night.
   - Any other source that drops out keeps its last valid value for up to 5 min, then counting pauses.
4. **Virtual grid:** `net = house load − (virtual PV + existing PV if "keep")`.
   - Import = max(net, 0).
   - Export = min(max(−net, 0), export limit).
   - Curtailed = the surplus above the export limit.
   - Export limit: off, a fixed kW value, or a percentage of the total kWp. For example, 60 % for Germany's Solarspitzengesetz without a smart meter.
   - **Export limit and battery:** a real hybrid inverter would charge the battery before curtailing. battery_sim only sees the capped export, so with a tight limit a battery scenario comes out slightly pessimistic. For battery scenarios use "export limit: off"; the cap's effect still shows in the curtailed counter.
5. **Grid energy saved:** `grid import without the virtual PV − virtual grid import`.
   - Both sides use the same house load, so excluded and added loads don't count as a saving.
   - An existing PV system stays in "without the virtual PV", so only the additional saving counts.
   - PV energy that goes to the grid is not included; that is **Virtual grid export**.
6. **Counting:** every 10 s and on every change of a source sensor, by a left Riemann sum with the last valid values.
   - A gap over 5 min, a missing source, or weather data older than 60 min: **no counting** (the counters pause, they don't count wrong values).
   - Gaps are listed in the diagnostics.
   - Counters survive restarts and reloads. If Home Assistant was not shut down properly (crash, power cut, killed container), they continue from the last recorded state, a few seconds old. This needs the counters in the recorder; without it, up to 15 min of counting are lost and the counters step back.

7. **History back-fill** (optional, from a start date): see [History](#history-back-fill).

These are **model values (a nowcast)**, not a measurement at your house.

## Entities

One device per system:

| Entity | Unit | Notes |
|---|---|---|
| PV power | W | modelled AC power of all planes (after efficiency and AC limit) |
| House load power | W | from the source sensors |
| Virtual grid power | W | + import / − export |
| PV energy | kWh, `total_increasing` | Energy dashboard: solar production |
| PV energy daily / weekly / monthly | kWh, `total` with `last_reset` | restart at 0 at local midnight / Monday / the 1st |
| Virtual grid import | kWh, `total_increasing` | battery_sim `import_sensor` |
| Virtual grid export | kWh, `total_increasing` | battery_sim `export_sensor` |
| Curtailed energy | kWh, `total_increasing` | surplus above the export limit |
| Grid energy saved | kWh, `total_increasing` (`total` if the existing PV is replaced) | grid import that the virtual PV avoids |
| Weather data age | min | diagnostic |
| Weather data problem | binary, problem | diagnostic |

One device per plane (linked to its sub-entry):

| Entity | Unit | Notes |
|---|---|---|
| PV power | W | DC, before the inverter |
| PV energy | kWh, `total_increasing` | integral of the plane's PV power |
| PV energy daily / weekly / monthly | kWh, `total` with `last_reset` | as for the system |
| Irradiance | W/m² | diagnostic, disabled by default |

About the energy counters:
- A plane's energy is **DC**, like its PV power. With 100 % inverter efficiency and no clipping at the AC limit, the planes add up to the system's PV energy; otherwise the system's is smaller.
- Planes count whenever the system counts, and pause with it.
- The daily/weekly/monthly counters survive restarts and reloads. If HA was down when a period ended, the new period starts at 0.
- They start at 0 when they are first created, so the first day, week and month are incomplete. For past periods, use a statistics card with the **PV energy** total (change per day/week/month); it includes the back-filled history.
- The plane energy entity ids contain the system's name (`sensor.<system>_<plane>_pv_energy…`), because planes of different systems often share a name.

Actions:
- `virtual_pv.reset_counters` (`config_entry_id`) sets all energy counters of a system (planes and daily/weekly/monthly included) to 0, for a new comparison period.
- `virtual_pv.rebuild_history` / `virtual_pv.clear_history` (`config_entry_id`, `confirm: true`): see [History](#history-back-fill).

Diagnostics download: configuration without the location, the planes, the last weather data, the current values, the totals, the last 50 gaps and the history back-fill state.

## Setup

Settings → Devices & services → Add integration → **Virtual PV**.

The setup has four steps: sources, system, history and the first PV plane. A plane can be entered in two ways: [simple](#simple) or [from the datasheets](#from-datasheet). All fields are explained in [Settings](#settings).

Afterwards:
- **More planes:** the system's "⋮" → *Add PV plane*. Each plane can be reconfigured, also from one way to the other, or deleted.
- **Changing settings:** *Configure* changes everything except the location.
- Either reloads the system; the counters keep their values.
- **Renaming entities** is fine: the counters and the history follow the new entity id. If you rename or remove one of the *source* sensors, a message under Settings → Repairs tells you; choose the sensor again under *Configure*.

### Deleting a system or a plane

- Home Assistant's own delete dialog says nothing about the statistics, and an integration can't add a text there. So **after** deleting, a warning appears under Settings → **Repairs**. Confirm it there to delete the long-term statistics of the deleted system or plane too.
- **This can't be undone.** The history can be calculated again, but the hours recorded live are gone.
- To keep the statistics, choose *Ignore* for that message.
- If you add a system or plane with the same name, it is a new one and its counters start at 0. Old statistics under the same entity ids are then deleted without asking again, because old and new values would mix.
- To change the location, delete the system and add it again.

## Settings

"–" = no default; the field is optional unless marked **required**.

### Step 1: sources

All source sensors are power sensors (W or kW).

| Setting | Default | Meaning |
|---|---|---|
| Name | Virtual PV | name of the system and start of its entity ids |
| Latitude, longitude | your HA home | location for the weather data; can't be changed later, only by [deleting](#deleting-a-system-or-a-plane) the system and adding it again |
| Grid import power | **required** | power drawn from the grid at your meter. A signed sensor (+ import / − export) also works |
| Grid export power | – | only if your meter reports export in a separate sensor |
| Existing PV power | – | production of a PV system you already have, e.g. a balcony system |
| Existing PV in the scenario | Keep | **Keep:** it stays and works alongside the virtual PV. **Replace:** it is removed from the virtual scenario, as if the new system took its place. In both cases its production is part of the house load |
| Excluded loads | – | taken out of the house load, e.g. the wallbox if the virtual scenario should not contain the car |
| Added loads | – | added to the house load, e.g. a planned car charge |

### Step 2: system

| Setting | Default | Meaning |
|---|---|---|
| Inverter AC limit | 10 kW | highest AC power of the inverter, for all planes together. See "rated AC output power" on its datasheet |
| Inverter efficiency | 100 % | for simple planes only; planes from a datasheet have their own. Leave at 100 % if the planes' losses already include the inverter (the default 14 % do) |
| Export limit | Off | **Off**, **fixed kW**, or **percent of the total kWp**. Surplus above it is curtailed |
| Export limit (kW) | – | required for "fixed kW" |
| Export limit (%) | 60 % | used only for "percent" |

### Step 3: history

| Setting | Default | Meaning |
|---|---|---|
| Calculate history from | 1 January of this year | start of the [history](#history-back-fill); empty = no history |
| Grid import, grid export, existing PV, excluded and added loads (history) | the live sensors | other sensors (power or energy) whose statistics go further back |

### Step 4: PV plane

A plane is a group of modules with the same tilt and direction. An east/west roof has two. Choose first how to enter it:

- **Simple:** peak power and one figure for all losses. Enough for a first look.
- **From datasheet:** for modules and an inverter you have already chosen.

Planes of both kinds can be mixed in one system.

#### Simple

| Setting | Default | Meaning |
|---|---|---|
| Plane name | Roof | name of the plane's device |
| Peak power | **required** | in kWp: number of modules × module power (Wp on the datasheet) ÷ 1000, e.g. 20 × 450 Wp = 9 kWp |
| Tilt | 30° | 0 = flat, 90 = vertical; the roof pitch if the modules lie parallel to the roof |
| Azimuth | 180° | direction the modules face, as on a compass: 90 = east, **180 = south**, 270 = west. PVGIS and Open-Meteo count differently (0 = south) |
| System losses | 14 % | everything lost between the module and the meter: cables, inverter, dirt, snow, module mismatch, ageing. 14 % is the PVGIS default |
| Temperature coefficient | −0.37 %/K | change in power per degree above 25 °C cell temperature. On the module's datasheet as "temperature coefficient of Pmax" |
| Calibration factor | 1.0 | multiplies the plane's power to match a better reference, see below |
| Installed from | – | the plane produces from this local day on, in the history and live, e.g. to simulate a later extension. Empty = from the start; a future date works too |

#### From datasheet

| Setting | Default | Meaning |
|---|---|---|
| Plane name, tilt, azimuth, calibration factor, installed from | as above | the same as for a simple plane |
| Module power | **required** | in Wp, "Pmax" at standard test conditions (STC) |
| Number of modules | **required** | modules in this plane |
| Temperature coefficient of Pmax | −0.37 %/K | change in power per degree above 25 °C cell temperature |
| Cell temperature | 45 °C | "NOCT" or, on newer datasheets, "NMOT". A cooler module produces more |
| Power loss in the first year | 1.5 % | from the performance warranty: 98.5 % after the first year = 1.5 %. Counts from the start |
| Power loss per year after that | 0.4 % | from the performance warranty. Needs a date in "Installed from"; without one the modules do not age further |
| Inverter: European efficiency | 97 % | "Euro eta" or weighted efficiency on the inverter's datasheet, not the maximum efficiency. Replaces the system's inverter efficiency for this plane |
| Other losses | 10 % | not on any datasheet: cables, dirt, snow, shading and differences between modules. **Without** the inverter and ageing, which are entered separately |

- **The module's efficiency is not needed.** The Wp value already includes it; efficiency only says how much roof area the modules take.
- The inverter's rated AC power is the "Inverter AC limit" in step 2.
- The four loss defaults together come to about the 14 % of a simple plane.
- Warranty values are guaranteed minimums; real modules usually lose less.
- Whether the modules' voltages and currents fit the inverter is **not** checked.

### Finding the calibration factor

The model leaves out some effects, such as shading and reflection at low sun, so it tends to be too high. The factor corrects for that:

`calibration = reference energy ÷ modelled energy` (same period and location, modelled with factor 1.0)

- **You have a real system there:** use its measured production, over a whole year if possible.
- **You don't:** use the [PVGIS](https://re.jrc.ec.europa.eu/pvg_tools/en/) energy for the same kWp, tilt, azimuth and losses. Compare the same year if you can, because sunshine varies from year to year.
- **No reference:** leave it at 1.0 and expect somewhat high values.

Example: the model gives 1,060 kWh per kWp for a year and PVGIS 1,000 kWh, so the factor is 1,000 ÷ 1,060 = **0.94**.

- The factor belongs to one plane. Don't use a flat or shaded module's factor for a tilted, unshaded roof.
- It also belongs to the irradiance source. The history uses satellite data; take its PV energy for the comparison, not a few live days.

## Information sources

| Information | Source | Used for |
|---|---|---|
| Irradiance on the plane and air temperature, live | [Open-Meteo Forecast API](https://open-meteo.com/en/docs), 15-minute values | PV power now |
| Irradiance on the plane, for the past | [Open-Meteo Satellite Radiation API](https://open-meteo.com/en/docs/satellite-radiation-api), hourly values of EUMETSAT's SARAH-3 (about two days behind); where it has none, the next row's source | history |
| Air temperature, for the past | [Open-Meteo Historical Weather API](https://open-meteo.com/en/docs/historical-weather-api), hourly values from weather reanalysis; the newest hours from the Forecast API | history |
| Grid, existing PV and other loads, live | your Home Assistant sensors | house load, virtual grid |
| The same, for the past | Home Assistant's long-term statistics | history |
| Cell temperature | standard NOCT formula ([explained in pvlib](https://pvlib-python.readthedocs.io/en/stable/reference/generated/pvlib.temperature.ross.html)) with NOCT = 45 °C, or the value from the datasheet: `(45 − 20) / 800` = 25 K per 800 W/m² | PV formula |
| Default losses of 14 % | [PVGIS](https://joint-research-centre.ec.europa.eu/photovoltaic-geographical-information-system-pvgis/getting-started-pvgis/pvgis-user-manual_en) of the European Commission | default value only |

- **The irradiance is not measured at your house.** Live it comes from weather models, in the history from satellite images, so single hours can be clearly off, especially with changing clouds.
- **Sent to Open-Meteo:** the location (rounded to 4 decimals, about 10 m), tilt, azimuth and dates. None of your consumption data.
- **Live values are not recalculated later.** Live PV uses the forecast that was current at that moment. Open-Meteo later replaces those quarter-hours with newer model runs. So a recalculation of a day with changing clouds can differ from the live counters by about ±10 %. Over a week the differences mostly cancel out.
- PVGIS is not queried; it's only the source of the default and a good reference for the calibration.

## Adding a virtual battery

Install [battery_sim](https://github.com/hif2k1/battery_sim) and give it Virtual PV's *virtual grid import* and *virtual grid export* counters. It then stores the PV surplus and gives it back when your house needs it. Cards for it: see [Dashboard examples](#dashboard-examples).

## Dashboard examples

Three examples to copy: PV only, PV with a battery, and a comparison with your real house. Add each card with "Add card" → *Manual*, and replace the entity ids with yours. The examples use a system named "Virtual PV" and a battery named "Virtual battery".

The live flow uses [power-flow-card-plus](https://github.com/flixlix/power-flow-card-plus), which you install from the Marketplace (or HACS). The bar charts use Home Assistant's own statistics graph; it shows the back-filled history too. The pictures show made-up data.

### Example 1: PV only

Needs only Virtual PV's sensors.

![Live flow from PV to house and grid, and bars per day](docs/example-pv-only.png)

```yaml
type: custom:power-flow-card-plus
title: Virtual PV, now
entities:
  grid:
    entity: sensor.virtual_pv_virtual_grid_power   # + import, − export
  solar:
    entity: sensor.virtual_pv_pv_power
    display_zero_state: true
  home:
    entity: sensor.virtual_pv_house_load_power
    override_state: true
```

```yaml
type: statistics-graph
title: Virtual PV per day
chart_type: bar
period: day
days_to_show: 14
stat_types:
  - change
entities:
  - entity: sensor.virtual_pv_pv_energy
    name: PV
  - entity: sensor.virtual_pv_virtual_grid_import
    name: Grid import
  - entity: sensor.virtual_pv_virtual_grid_export
    name: Grid export
```

### Example 2: PV with a battery

Needs a battery in battery_sim, see [Adding a virtual battery](#adding-a-virtual-battery).

![Live flow with a charging battery, and bars per day](docs/example-pv-battery.png)

Virtual PV's grid power is the value *before* the battery. The live flow needs it *after* the battery, so create one helper: Settings → Devices & services → Helpers → *Create helper* → Template → Sensor.

- Name: `Virtual grid power with battery`
- Unit: `W`, device class: Power, state class: Measurement
- Template:

```jinja
{{ (states('sensor.virtual_pv_virtual_grid_power') | float
    + (states('sensor.virtual_battery_current_charging_rate') | float(0)
       - states('sensor.virtual_battery_current_discharging_rate') | float(0)) * 1000) | round(0) }}
```

battery_sim updates its rates a little later than Virtual PV its grid power, so the live flow can be slightly off for a moment. The energy counters are not affected.

```yaml
type: custom:power-flow-card-plus
title: Virtual PV with battery, now
entities:
  grid:
    entity: sensor.virtual_grid_power_with_battery
  solar:
    entity: sensor.virtual_pv_pv_power
    display_zero_state: true
  battery:
    entity:
      consumption: sensor.virtual_battery_current_discharging_rate
      production: sensor.virtual_battery_current_charging_rate
    state_of_charge: sensor.virtual_battery_state_of_charge
  home:
    entity: sensor.virtual_pv_house_load_power
    override_state: true
```

For the energy, take the grid counters from battery_sim. It makes one "simulated" counter for each counter you gave it, and their names contain the name of the original one.

```yaml
type: statistics-graph
title: Virtual PV with battery per day
chart_type: bar
period: day
days_to_show: 14
stat_types:
  - change
entities:
  - entity: sensor.virtual_pv_pv_energy
    name: PV
  - entity: sensor.virtual_battery_simulated_sensor_virtual_pv_virtual_grid_import
    name: Grid import
  - entity: sensor.virtual_battery_simulated_sensor_virtual_pv_virtual_grid_export
    name: Grid export
  - entity: sensor.virtual_battery_battery_energy_in
    name: Battery charge
  - entity: sensor.virtual_battery_battery_energy_out
    name: Battery discharge
```

### Example 3: Comparison

How much would you have bought from the grid in reality, with PV, and with PV and a battery? `sensor.electricity_meter_import` stands for your real meter's import counter in kWh.

![Grid import per month: real, with PV, with PV and battery](docs/example-comparison.png)

```yaml
type: statistics-graph
title: Grid import per month
chart_type: bar
period: month
days_to_show: 365
stat_types:
  - change
entities:
  - entity: sensor.electricity_meter_import
    name: Real
  - entity: sensor.virtual_pv_virtual_grid_import
    name: With PV
  - entity: sensor.virtual_battery_simulated_sensor_virtual_pv_virtual_grid_import
    name: With PV and battery
```

- Leave the battery line out if you have none.
- **Compare only periods that all counters cover completely.** The battery starts on the day you add it, so its first month is incomplete and looks too good.
- **Excluded and added loads** change the virtual house, not your real meter. With them, the first bar is not comparable with the others.
- To compare two sizes, add a second Virtual PV system and put its *virtual grid import* next to the first one.
- For the export, use the same card with the export counters.

## History back-fill

So that the charts and the Energy dashboard show the virtual system from a start date, not only from the day of installation.

- **When:** after setup, as soon as the entities have their first hour of recorded statistics (checked every 20 min). Changing the start date, the history sources, a plane or a system setting rebuilds it automatically; an empty start date removes it.
- **Calculation, hour by hour,** from the start date up to the hour the entities started recording, with the same model as live, on hourly mean values:
  - irradiance: Open-Meteo's **satellite** data (SARAH-3, hourly GTI per plane). Hours without it (about the newest two days, gaps, places outside its area, e.g. America) use the weather archive, and what that does not cover yet the forecast API's past days;
  - temperature: the weather archive, then the forecast API's past days. One archive and one satellite request per plane and year, only for the time your sources have statistics for. The requests are spaced out, so several years take a few minutes;
  - if the satellite service fails, the history stays as it is and is tried again after 20 min, then after longer and longer waits (at most 12 h). Answers already received are kept, so a retry only asks for the rest. The diagnostics show how many hours have satellite irradiance (`satellite_hours`);
  - house load: the hourly **long-term statistics** of the sources. A power sensor gives its hourly mean; an energy sensor (kWh) gives its hourly change. After an outage (HA down), an energy meter's lump is spread evenly over the missing hours;
  - an hour where the grid source or a load has no statistics is a gap (not counted), as live. Existing PV without statistics counts as 0;
  - a counter that you excluded from the recorder gets no history; the log says so.
- **History sources** (options → step "history"): another sensor per role whose statistics reach further back than the live power sensor, e.g. the meter's import and export kWh counters, the balcony inverter's kWh counter, the wallbox's meter. Empty = the live source. If the import history sensor counts import only, also set the export one.
- **Where it goes:** only into the long-term statistics of this integration's **own** entities: PV, virtual import/export, curtailed and saved energy and each plane's total PV energy (as running sums), and PV, house load and virtual grid power (as hourly means). Never into other entities' statistics. The daily/weekly/monthly counters are not back-filled.
- **Planes with a start date** are left out of every hour before it, and their own total has no rows before it. An export limit in % counts only the planes installed by then; the inverter AC limit applies unchanged all the time.
- **Already recorded live hours are never recalculated.** A start date therefore acts on the back-filled hours and on live hours from now on.
- **Updates of the integration** don't recalculate an existing history. It changes when a setting changes or when you rebuild it.
- **No jump:** the counters' live statistics are shifted by the back-filled total (the recorder's "adjust sum"), so the first live hour continues the history. The live counter states themselves stay as they are.
- **Rebuild / clear:** `virtual_pv.rebuild_history` deletes the back-filled hours (only those before the first live hour) and calculates them again; the live statistics are shifted by the difference only. `virtual_pv.clear_history` deletes them and takes their totals off the live statistics. Both need `confirm: true`.
- **Limits:**
  - hourly resolution: import and export within the same hour net out; the live counters see both. On a sunny day with clouds this makes the back-filled import/export a little smaller than live would;
  - the live weather and the history's satellite data are different products: in 2025 and 2026 the forecast model gave about 5 % less than SARAH-3 over the year for a south-facing roof, and single days can be far apart;
  - the battery is not part of Virtual PV, and battery_sim has no history back-fill: a virtual battery starts on the day you add it.

## Accuracy

What was checked so far, all in Germany. Your results may differ.

- **Yearly energy:** for a south-facing, tilted roof and the weather of 2023, the model without calibration was about 6 % above PVGIS with the satellite irradiance, and about 12 % above with the weather archive. That is what the [calibration factor](#finding-the-calibration-factor) is for.
- **Good and bad days:** compared with the measured production of a small flat PV system over 340 days. Its yearly level was adjusted first, so this shows only how well each source follows the weather:

  | Irradiance source | Used for | Mean daily error |
  |---|---|---|
  | Satellite (SARAH-3) | history | 8.3 % |
  | Forecast model | live | 11.5 % |
  | Weather archive | history, where there is no satellite data | 14.2 % |

- **Not checked:** single hours, tilted roofs against a real system, and places outside Germany. Shading, snow and reflection at low sun are not modelled; a flat or shaded module can produce far less than the model says, above all in winter.

## Open-Meteo terms

The data comes from [Open-Meteo](https://open-meteo.com/), free for **non-commercial** use (about 10,000 requests a day), licence CC BY 4.0. This integration makes about 96 requests per plane per day.

- **Attribution:** weather data by [Open-Meteo.com](https://open-meteo.com/) (CC BY 4.0). The history's irradiance contains modified EUMETSAT CM SAF data (SARAH-3), served by Open-Meteo.

## Development

Home Assistant does not run on Windows, so the tests run in a Linux container:

```powershell
docker build -f Dockerfile.test -t virtual-pv-test .
docker run --rm -v "${PWD}:/src" virtual-pv-test
```

132 tests cover the PV model, the setup and options forms (simple and datasheet), counting (dropouts, limits, saved energy, period changes, restarts), the history back-fill, renaming and deleting, weather errors and the diagnostics. They run with Home Assistant 2026.10.4, the version the test package pins.

## Licence

MIT, see [LICENSE](LICENSE).
