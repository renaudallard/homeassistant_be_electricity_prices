# Entities, diagnostics, services

This document covers the read-side of the integration: the sensor,
binary_sensor and button entities that surface `coordinator.data` to Home
Assistant, the diagnostics dump a bug reporter downloads, the six services
(`refresh`, `cheapest_window`, `most_expensive_window`, `backfill_statistics`,
`bill_cost`, `energy_rate`),
and the `strings.json` translation catalog that names all of them. Their icons
are in `icons.json`: every entity has one, except the cost and saving sensors,
the monthly peak and the contract end date, which keep their device class's
icon, and so does each service (`tests/test_icons.py`). Everything
here reads the coordinator's `CoordinatorData` dataclass and never computes a
price itself; the arithmetic lives upstream in `pricing.compute_breakdown`. All
`EUR/kWh` figures shown below are illustrative and taken from source comments,
not real tariffs.

Related docs:

- [coordinator.md](coordinator.md) - where `CoordinatorData` and every data-dict key is produced.
- [pricing-model.md](pricing-model.md) - the `PriceBreakdown` (energy / network / taxes / all_in) the entities read.
- [config-flow.md](config-flow.md) - the config keys (`CONF_REGION`, `CONF_SOLAR_REGIME`, ...) that gate which entities are created.
- [data-sources.md](data-sources.md) - the recorder backfill that `backfill_statistics` drives.
- [architecture.md](architecture.md) - big-picture module map.

All entities share one device (`supplier_device_info(coordinator)`,
`coordinator.py`), set `_attr_has_entity_name = True`, and derive their
`unique_id` as `f"{coordinator.entry.entry_id}_{key}"`, so a config entry owns
exactly one device carrying every entity below. Names come from
`strings.json` under `entity.*` and are looked up by each description's
`translation_key` (which equals its `key`).

## Platform registration

`const.py` lists the three entity platforms HA forwards the entry to:

```python
PLATFORMS = ("sensor", "binary_sensor", "button")
```

The button platform holds one diagnostic button, Refresh tariff card
(`button.py`, unique id `{entry_id}_refresh`), as in the gas integration. It
fetches the card again and nothing else (`async_refetch_card`): the month cards
and day-ahead prices the `refresh` action reads again stay with administrators. Any
user allowed to press a button can press it, so a press within
`MIN_FETCH_INTERVAL` (a quarter of an hour) of the last full tick, or of the
last press, is refused with `refresh_pressed_recently`, which says when it can
fetch again. It stays available, since pressing it is how an entry whose card
cannot be read is retried. The platform once held a button that reset the
Flemish monthly peak: any user could press it and lose up to eleven banked
months for good, so that reset is an options-flow step, which only an
administrator can open (see [Monthly peak reset](#monthly-peak-reset)).

Services are registered once per HA process in `async_setup` (not per entry);
see [Services](#services).

## Sensors (`sensor.py`)

### How a sensor is defined

Every sensor is one `BePriceSensor` (`sensor.py`) instance driven by a
frozen `BePriceSensorDescription` (`sensor.py`), which extends HA's
`SensorEntityDescription` with two pure callables and one flag:

```python
@dataclass(frozen=True, kw_only=True)
class BePriceSensorDescription(SensorEntityDescription):
    value_fn: Callable[[CoordinatorData], float | None]
    last_reset_fn: Callable[[CoordinatorData], datetime | None] | None = None
    unavailable_when_none: bool = False
```

`unavailable_when_none` makes a `None` from `value_fn` read as unavailable
rather than unknown; the four band sensors and `ev_home_charging_rate` set it.

`native_value` (`sensor.py`) calls `value_fn(coordinator.data)` and then
rounds to `suggested_display_precision + 2` decimals (or 6 when no precision is
set). The extra two decimals beyond what the UI shows exist to strip
float-representation noise (for example `0.35322099999999995`) that the recorder
would otherwise persist and chart, because `suggested_display_precision` only
affects the displayed string, not the stored `native_value`.

Most descriptions are built by the `_eur_per_kwh(key, value_fn)` helper
(`sensor.py`), which stamps `state_class=MEASUREMENT`,
`native_unit_of_measurement="EUR/kWh"` and `suggested_display_precision=4`.

### Which sensors exist for a given entry

`async_setup_entry` (`sensor.py`) assembles the entity list conditionally:

| Group | Source | Created when |
| --- | --- | --- |
| `SENSORS` (11 core price sensors) | `sensor.py` | always |
| `FEE_SENSORS` (6 fee/cost sensors) | `sensor.py` | always |
| `projected_year_consumption`, `rolling_year_consumption` (2) | `sensor.py` | always |
| `EV_RATE_SENSORS` (1) | `sensor.py` | `CONF_EV_HOME_CHARGING_RATE` is on |
| `BI_HOURLY_SENSORS` (2 band prices) | `sensor.py` | `CONF_METER == METER_BI`, or `METER_DYNAMIC` on a contract whose kind is not in `SMART_METER_CONTRACT_KINDS`, except on Tarif Impact (`DSO_MODE_IMPACT`) for any supplier but the custom one |
| `CAPACITY_SENSORS` (2) | `sensor.py` | `bills_capacity` (`fees.py`): `CONF_REGION == REGION_FLANDERS` and the meter is not an exclusive-night circuit, analog or digital |
| `PROSUMER_SENSORS` (1) | `sensor.py` | `solar_kva > 0`, `CONF_SOLAR_REGIME == SOLAR_REGIME_COMPENSATION` and `CONF_REGION == REGION_WALLONIA` |
| `projected_year_injection`, `rolling_year_injection` (2) | `sensor.py` | `CONF_SOLAR_REGIME` is compensation or injection |
| `INJECTION_SENSORS` (1) | `sensor.py` | `CONF_SOLAR_REGIME == SOLAR_REGIME_INJECTION` |
| `BI_HOURLY_INJECTION_SENSORS` (2 band credits) | `sensor.py` | injection regime on a bi-hourly or dynamic meter, the two meters the engine credits a register pair on |
| `ContractEndDateSensor` (1) | `sensor.py` | `CONF_CONTRACT_END_DATE` is set |
| `PotentialSavingSensor` (1) | `sensor.py` | `CONF_DAILY_COMPARE` is on and `_ranking_candidates` (`flow_contracts.py`) leaves something to rank |
| `BillCheckSensor` (1) | `bill_check.py` | `bill_checked`: an Eneco entry whose `CONF_ENECO_BILL` names a sensor; one picked before a switch to another supplier checks nothing, and neither does a gas meter's bill (the eneco subentry's `energy_type`), kept from a release before the picker refused one |

The capacity gate exists because the Flemish capacity tariff (introduced Jan
2023) is the only region that bills a monthly-peak term; outside Flanders
`_track_monthly_peak` forces the peak to 0 anyway (see [Monthly peak reset](#monthly-peak-reset)). The
gate is `bills_capacity` (`fees.py`), which also leaves out an exclusive-night
circuit: Fluvius bills its quarter-hours with the main meter's, as one monthly
peak, so the main entry carries the charge and the night entry has none. An
analog household is billed one flat amount instead, on the main entry too, so
an analog night meter has no capacity sensors either. The
two solar groups are mutually exclusive by regime: the Walloon compensation
regime ("compteur qui tourne a l'envers") yields a net-cost sensor, the
post-2024 injection tariff yields a per-kWh injection credit sensor.

When a settings change stops creating one of these, the reload removes its
registry row
(`_remove_unprovided_entities`, `__init__.py`) rather than leaving it restored
as unavailable. Its recorded history stays in the recorder. The judgement is
made on what each platform set out to create, which it records in
`coordinator.intended_unique_ids` before adding anything, never on what got
added: Home Assistant logs a platform whose setup raises and carries on, and
removing that platform's rows would lose the user's renames, areas and icons.
If any platform did not record its set, nothing is removed. A row the user
disabled is kept: it is their choice.
Turning the setting back on brings the entity back: Home Assistant keeps a
removed row and restores its entity ID (where nothing took it meanwhile), name,
icon, area and disabled state. The history recorded under the entity ID stays
in the recorder.

### Sensor catalog

`unique_id suffix` is the description `key`; the full unique id is
`{entry_id}_{key}`. `device_class` is blank where none is set. Unit is
`EUR/kWh` unless noted. "Reads" is the `CoordinatorData` field the `value_fn`
pulls (all fields defined at `coordinator_data.py`).

| Name | key / suffix | device_class | state_class | unit | Reads (`CoordinatorData` field) |
| --- | --- | --- | --- | --- | --- |
| Current price | `current_price` | - | MEASUREMENT | EUR/kWh | current slot `PriceBreakdown.all_in` via `_current` |
| Next hour price | `next_hour_price` | - | MEASUREMENT | EUR/kWh | `PriceBreakdown.all_in` at now+1h via `_next_hour` |
| Today average | `today_average` | - | MEASUREMENT | EUR/kWh | mean of today's `all_in` (`_today_avg`) |
| Today minimum | `today_min` | - | MEASUREMENT | EUR/kWh | min of today's `all_in` |
| Today maximum | `today_max` | - | MEASUREMENT | EUR/kWh | max of today's `all_in` |
| Tomorrow average | `tomorrow_average` | - | MEASUREMENT | EUR/kWh | mean of tomorrow's `all_in` |
| Tomorrow minimum | `tomorrow_min` | - | MEASUREMENT | EUR/kWh | min of tomorrow's `all_in` |
| Tomorrow maximum | `tomorrow_max` | - | MEASUREMENT | EUR/kWh | max of tomorrow's `all_in` |
| Energy component | `energy_component` | - | MEASUREMENT | EUR/kWh | current slot `PriceBreakdown.energy` |
| Network component | `network_component` | - | MEASUREMENT | EUR/kWh | current slot `PriceBreakdown.network` |
| Taxes component | `taxes_component` | - | MEASUREMENT | EUR/kWh | current slot `PriceBreakdown.taxes` |
| Fixed fee per year | `fixed_fee_eur_per_year` | - | MEASUREMENT | EUR | `yearly_fixed_fee_eur` |
| Energy fund per month | `energy_fund_eur_per_month` | - | MEASUREMENT | EUR | `energy_fund_eur_per_month` |
| EV home charging rate (CREG) | `ev_home_charging_rate` | - | MEASUREMENT | EUR/kWh | `ev_home_charging_rate_eur_per_kwh`, the SPF's flat-rate ceiling for reimbursing home charging of a company car, for the entry's region this quarter, computed from the CREG's monthly prices (`creg_ev.py`); created only when `CONF_EV_HOME_CHARGING_RATE` is on, and unavailable until the regulator's file has been read. Carries `quarter_start`, `region`, `source` and an unrecorded `history` of every quarter the file covers |
| Current year cost | `current_year_cost` | MONETARY | TOTAL | EUR | `current_year_cost_eur`; after a recorded supplier switch the contracts held earlier in the year are included, listed in `previous_contracts` with their total in `previous_contracts_eur` ([coordinator.md](coordinator.md), section 7.4) |
| Current month cost | `current_month_cost` | MONETARY | TOTAL | EUR | `current_month_cost_eur`, the same bill over the running month |
| Rolling year cost | `projected_year_cost` | - | MEASUREMENT | EUR | `projected_year_cost_eur`, the last 365 days' volume priced at today's tariffs; the key predates the display name and stays for the `unique_id` |
| Projected year consumption | `projected_year_consumption` | - | MEASUREMENT | kWh | `projected_year_consumption_kwh` (`projected_volume.py`); `volume_basis`, `ytd_kwh` and `remaining_kwh` attributes from `volume_projection_diagnostics["consumption"]` |
| Projected year injection | `projected_year_injection` | - | MEASUREMENT | kWh | `projected_year_injection_kwh`, the same for feed-in (created only on the compensation or injection regime) |
| Projected year-end cost | `projected_year_end_cost` | - | MEASUREMENT | EUR | `year_end_cost_eur` (`year_end_cost.py`); `energy_basis`, `volume_basis`, `contract_basis`, `consumption_kwh`, `injection_kwh`, `fees_eur`, `welcome_credit_eur`, the walk's coverage (`days_seen`, `days_priced`, `days_elapsed`, or `hours_seen`, `hours_priced`, `hours_elapsed` on an hourly walk, over the whole year) and, when they apply, `loyalty_discount_eur`, `previous_contracts_eur`, `injection_hours_uncredited` and `injection_days_uncredited` attributes from `year_end_diagnostics` |
| Rolling year consumption | `rolling_year_consumption` | - | MEASUREMENT | kWh | `rolling_year_consumption_kwh` (`projected_volume.py`), the volume `projected_year_cost` prices; `volume_basis` attribute from `rolling_volume_diagnostics["consumption"]` |
| Rolling year injection | `rolling_year_injection` | - | MEASUREMENT | kWh | `rolling_year_injection_kwh`, the same for feed-in (created only on the compensation or injection regime) |
| Capacity cost | `capacity_cost` | - | MEASUREMENT | EUR | `capacity_cost_eur` (Flanders only, not on an exclusive-night circuit, `bills_capacity`; on an analog meter the flat charge on the minimum peak); also `billed_peak_kw` / `months_counted` / `monthly_peaks_kw` / `capacity_rate_eur_per_kw_year` attributes (`capacity_rate_eur_per_kw_year` the DSO's rate the charge is worked out at, before the ceiling, `_capacity_rate`; `monthly_peaks_kw` the months in the mean, keyed by their first day, as measured; `_peak_window`), `months_counted` 0 and `monthly_peaks_kw` empty in fixed capacity mode, which takes no mean, and counting no month before the one an analog meter was replaced in (`_peak_terms`) |
| Monthly peak power | `monthly_peak_kw` | POWER | MEASUREMENT | kW | `monthly_peak_kw`, the running month as measured and NOT floored (Flanders only, not on an exclusive-night circuit; 0 on an analog meter, which measures nothing); 0 in fixed capacity mode, which measures nothing and banks no month, while keeping the months measured before |
| Prosumer cost | `prosumer_cost` | - | MEASUREMENT | EUR | `prosumer_cost_eur` (compensation regime in Wallonia, the one region that bills it; an entry saved with compensation elsewhere before the regime was restricted to Wallonia no longer gets it) |
| Injection price | `injection_price` | - | MEASUREMENT | EUR/kWh | current slot of `injection_hourly`, else `injection_price_eur_per_kwh` (injection regime); also `today`/`tomorrow` arrays whenever the card prices the feed-in |
| Peak price | `price_peak` | - | MEASUREMENT | EUR/kWh | `static_peak_price.all_in`, the contract's CONSTANT all-in day rate rather than the price now (created only on a two-register meter: `CONF_METER == METER_BI`, or `METER_DYNAMIC` on a contract whose kind is not in `SMART_METER_CONTRACT_KINDS`, read through `_contract_kind` with the settlement answer as the meter step reads it, since the engine bills a digital meter's two registers on the same two rates; and not on the Walloon Impact DSO tariff, whose energy leg follows the CWaPE bands whether or not the card prints them, unless the entry is a custom one, which bills one distribution rate without them). A monthly leg (`SpotMonthlyRates`, which is also what a month-indexed variable card becomes once a key is set) is priced at the mean its price table was built on (`static_breakdown(..., month_mean)`, `_static_monthly` in `pricing.py`); it used to have no rate here and sat unavailable. Unavailable where no such constant exists (`unavailable_when_none`; it used to read unknown): a dynamic or time-of-use contract, the Walloon Impact tariff, or a DSO the snapshot does not carry |
| Offpeak price | `price_offpeak` | - | MEASUREMENT | EUR/kWh | `static_offpeak_price.all_in`, the same for the night band |
| Peak injection price | `injection_price_peak` | - | MEASUREMENT | EUR/kWh | `static_injection_peak` (a two-register meter, bi-hourly or digital, on the injection regime, which is where the engine credits the pair per register). Read off the leg the tick credits, so the social tariff's pair at Engie and Luminus, a formula per register, shows the delivery month's rates rather than the printed ones (the index of the period before). A card that prints no register pair, which is every card but Trevion Vast, the Engie and Luminus social tariff cards, Bolt's variable cards on the variable settlement in Flanders and Brussels (`_spp_redistributed`, `providers/_settlement_grid.py`) and the Luminus cards of January to June 2025 (billed now only to a contract signed on one), credits both registers on its one formula or rate, so the sensor falls back to `_current_injection`, the figure `injection_price` shows: the credit of the register counting now, which the Energy dashboard reads per return register. They sat unavailable on those cards before. Unavailable, not unknown, only while no credit is resolved at all (`unavailable_when_none`). The pair is read both rates or neither, so a half-filled card falls back as one with none |
| Offpeak injection price | `injection_price_offpeak` | - | MEASUREMENT | EUR/kWh | `static_injection_offpeak`, the same for the night band, with the same fallback |
| Contract end date | `contract_end_date` | timestamp | - | - | `entry.data[CONF_CONTRACT_END_DATE]` (a config value, not `CoordinatorData`; standalone `ContractEndDateSensor`). The same date is read by `projected_cost._contract_basis` to say how much of the days a projection prices today's contract covers (the 365 days from today for `projected_year_cost`, the rest of the calendar year for `projected_year_end_cost`); it changes no billed rate |
| Potential yearly saving | `potential_saving` | MONETARY | - | EUR | `coordinator.daily_compare` (a `DailyCompare`, not `CoordinatorData`; standalone `PotentialSavingSensor`, created only when `CONF_DAILY_COMPARE` and the entry's ranking has something to rank, `_ranking_candidates` in `flow_contracts.py`, which the ranking itself reads: an entry with no alternative, Engie Empower Flextime in Brussels for one, is skipped every night and the sensor would read unknown for good). `saving` = own minus the cheapest ALTERNATIVE, so a household already on the best card reads negative rather than zero. `available` is forced True: the value comes from the nightly sweep, not the hourly fetch. The ranking is persisted with the rest of the coordinator's state, so a restart keeps the figure rather than reading unknown until the next sweep; it is restored behind the same entry-tuple gate as the snapshot, since a ranking priced against a contract the household has left is worse than none, and only under the settings it was priced on (`DailyCompare.inputs`, the `settings_digest` the sweep read before pricing): a settlement, meter, regime or DSO mode edit keeps the tuple but re-prices both sides or moves the household to another group of candidates. A ranking stored before the digest existed is kept once and stamped with the current one, and one whose rows carry no `ytd_gap` key, not even an empty one, is restored without its year-to-date figures: the version that wrote it billed a year on whatever card and index it had and did not say so. A night on which the recorder does not answer a read of the household or of a row publishes nothing and the last ranking stands, as after a fault, since a busy recorder answers each read with no rows and the year is then priced on the household default; one on which only the year-to-date pass cannot read it publishes the annual figures with no `ytd_eur` on any row, and `ytd_gap: unread` on each (`noting_failed_reads` in `_SweepEngine.fill_ytd_column`, `compare_engine.py`). A night on which the card the contract was signed on cannot be read (`signing_card_not_read`) publishes nothing either while last night's ranking stands, since the own row would be on the month's card; with none that recent it publishes, and `DailyCompare.basis` says so. Rows carry `ytd_eur` where every month of the window could be billed on the candidate's own card and index (`quoted_year`, `compare_year.py`), and otherwise `ytd_gap` with what it lacks: `card`, `index`, or `meters` on every candidate when an earlier contract of the year read other meter sensors or ran on a meter of the other kind on any of its days, analog against digital (`_meters_rewired`, `compare_household.py`), since a candidate replays the window on the entry's sensors and its meter, the day an analog one was replaced included. Each row is priced on the same target side as its annual figure (`_SweepEngine._target_side`): the meter its kind forces, Tarif Impact mode for a Tarif Impact card, and the card resolved per entry, so the two columns cannot answer different questions about one row. The days an index is read off are the coordinator's historical spot cache, with the running month and the month before fetched for the rows indexed on one, and for those billed on the price of each hour where they are all the year still lacks (`_page_month`); a spot-indexed feed-in is credited per hour off that cache and would be dropped whole without it, so such a row prints nothing rather than a solar household's bill with no solar in it, the household's own row included, which is where the column otherwise stopped agreeing with the `current_year_cost` sensor beside it. The pass runs inside `memoise_meter_reads`, so the household's metered kWh is read from the recorder once rather than once per candidate: it depends on the entry and the window, never on the supplier being priced, and `_compute_current_year_cost` re-reads it on every call. Today's live reading is memoised the same way, per meter and day, since it walks every state the meter recorded since midnight; the next run opens a new memo and reads it afresh. The own row is the walk the pass runs first and is judged after it, since it is the sensor's own figure (`billed_gap`, `year_gaps.py`): `ytd_gap` beside it says that a month of it is billed on another month's card (`card`) or at another index than its own (`index`), and with no figure that the sensor's bill is short of a day or more for want of either. That pass used to run only from the options page, and nothing stored what it produced, so the figure lived exactly as long as the page was open; the nightly sweep runs it now. A row whose figure holds no feed-in credit for a household that sells a measured export (`_compare_injection_credit` answered None: a card that prints no feed-in price, as OCTA+'s and Mega's since January 2027 and unlike one that can be paying none (`feed_in_unstated`), or a per-slot spot-indexed credit short of a full year) carries `feed_in_uncredited: true` (`_feed_in_left_out`, `compare_engine.py`), persisted with the row, and the ranking page tags it `NO FEED-IN` with one line under the table saying what that means. A row whose card prices a direct-debit payer differently (`prices_direct_debit`, `providers/_resolve.py`: the card as fetched, since a product flagged for the question prints such a term some months only) while the entry holds no answer, which it does only where its own card asks, is priced as not paying by direct debit and carries `direct_debit_assumed: true` (`_SweepEngine._sweep_one`, `compare_engine.py`), persisted the same way and tagged `NO DIRECT DEBIT`. What a row's card names an index on that the sweep could not resolve is asked by cause (`_index_gaps`, `compare_household.py`, an `IndexGaps`). With a day-ahead source, a row whose card weights its index by a Synergrid profile the installation does not hold (an RLP-indexed month-mean energy leg, or an SPP-indexed feed-in credited on measured export) carries `profile_missing: true`, persisted the same way and tagged `NO PROFILE`; the nightly sweep of such an entry fetches the profiles before it prices (`fetch_quoted_profiles`, `coordinator_profiles.py`), so there it carries the tag only after a failed download. Without one (no ENTSO-E key, keyless setting off) no profile is fetched or needed: a feed-in that settles on a month index, plain or SPP-weighted, is credited at the index the month's card was printed at. That is the household's cause and not any card's, so it is neither a tag nor an attribute: the rows it concerns keep `day_ahead_missing`, persisted with them, and the ranking page says it once under the table (`_no_day_ahead`, `compare_table.py`), naming the household's own contract only when its own row is one of them. The own row asks it of the entry's own source (`_index_gaps(..., own=True)`), the one its credit is read on (`_credit_month_spot_for`), so a key typed on the page leaves the own row alone at that index, and the line then says so of the own contract only. `ranking` is in `_unrecorded_attributes`, which is also what lets it carry a figure per row: the 16 KB cap is applied to what is left after the exclusions |
| Bill check | `bill_check` | - | - | - | `check_bill` (`bill_check.py`, a standalone `BillCheckSensor`, not `CoordinatorData`): the number of lines of the bill the `CONF_ENECO_BILL` sensor publishes whose unit price the entry prices otherwise for the same dates. Each line is mapped by its hidden line type, else its printed French label (`_BY_CODE`, `_BY_LABEL`), and each month of its dates priced on `_effective_snapshot_for_month` (`cohort.py`), the snapshot every archive walk bills a month on, with a month whose own card `month_card` (`snapshot_months.py`) cannot give, the running month's included while the card in hand is not its own (`has_own_card`), left out rather than priced on the current card standing in, and so is a line starting before the entry's last recorded switch (`current_period_start`, `contract_periods.py`). While the card the contract was signed on cannot be read (`signing_unread`, through `signing_card_not_read`, `signing_card.py`) each month is priced on its own card, so the lines that card prices (`_SIGNED`: energy, standing charge, green energy) are left out from the first month the contract bills off it (`_cohort_first_month`), and the Repairs card is neither raised nor taken down until a check that reads it. Rates are taken off VAT by `_vat` and held to the bill within one unit of its last printed digit (`_TOLERANCE`); a line whose months the entry bills at several rates is off only when all of them are past it on one side (`_check_line`). Checked at start, on a change of the bill sensor or of the entry's snapshot, and daily; the `bill_check_off` Repairs card follows the count (`_sync_issue`, `coordinator_issues.py`). `lines` is in `_unrecorded_attributes` |

### Current-slot selection and the nearest-slot guard

`_current_slot_value` (`sensor_values.py`) looks a per-slot table up at
`slot_start(utcnow, resolution)`. On an exact miss it falls back to the
temporally nearest slot but only within one billing slot of "now": `max_gap` is
3600 s on an hourly contract and 900 s on a quarter-hourly one
(`sensor_values.py`). This bound stops a stale spot cache from surfacing
yesterday's last slot as "current"; a fixed 1 h window used to let a
quarter-hourly sensor present an up-to-45-min-stale slot as current. The 1 h
hourly window also absorbs the DST seam.

Two sensors read the clock through it: `_current` (`sensor_values.py`) over
`data.hourly` for the price sensors, and `_current_injection`
(`sensor_values.py`) over `data.injection_hourly` for `injection_price`. Reading
the clock at state time rather than at refresh time is what keeps them on the
slot the user is billed for, since the coordinator's own tick is a plain
60-minute interval anchored on setup (`__init__.py`). `injection_price`
used to publish a scalar resolved at that tick and so lagged the boundary by
however far the tick had drifted, which is what issue #44 reported on Engie
Empower Flextime. A slot the coordinator could not price (a hole in the
day-ahead curve) is covered by the same nearest-slot rule the price sensors
use, so the state shows an adjacent slot's rate; the tick's scalar survives
only as the last resort, for a table with nothing inside the window.

`_next_hour` (`sensor_values.py`) targets `slot_start(now) + 1h`. On a 15-minute
contract that deliberately stays the same quarter one hour later, so the sensor
keeps its "next hour" meaning rather than becoming "next 15 minutes". If that
exact slot is absent the sensor is `None` (no nearest-slot fallback).

The today/tomorrow scalar sensors (`_bucket`, `sensor_values.py`) reduce over every
slot whose local date matches, so on a quarter-hourly contract they operate at
native 15-minute resolution.

The three tomorrow sensors go through `_tomorrow_bucket` (`sensor_values.py`),
which returns `None` unless `_has_tomorrow(data)` holds. Reusing the binary
sensor's own predicate rather than repeating its `snapshot_valid_until` check
makes the invariant exact: a `tomorrow_*` sensor has a value precisely when
`tomorrow_prices_available` is on. They used to skip that check, so on the last
day covered by a monthly card the binary sensor correctly went off while the
three scalars reported the forward-filled extrapolation of a card that no longer
applies, and the two entities contradicted each other for a whole day every
month. Only the tomorrow side is gated; an expired card still describes today
better than nothing, and a snapshot stale enough to matter raises its own repair
issue.

The `tomorrow` arrays on `current_price` and `injection_price` follow the same
validity gate (`_card_covers_tomorrow`, `binary_sensor.py`): on that last day
they are empty rather than drawing the extrapolation as tomorrow's prices
(issue #108). A leg priced per slot on the day-ahead price is the exception
(issue #146): its tomorrow is the curve on the card's own formula, which from
midnight prices today too until the next card is read, so it stays until the
card goes stale (`snapshot_stale`). Each array asks with its own leg's flag:
the price array whether the card is dynamic (`energy_follows_spot`), the
feed-in array whether every slot is credited on the day-ahead formula
(`injection_follows_spot`, `_injection_follows_spot` in `injection.py`), which
leaves out a flat or monthly-indexed credit and any printed per time-of-use
slot, register or Impact band.

### extra_state_attributes

`current_price` always carries extra attributes, `injection_price` carries
`today`/`tomorrow` arrays whenever the card prices the feed-in, and
`ev_home_charging_rate` carries the quarter its state is the rate of plus the
regulator's whole series as `history`, so an automation can settle last
quarter's kWh at last quarter's rate once the state has moved on (`sensor.py`).
The figures that are worked out carry what they were worked out from:
`current_year_cost` the year-to-date walk's breakdown (`ytd_diagnostics`, plus
`previous_contracts` after a recorded switch), `current_month_cost` the same
breakdown over the month (`month_diagnostics`), `capacity_cost` its
`billed_peak_kw`, `months_counted`, `monthly_peaks_kw` and
`capacity_rate_eur_per_kw_year`, `projected_year_cost` and
`projected_year_end_cost` their projection's basis (`projection_diagnostics`,
`year_end_diagnostics`), and `projected_year_consumption`,
`projected_year_injection`, `rolling_year_consumption` and
`rolling_year_injection` their side's volume basis
(`volume_projection_diagnostics`, `rolling_volume_diagnostics`); all but
`capacity_cost` read `{}` while their breakdown is empty. Every other
`BePriceSensor` returns `{}`; `potential_saving` is its own class and carries
the ranking, and `bill_check` the bill's dates and lines (see the catalog).

#### `current_price`

The payload:

| Attribute | Source | Meaning |
| --- | --- | --- |
| `snapshot_publication` | `data.snapshot_publication` | supplier card's publication label |
| `signing_card` | `data.signing_card` | present only when the entry names a cohort month (its tariff card month, else its contract start date): the card the signing cohort resolved to, by its label or else its month (a Bolt card that names its days instead of a month, as March 2026's two fixed cards do, and a Mega card read by the signing day, by those days); the current card's label followed by the month the archive could not serve; or the current card's label followed by the signing card, what is not billed on it and why (a keyless variable cohort: "not re-priced while the month runs: no ENTSO-E key", since its settled months bill the signing formula at the index each closed at, and its standing charge and feed-in formula every month) |
| `snapshot_age_hours` | `round(data.snapshot_age_hours, 2)` | hours since the snapshot was fetched |
| `snapshot_stale` | `data.snapshot_stale` | true past the staleness threshold, never on the final card of a supplier that left or a withdrawn product |
| `last_error` | `data.last_error` | last fetch/parse error string, or empty. A fetch failure always names the exception, so a CDN timeout reads `network error fetching <url>: TimeoutError` |
| `spot_source` | `data.spot_source` | present only once a day-ahead curve has been fetched since Home Assistant started, so never on an entry that fetches none: every source behind the live curve, joined by `+`: `entsoe`, `energy-charts`, `smard`, or a mix such as `entsoe+energy-charts` (a keyless source filled a day ENTSO-E had not published) |
| `energy_index_mtd_eur_per_kwh` | `round(data.energy_index_mtd, 6)` | present only on a contract priced on the month's index (kind `spot_monthly`, not one indexed on its quarter), once the month has a price: the index the energy component is built on so far, the mean of the day-ahead prices from the 1st through today in EUR/kWh, weighted by the load profile where the card names one. A card prints its price on an estimate of that index, so this is what explains the energy component against the card (discussion #161) |
| `attribution` | `ENERGY_CHARTS_ATTRIBUTION` or `SMARD_ATTRIBUTION` | present only while `spot_source` includes a keyless source: the CC BY 4.0 credit its data requires. The energy-charts credit names SMARD as its origin, so it is the one shown when both contributed |
| `cheapest_4h_today` | `_today_ranked(data, 4)[0]` | 4 cheapest today-hours, chronological |
| `most_expensive_4h_today` | `_today_ranked(data, 4)[1]` | 4 dearest today-hours, chronological |
| `today` | `_split_today_tomorrow(data)[0]` | per-hour breakdown rows for today |
| `tomorrow` | `_split_today_tomorrow(data)[1]` | per-hour breakdown rows for tomorrow, empty while the card does not cover tomorrow |

`today` / `tomorrow` rows are `{start, energy, network, taxes, all_in}` (each
rounded to 6 decimals, `pricing.py`). `cheapest_4h_today` /
`most_expensive_4h_today` rows are `{start, price}` (`sensor_values.py`).

Quarter-hourly vs hourly payloads: `today` and `tomorrow` carry the grid the
contract settles on, 96 rows a day on a quarter-hourly one. `cheapest_4h_today`
and `most_expensive_4h_today` stay hourly through `_hourly_view`
(`sensor_values.py`), which averages each hour's four slots into one breakdown --
they are counted in HOURS, and ranking the native slots and taking four would
turn "the cheapest four hours" into the cheapest one.

The curves were hourly too until 0.18.3, on the stated grounds that ~192 rows
would exceed HA's 16 KB per-state-attribute recorder limit. They do exceed it,
but the limit never applied to them: `MAX_STATE_ATTRS_BYTES` is enforced by the
recorder in `db_schema.shared_attrs_bytes_from_event`, which builds
`exclude_attrs` from the entity's `_unrecorded_attributes`, filters the dict
and only THEN measures what is left. Both keys have been in that set all along,
so they were never weighed against the cap. What the cap does still bound is
the recorded remainder, which runs about 6 KB; a test measures both halves so
a future attribute added without excluding it fails loudly rather than costing
every other attribute its history (an over-cap state stores none of them).

`_today_ranked` (`sensor_values.py`) guarantees the cheapest and dearest lists are
disjoint (cheapest take their share first) and breaks price ties on the hour so
the result is deterministic across reloads. Gotcha for automation authors: on a
flat tariff where every hour rounds to the same all-in price the tie-break makes
"cheapest" simply the first N hours and "most expensive" the last N; the source
comment (`sensor_values.py`) says to treat the output as undefined when prices do
not actually vary across the day.

#### `injection_price`

`injection_price` also carries `today` and `tomorrow` arrays of
`{start, injection}` rows (each rounded to 6 decimals), so a battery force-export
automation can rank the day's injection hours ahead of time and a chart can draw
the feed-in (`_split_injection_today_tomorrow`). The coordinator fills
`data.injection_hourly` for every contract on the injection regime whose card
prices the feed-in. It varies across the day on every dynamic contract, both
Cociter variable cards, every Bolt fixed card and a Bolt variable card billed
per quarter-hour (spot-indexed `factor*spot+base`), Engie Empower Flextime (a TOU schedule, each slot credit
re-indexed on the month) and Trevion Groene Energie Vast, or a Bolt variable
card on its variable settlement in Flanders or Brussels, on a bi-hourly or
dynamic meter (a day and a night feed-in price, one per register). A flat,
fixed or monthly-indexed feed-in repeats the one figure the sensor shows, the way
`current_price` repeats a fixed card's price, which is what keeps the README's
injection chart drawing for such a contract too (issue #108; until 0.34.0 those
contracts emitted no array). The sensor returns `{}` only off the injection
regime or on a card that prints no feed-in price. A slot the card cannot price
(a spot formula before the day-ahead publishes, or with no key) has no row
rather than a zero. The rows carry the grid the feed-in settles on, which is
the contract's own, like `current_price`, except on a Bolt fixed card: its
price table is hourly and its feed-in is credited per quarter-hour, so its rows
and the state follow the quarters (`injection_resolution`). `tomorrow` fills
in once the day-ahead publishes (~13:00 CET)
on a spot-indexed contract, and it stays empty on the last day the card covers,
like the price arrays, unless every slot is credited on the day-ahead formula.

Publishing the slots rather than an hourly mean of them also retired an
approximation. A floored feed-in formula is convex, so the mean of four floored
quarter rates is not the rate of their mean, and the hourly row the sensor used
to show was the former while the credit is earned per slot. The year-to-date
replay still averages the floored quarters per hour, because the recorder only
keeps hourly consumption, and a test pins that the replayed hour equals the
mean of exactly the slots the sensor now publishes.

`data.injection_hourly` is also where the sensor's own state comes from
(`_current_injection`). That makes the state the `today` row for
the slot the clock is in, on either grid. The two still differ on a slot with no
row at all, where the nearest-slot guard substitutes a neighbour. What no longer happens is the state sitting
on a slot the clock has already left: it used to replay the coordinator tick's
scalar while the array had moved on (issue #44).

### Unrecorded attributes

`BePriceSensor._unrecorded_attributes` (`sensor.py`) is a class-level
frozenset shared by every key the class produces. It excludes the live display
helpers (`today`, `tomorrow`, `cheapest_4h_today`, `most_expensive_4h_today`),
the diagnostic fields behind `current_year_cost`, every attribute the
projections publish, and `capacity_cost`'s `monthly_peaks_kw`. All of them are re-emitted on each tick and none is
queried as history, so keeping them out of state-attribute storage stops
long-term-database bloat. The one key of the breakdowns left
recorded is `billed_peak_kw`, which the capacity sensor publishes as history: it moves when
a peak does, and once a day on `current_year_cost`, where it is the mean of what
the running contract's days of the year were billed on. `capacity_cost`'s
`months_counted` and `capacity_rate_eur_per_kw_year` are recorded with it, as
neither moves from tick to tick. Add new attribute names here as they are added to
a sensor: the set is the only thing preventing them being recorded, and
`test_the_diagnostic_breakdowns_are_not_recorded` reads the breakdown keys off
the source, so one added to the year-to-date walk or the projection without an
entry here fails the suite, and so does a key written where the scan cannot
read it, through a variable, `dict()` or a computed name.

### `projected_year_cost`: why no device class

`projected_year_cost` deliberately carries no `device_class` and
`state_class=MEASUREMENT`, the same call `capacity_cost` makes. `MONETARY`
admits only `TOTAL` (`DEVICE_CLASS_STATE_CLASSES[MONETARY] == {TOTAL}`), and
`TOTAL` compiles a cumulative `sum` from state deltas. The projection is
revised both up and down as the year runs and as history accumulates, so that
sum would record the drift of the estimate rather than money. The trade is that
the Energy dashboard will not auto-suggest the entity in its Cost picker, which
is the correct outcome for a figure that is explicitly not a forecast.

`projected_year_consumption` and `projected_year_injection` make the same call
for the same reason: `ENERGY` admits only `TOTAL` and `TOTAL_INCREASING`
(`DEVICE_CLASS_STATE_CLASSES[ENERGY]`), and a projection revised both ways is
neither. So do `rolling_year_consumption` and `rolling_year_injection`: a
365-day window sum falls whenever the day leaving it outweighs the day
entering it.

### `projected_year_consumption` and `projected_year_injection`

What the calendar year will have metered by 31 December (`projected_volume.py`).
The closed days since 1 January are read as measured, scaled across a few
missing buckets (the `MEASURED_YEAR_GAP_DAYS` allowance, pro rata to the
window), and today onwards is last year's same calendar days, scaled to this
year's day count, so 29 February reads the 28th. Today is part of the rest, so
the figure moves once a day rather than with the live reading. The rest is
never a day count applied to a yearly total: on Synergrid's 2026 residential
profile the last 97 days carry 30% of the load against 27% of the calendar.

When the recorder does not cover last year's days, an entry already holding
this year's Synergrid profile (the RLP for consumption, the SPP for injection)
extrapolates this year's days on it, from `MEASURED_MIN_DAYS` of them. The
profile is never fetched for this. Otherwise the value is unknown and
`volume_basis` names what is missing.

Its `key` is permanent from first release: `unique_id` is
`f"{entry.entry_id}_{description.key}"`, so renaming it later orphans the
entity, drops its recorded history and breaks dashboard references.

### `projected_year_end_cost`

What the calendar year's bill will stand at on 31 December
(`year_end_cost.py`). It is `_compute_current_year_cost` with `window_end` on
31 December, run inside `reading_year_ahead` (`energy_meters.py`): the
recorder read (`_recorder_deltas`) serves the days from today onwards off last
year's same days, each slot at its local wall time on the day it lands on
(29 February reads the 28th, and a repeated autumn hour is summed), and
`_effective_snapshot_for_month` (`cohort.py`) bills every month after the
running one on the card the live price is built from, fetching nothing. One
walk of the whole year rather than the running bill plus a remainder, because
under compensation the year nets once per register and floors once: a floored
year to date plus the rest would bill the winter on top of a forfeited summer
surplus. Every rule of the walk (register pairs, silent sides, fees prorated
to 31 December, the welcome credit) applies to the rest of the year unchanged,
and on a year with no autumn clock change ahead the result is exactly the walk
over a recorder already holding those days.

A month-indexed energy leg holds the running month's index to 31 December, set
as the leg's `index_realised`, the way the rolling year cost holds a variable
card's printed rate; Luminus ComfyFlex holds the running quarter's to date, as a
Bolt variable card does for a month its own indices cannot be taken for
(`month_registers.py`), and `energy_basis` names the quarter. Unknown (`energy_basis` says why) on a dynamic contract,
on a feed-in credit that follows the spot price per slot on the injection
regime, while the running month has no index yet, and while the feed-in credit
has no rate yet (a month-indexed credit printing no figure, before the month's
index is out, which the live `injection_price` has none of either); unknown
(`volume_basis`) when the recorder does not cover last year's remaining days
on a side the bill reads, or no consumption meter is wired. Covered is judged
as the projected volumes judge it (`_same_days_last_year`, `projected_volume.py`),
a gap the reading of a January day closes shared out from it
(`reading_span`, `meter_outages.py`), and the per-day walk reads last
year's days shared out the same way (`_recorder_deltas`). The hourly walks read
last year's hours as recorded, so after one the days must be covered read
alone, neither before nor after them (`_uncovered`, `year_end_cost.py`): the
first reading inside them, which closes a gap they begin in, is dropped as
carrying what came before, and the one that closes a gap they end in lies
after them, so the energy of either gap would be left out of the hours read. An entry billing
from its contract start covers that window, as `current_year_cost` does, and
earlier contracts after a recorded switch are added as priced for
`current_year_cost`, the figure unknown while they are still being priced.

The walk covers the whole year, hour by hour on an hourly-billed contract, so
the tick (`coordinator_costs.py`) reuses the last result while every input it
reads holds: the day, once more from 01:00 when yesterday's last hour has
compiled, the card and the month cards held, this month's index, the day-ahead
and profiles held, the billed peak, the window and the earlier contracts.

### `rolling_year_consumption` and `rolling_year_injection`

What the meter recorded over the last 365 days, today's live reading included
(`_compute_rolling_year_kwh` in `projected_volume.py`). The window, the reader
(`_measured_kwh`) and the scaling across up to `MEASURED_YEAR_GAP_DAYS`
missing days are those of the volume `projected_year_cost` prices, so on a
measured year the two agree to the kWh. Short of that coverage the sensor is
unknown, where the cost falls back on the typed yearly volume or the household
default: neither is a meter reading. `volume_basis` gives the days measured,
or what is missing.

An outage is measured once (`meter_outages.py`). Home Assistant resumes a
`total_increasing` sensor's sum from the last five-minute row it compiled, so
the first day back holds the energy of the days without rows as well as its
own, and scaled across those days that energy counted twice. `_measured_kwh`
shares the first day back out evenly over them and itself (`_daily_kwh` in
`meter_daily.py`), for each sensor before a pair is matched. The share is
counted from the day on record before the outage, so such a meter is read
from 31 days ahead of the window (`LEAD_DAYS`) and only the window's days
are kept: a window that begins on the outage's first day without a row used
to find the first day back with nothing before it, holding the days ahead of
the window too, and counted it whole and scaled on top. Only what the read
drops of the window is logged, under the window's days: a first bucket from
the window's first day on, and a restart inside it
(`reading_for_window`, `meter_outages.py`). What the meter's
last day used after it went away sits in those shares, since that day's own
row stops there. An outage longer
than `purge_keep_days` has lost its last row: the sum starts over, the first
day back's negative change is dropped (`_read_deltas` notes the day, unless it
is float rounding within `SUM_NOISE_KWH` of zero, a measured zero), and its
days stay missing and are scaled across as before. So do the days before a
first row dropped for carrying what came before the read, which is noted the
same way. A day noted that way had a row all the same, so an outage after it
is shared out from it: a read ahead's first reading is one, and with readings
a month apart it is the only day on record before the window, so the next
reading used to keep the whole month as one day. A statistic's first row,
whose change Home Assistant counts from zero, is dropped and noted the same
way when it is negative, without a warning: a history imported as deltas is
worked back from a later row and starts below zero there, and read by the day
the history's first day goes with it, since what that day used is not known.
So is a positive one whose `state` equals its `sum` (`_read_deltas`,
`energy_meters.py`, which reads `state` with the change for this alone): a
history imported with the meter's reading as its sum, whose first row is the
whole register. The first row Home Assistant compiles holds the use since the
first reading it saw, its state the reading, and is kept, unless the sensor
counts from zero, a Riemann integration sensor or a utility meter, whose first
hour or day with any use goes with it, the first one back after an outage
included while it still read zero. Another meter is read as
recorded, as a `total` starting a new cycle or an imported statistic, and so
is today, a live reading. The bills read the days as recorded, except the
days the projected year-end cost reads off last year by the day, which are
shared out the same way. The volume of last year's remaining days is also
shared out over a gap the window ends in, from the day back up to
`LEAD_DAYS` after it.

`projected_year_cost` is shown as *Rolling year cost* for the same reason:
its volume is this rolling year, not the calendar year the `projected_year_*`
kWh sensors and `current_year_cost` cover. Only the display name changed; the
key stays for the `unique_id`.

### `current_year_cost`: state class and last_reset

`current_year_cost` (`sensor.py`) is the only sensor with a non-trivial
statistics setup, documented in its source comment:

- `device_class=MONETARY` so HA's Energy dashboard auto-suggests it in the
  "Cost" picker.
- `state_class=TOTAL` (not `TOTAL_INCREASING`): under the compensation regime a
  heavy-injection day can lower the running total day-over-day, which
  `TOTAL_INCREASING` forbids.
- `last_reset` (`sensor.py`) is pinned via `last_reset_fn` to local midnight
  of the first day the year bills, `ytd_window_reset` (`coordinator_data.py`):
  1 January, or the contract start date during the contract's first calendar
  year on an entry that bills from it, kept by a recorded switch that unticks
  the box (`ytd_billed_from`, the start of the latest earlier contract that
  billed from it). Long-term
  statistics bucket each calendar year separately.

Missing meter inputs collapse to the fees-only floor rather than to
`unknown`. The value is `unknown` in three cases. The first is the minutes after
setup when no figure from before it applies: setup reads no meter and publishes
the figures the last refresh that read them published (issue #107), so a new
entry, a year that turned over while Home Assistant was down (a month, for
`current_month_cost`) or a setting edited since reads unknown until the
background refresh that reads the meters lands. The second is an entry with a
recorded supplier switch whose earlier contracts have not all been priced,
since a year missing a
whole contract would reach the recorder as a large negative change and then the
same positive one. That is usually the minutes after the switch is recorded,
until the background pricing lands. A pricing that could not price one of the
contracts is tried again at the next hourly tick, not sooner (the pricing asks
for a refresh when it lands, and that refresh would otherwise ask for it again
within seconds), so a contract that can never be priced, a supplier the
registry no longer knows or a card that does not cover the DSO, keeps the year
unknown and logs a warning naming it each hour. A contract priced on its last
card from before its days, or on the entry's current card, because no archive
kept one of those days is settled for the day;
only one priced so because a read failed just now is asked again the next
hour, as is one whose signing card could not be read just now, each month
billed on its own card meanwhile, or on the signing month's last one where only
the card of the day signed could not be read. `last_reset` stays where the year began
billing across a switch, and across removing one, so the year remains one
statistics cycle. The third is a recorder that does not answer: the last costs
published stand in while they cover the window, so a year (a month) that began
since reads unknown until a read is answered, and without the recorder no cost
is published at all.

### `current_month_cost`: the same bill over a shorter window

`current_month_cost` is `current_year_cost` accumulated from the 1st instead of
from 1 January, which is the period a household budgets in and the one an
invoice covers. It carries the same `MONETARY` / `TOTAL` pair and for the same
reasons, with `last_reset` on the 1st via `month_window_reset`, or on the day
the year began billing in that month.

It is a SECOND pass of `_compute_current_year_cost` with
`window_start_override`, not a slice of the first. The engine walks a window by
the hour or by the day, each with a fees floor to fall back to, and a month
total threaded through them all is the shape that drifts; a month is also an
eighth of a mid-year window, and the month cards and spots the first pass
resolved are cached, so the second costs one short recorder read and the
pricing loop over about thirty days.

`window_start` is now a REQUIRED keyword on every accumulator the engine calls
(`_walk_ytd_months`, the three fee walks, the two per-hour helpers) rather than
each deriving it from the entry. That is deliberate: a defaulted override
reaching the energy walk and not the fee walk is exactly how these legs have
drifted apart before, and a required argument makes every call site state which
window it is accumulating over.

One consequence worth knowing: under the **compensation regime** the month is
netted as its own window, per register and clamped at zero, so twelve monthly
figures do not add up to `current_year_cost` on such an entry. The annual
netting is what the supplier actually settles, so the yearly sensor stays the
authority and the monthly one answers "what did this month cost, on its own".
On every other regime they do add up as long as nothing the year prices again
on every tick has moved: the year bills each closed month's Flemish capacity
charge of the last eleven on the mean at that month's end
(`_billed_peaks_by_month`), a month its window holds and the history never
banked counted at today's mean, but an older month whose twelve peaks are
not all held on today's mean
(`_ytd_capacity`); it reads a volume tier off today's yearly
volume, and prices a month no card was kept for on the card in hand.

The second pass fills a breakdown of its own, which the sensor publishes
(`CoordinatorData.month_diagnostics`) under the keys `current_year_cost` uses,
with `_ytd` in a key published as `_mtd`, and the recorder leaves them out of
history on both sensors. Two keys are set after the pass:
`welcome_credit_eur` is the credit the published figure carries, the year's
less the year's before the month off the compensation regime, not the one the
month's own window capped, and `previous_contracts_eur` is the earlier
contracts' share of the month (`previous_costs`). A loyalty discount that took
something off is `loyalty_discount_eur`, each day's share of that day's energy
cost, so the months' add up to the year's where the rest of the bill does.

Off the compensation regime, the welcome credit is the one part of the month
not priced on the month's own window. Capped on what the month charged, a month
whose charges fell under its share took less than the year does over the same
days, and a percentage credit was valued on the month's own energy rate, so the
months and the year parted by up to about a euro. The month takes the year's
credit to date less the year's to the day before the month instead
(`month_bill` and `credit_before_month`, `month_credit.py`), and so does the
share of a contract left in the month (`price_previous_periods`,
`contract_periods.py`), whose year is the days it was held. Those earlier days
are not walked again: the year's walk and the month's both leave sums over their own
days, so the year's figures less the month's are the earlier days', and the
credit is priced on them (`window_welcome_credit`, `ytd_cost.py`), on the first
contract year's volume the year's walk read (`first_year_volume`). A lump paid
in those days is the year's own. A third walk over them cost about a year's
walk on every tick. Under compensation the month keeps the credit of its own
netted window: a per-kWh credit is valued on the window's net share, which a
summer of export pulls down, so the year's share of it came out negative in
July and August.

### `monthly_peak_kw`: why MEASUREMENT

`monthly_peak_kw` (`sensor.py`) must use `state_class=MEASUREMENT` because
that is the only class HA accepts under the `POWER` device class
(`DEVICE_CLASS_STATE_CLASSES[POWER] == {MEASUREMENT}`); `TOTAL` would log a
"state class is impossible" warning on setup. The statistics graph defaults to
mean aggregation, so the source comment directs users to the developer-tools
statistics view's per-hour MAX to read the true running monthly peak.

## Binary sensor (`binary_sensor.py`)

One binary sensor per entry: `TomorrowPricesAvailable`
(`binary_sensor.py`), key `tomorrow_prices_available`, unique id
`{entry_id}_tomorrow_prices_available`.

Its truth value is `_has_tomorrow(data)` (`binary_sensor.py`), which is ON
only when both gates hold:

1. The price table contains at least one slot whose local date is tomorrow
   (`any(as_local(h).date() == tomorrow for h in data.hourly)`). For dynamic
   contracts this happens only after ENTSO-E publishes the next-day curve; for
   fixed / variable / TOU contracts the coordinator forward-fills 48 hours so
   this is already true. Those 48 hours are anchored at the local midnight of
   the tick that built them, so from midnight until the rebuild re-anchors the
   table on the new day (see coordinator.md 5.1.1) they hold yesterday and
   today. Read off the clock, the gate failed in that gap every night, and
   the `tomorrow_*` scalar sensors with it, so a forward-filled table built the
   day before answers for the tomorrow it was built for until the rebuild
   (`_tomorrow_date`). A table on the day-ahead curve is read off the clock:
   the new tomorrow's curve is not out before midday, and the rebuild finds
   none either. Only the gate and the scalars are held: the `today` and
   `tomorrow` arrays on `current_price` and `injection_price` split the table
   by the clock, so in that gap `tomorrow` is empty for the seconds until the
   rebuild, rather than listing today's slots under tomorrow.
2. The card still covers tomorrow (`_card_covers_tomorrow`): its validity end,
   or when it states none the end of the month its title names
   (`card_valid_until`, `providers/_validity.py`), is not before tomorrow.
   A withdrawn product's last card always does (`card_is_final`): no other
   will come, and every day from here is priced off it. So does a dynamic
   card (`energy_follows_spot`) past its end, until it goes stale (7 days past
   its end or since it was last refreshed, `snapshot_stale`).

```python
if not data.hourly or not _card_covers_tomorrow(data, data.energy_follows_spot):
    return False
tomorrow = _tomorrow_date(data)
return any(dt_util.as_local(h).date() == tomorrow for h in data.hourly)
```

Gate 2 is the historical fix for monthly variable cards (Eneco, Mega, ...): at
month-end the previously extrapolated "tomorrow" hours are no longer billable
because the supplier has not yet published the new month's rates, so the sensor
must not claim they are available. A dynamic card is the exception: its
tomorrow is the day-ahead curve on the card's own formula, which the card in
hand prices today on from midnight until the next one is read, so gate 2 lets
it through until the card goes stale (issue #146). A card with no parseable
validity end (`valid_until is None`) is dated by its title: Bolt and
TotalEnergies print only "Septembre 2026", and skipping the gate for them left
a September card advertising October's prices. The title counts when it names
the month in words or as `MM/YYYY`; an ISO `YYYY-MM` label does not, because
Ecopower's names the month its index settled rather than the month the card is
used in. Only a card dated by neither skips gate 2, and the price table alone
decides.

## Monthly peak reset

No button resets it. The reset that drops the Flemish monthly peak is
the options menu's `reset_monthly_peak` step (`async_step_reset_monthly_peak`,
`config_flow.py`), offered only where `bills_capacity` (`fees.py`) holds, a
Flemish entry that is not an exclusive-night circuit: elsewhere no capacity
charge is billed on the entry and `_track_monthly_peak` forces `_peak_kw` to 0
every tick, so a reset would do nothing. The step names how many months are
banked and clears nothing until it is submitted; then it calls
`reset_monthly_peak` (`coordinator_peak.py`), which drops the persisted
monthly peak so the next coordinator tick rebuilds it from the live peak
source, and the months banked in `_peak_history` with it, so the twelve-month
mean `capacity_cost` is billed on starts over from the running month. This is
the manual escape hatch for a spurious peak spike, which would otherwise
inflate `capacity_cost` for the rest of the month and, once banked, drag the
mean for a year.

It was a diagnostic button until the options flow took it over: Home
Assistant lets any user who is not read-only press a button, and one press
lost up to eleven banked months. `_remove_peak_reset_button` (`__init__.py`)
drops that button's registry row, `{entry_id}_reset_monthly_peak`, at every
setup, disabled or not, so no unavailable entity is left behind.

## Past monthly peaks

An entry averages only the months it banked itself, so for its first year
`capacity_cost` takes fewer months than Fluvius bills on (#222). The options
menu's `load_monthly_peaks` step (`async_step_load_monthly_peaks`,
`config_flow.py`) fills those months from the recorder's long-term statistics,
and is offered only where the peak sensor is the dsmr integration's
`maximum_demand_current_month` entity, matched on the registry's
`translation_key` (`reads_dsmr_monthly_peak`, `peak_statistics.py`), on a
Flemish entry billed the charge in sensor mode, not on an analog meter. That
sensor only rises within a month, so the last hourly maximum of a month is
the meter's quarter-hour peak for it; an instantaneous power sensor gives a
spike there, which overstates the peak, so it is not offered.

`recorded_peaks` (`coordinator_peak.py`) reads the hourly maxima in kW of the
47 closed months `_peak_history` keeps, none before the month the analog meter
was replaced in, through `recorded_monthly_peaks` (`peak_statistics.py`), and
keeps the months with no banked peak. Each month takes its last hour, not its
highest: the recorder starts each period on the last state it holds and,
after an unclean stop, fills the periods Home Assistant was down for (up to
its `keep_days`) from the state before the outage, so after a power cut over
the 1st every hour until the meter's next reading holds the month before's
maximum. The first hour is left out for the same reason, and a month whose
every hour holds the last maximum read before it, in the latest earlier month
with any hour, is left out as never measured, since the meter resets each
month. The step lists the
months and banks nothing until it is submitted; `bank_recorded_peaks` then
adds those still unbanked and kept, never replacing a month the entry measured,
saves and asks for a reprice.

The `import_monthly_peaks` step (#246) fills the same months from the CSV file
Mijn Fluvius exports, and is offered whatever integration the peak sensor is
from. `parse_peak_export` (`peak_export.py`) takes the one layout known, and
refuses the whole file where the columns or a line's cells are not those, a row is
of another register than `Piekvermogen`, a value is not a kW figure with a
decimal comma, a month has two peaks or the rows name more than one EAN. A row
marked `Geen piekvermogen`, at zero, or not running from the 1st to the next 1st
gives its month no peak, and the form names it. Here
`bank_recorded_peaks` is called with `replace`: Fluvius bills on its own figure,
and a month the entry measured only in part reads too low, so the file's wins
where the two differ at three decimals.

## Services

Registered once in `async_setup` (`__init__.py`), so they exist even before
any entry finishes loading. Names and field descriptions are declared in
`services.yaml` and localized under `services.*` in `strings.json`.

| Service | Handler | Response mode | Targets an entry? |
| --- | --- | --- | --- |
| `refresh` | `_async_refresh_service` (`services.py`) | none | optional `entry_id`, every loaded entry without it |
| `cheapest_window` | `_async_cheapest_window_service` (`services.py`) | `ONLY` | optional `entry_id` |
| `most_expensive_window` | `_async_most_expensive_window_service` (`services.py`) | `ONLY` | optional `entry_id` |
| `backfill_statistics` | `_async_backfill_service` (`services.py`) | `OPTIONAL` | optional `entry_id` |
| `bill_cost` | `_async_bill_cost_service` (`services.py`) | `ONLY` | required `entry_id` |
| `energy_rate` | `_async_energy_rate_service` (`services.py`) | `ONLY` | required `entry_id` |

### `refresh`

Two optional fields, `entry_id` and `clear_history` (boolean, default false).
Iterates `async_loaded_entries(DOMAIN)`, or only the entry `entry_id` names
(`_target_entries`, which refuses an id no loaded entry has with the
translated `no_loaded_entry_with_id` error), and calls
`coordinator.async_force_refresh(clear_history=...)` on each, skipping any
entry whose `runtime_data` is still absent mid-reload
(`services.py`). It fetches the supplier's card, the month cards of the
present contract and the ENTSO-E prices of today and tomorrow
again, clearing a transient fetch error without waiting for the next hourly
tick. The card held, and each month's (`recall_monthly_rows`,
`snapshot_store.py`), stays until the new one is read. The cache of past spot
prices the
year-to-date walk replays is kept: only `clear_history` drops it
(`_historical_spots`, `_historical_spot_quarters`, `_complete_spot_days`,
`_spot_day_retry_at` and `_quarter_grid_days`, `coordinator.py`), since
refilling it re-fetches every day of the year-to-date window.

It is registered with `async_register_admin_service`, as `backfill_statistics`
is, so a user who is not an administrator is refused and an automation, which
has no user, is not. Every call drops the failure backoff and fetches the card and
the month cards again whatever their age, and `clear_history` refetches the
year to date from ENTSO-E on the household's own key, while the hours before 1
January are not fetched again at all.

Home Assistant's `update_entity` on any entity of the entry is held to
`MIN_FETCH_INTERVAL` (`coordinator.py`), with no error: within a quarter of an
hour of the last full tick it fetches nothing and the entities keep what they
show. See [coordinator.md](coordinator.md), section 9.2.

### `cheapest_window` and `most_expensive_window`

Same shape; one minimizes the window average, the other maximizes. Fields
(`services.yaml`):

| Field | Required | Selector | Meaning |
| --- | --- | --- | --- |
| `duration_hours` | yes | number 1..48, step 1, unit h | window length in whole hours |
| `entry_id` | no | `config_entry` (integration `be_electricity_prices`) | target entry; defaults to the first loaded entry |
| `earliest_start` | no | datetime | earliest window start; defaults to now |
| `latest_end` | no | datetime | latest window end; defaults to the end of the cached table |

Both call `_resolve_window_inputs` (`services.py`) then `_find_window`
(`services.py`). Key behaviors:

- `duration_hours` is rounded half-up and scaled to the table's slot grid:
  `duration_slots = int(duration_hours + 0.5) * slots_per_hour(resolution)`
  (`services.py`). A 2-hour window is 2 slots on an hourly table, 8 on a
  quarter-hourly one, so on a 15-minute (Engie Dynamic) contract the window can
  start on any quarter-hour boundary.
- `earliest_start` is truncated down to its slot boundary
  (`slot_start`, `services.py`), so 14:30 still considers the 14:00 slot
  (14:30 on a 15-minute contract). A naive datetime from YAML is interpreted in
  the HA time zone (typically Europe/Brussels), not the host's tz
  (`_to_utc`, `services.py`).
- A bound with no UTC time, 1 January of year 1 in Brussels or any zone east
  of UTC, or 31 December 9999 west of it, is refused with the translated
  `datetime_out_of_range` error (`_to_utc`). The conversion used to raise
  `OverflowError`, which Home Assistant logged with a traceback as an
  unexpected error, and any user, read-only included, can call these two.
- `latest_end` filters out any slot whose end (`slot + width`) falls after it.
- Only strictly time-contiguous runs are considered: a run must span exactly
  `delta * (duration_slots - 1)` so a gap ENTSO-E omitted cannot let the window
  silently drop an interior hour from its average (`services.py`).
- No validity gate: on the last day a monthly card covers, the window can rank
  tomorrow's rows, which `tomorrow_prices_available` and the `tomorrow_*`
  sensors withhold on any card but a dynamic one (`_card_covers_tomorrow`).
  They are priced on the current card with the federal levies of their own
  month (`_build_hourly`), so the figures may move with next month's card; on
  a spot-priced energy leg the ranking does not, a new positive factor or base
  moving every hour alike.

Return value (`ServiceResponse`, `services.py`):

```python
{
  "start": "<local ISO 8601>",
  "end": "<local ISO 8601>",
  "duration_hours": <int>,
  "resolution": "PT60M" | "PT15M",
  "average_eur_per_kwh": <float, 6 dp>,   # e.g. 0.28 illustrative
  "hours": [ { "hour": "<local ISO>", "all_in": <float, 6 dp> }, ... ]
}
```

`resolution` is exposed so the caller can tell that each `hours` row is a
quarter-hour rather than an hour on a 15-minute contract. When too few slots
match, the handler raises `ServiceValidationError` with translation_key
`not_enough_hours` (`services.py`), or, when slots exist but none form a
contiguous run of the needed length, with `not_enough_contiguous_hours`, which
reports the longest available contiguous run (`services.py`).

### `backfill_statistics`

Populates the recorder's long-term statistics for this entry's price sensors and
`current_year_cost` over a date range, so the Energy dashboard can show history
predating the entry's first live tick. It is registered with
`async_register_admin_service`, so a user who is not an administrator is
refused; an automation, which has no user, is not. Fields (`services.yaml`):

| Field | Required | Selector | Default |
| --- | --- | --- | --- |
| `entry_id` | no | `config_entry` | first loaded entry |
| `start` | no | datetime | the year-to-date window start (`ytd_window_reset`): Jan 1 00:00 of the current local year, or the contract start date on an entry that bills from it, or of a contract a recorded switch kept that billed from it (`ytd_billed_from`); never before `_BACKFILL_FIRST_MONTH` (`backfill_window.py`), 1 February 2022, the oldest month any source this integration reads has a card for, which `_normalize_window` enforces with the translated `backfill_start_too_early` error; a start after now is brought back to now, so the window is empty and no date late in year 9999 is converted to UTC |
| `end` | no | datetime (exclusive) | the current hour, never past the newest hour the recorder has compiled |
| `clear` | no | boolean | false |

The handler `_async_backfill_service` (`services.py`) resolves the target
coordinator, then raises `ServiceValidationError` translation_key
`snapshot_not_loaded` if `coordinator._snapshot is None`, before delegating to
`backfill_range` (see [data-sources.md](data-sources.md)). It returns
(`backfill.py`):

```python
{ "rows_written": <int>, "sensors": { "<statistic_id>": <int>, ... },
  "range": ["<start UTC ISO>", "<end UTC ISO>"] }
```

plus `energy_hours_unpriced` and `injection_hours_uncredited` (`<int>` each,
present only when not zero) when the cost pass met metered hours it could not
price: an energy term with no cached spot or no DSO row, or a spot-indexed
feed-in credit with no cached spot (`_backfill_cost_sensor`,
`backfill_cost.py`). It logs the same counts at WARNING, since the automatic
backfill has no caller to read them and imported rows do not heal. Two lists
of `"<first day>..<last day>: <why>"` strings, present only when not empty,
name days no card of their own priced: `retry`, the days left out of the price
series because a card read failed just now (a service call is to be repeated
once the card can be read), and `stand_in`, the days of an earlier contract no
archive kept a card for, imported on the card each names: the contract's newest
one from before them, or today's (`backfill.py`). A third list,
`not_cleared`, names each price series a `clear` did not delete, because some of
its hours could not be priced, with how many; those that could are overwritten.

`end` defaults to the current hour so the in-progress hour the live coordinator
is about to write itself stays untouched, and is held to the newest hour the
recorder has compiled (`_compiled_until`, `backfill_window.py`): the recorder
writes an hour's own rows without an upsert, so one the backfill got in first
lost that hour for every entity, and after a restart its catch-up of the hours
Home Assistant was down waits for startup to finish. Re-runs are safe: rows are
upserted on `(statistic_id, hour)`.
`clear=true` is destructive: it deletes the ENTIRE
price series (not just the requested range; the cost series is overwritten, never
wiped) and then repopulates only the
requested range. A series short of a row for any hour of that range is not
deleted, only overwritten where there is one (`wipe_at`, `_backfill_price_sensors`), since
the hours this run could not price would be gone for good. An hour the recorder
compiles while the run goes on is deleted with the rest: once the delete is through,
`_write_back_since` reads again how far the recorder has compiled and writes those hours,
unless `end` stopped the window before the newest compiled one. The running hour loses its
five-minute rows too, so it is written once more five minutes after it ends
(`_HOUR_COMPILED_AFTER`), with whatever could not be written before and on the card and settings the entry has by
then; a warning says so when either fails. For the same reason
a window starting after the end year's year-to-date start
(Jan 1, or the contract start date on an entry, or a contract a recorded switch
kept, that bills from it) is rejected
(unless it ends on or before the current year-to-date start, where the cost
series is left out of both the
wipe and the re-import, and this year's price rows go with the rest)
when `clear` is on. Use it only for a full-year re-run after a tariff card
changed; for a narrower window leave `clear` off and rely on the upsert.

### `bill_cost`

What the entry prices the meters' days from `start` to `end` (both required,
dates, both days billed) at, for a supplier's bill to be held against
(`window_cost`, `bill_cost.py`). Registered with
`async_register_admin_service` and response-only, so it is reached from
Developer tools > Actions and from another integration (eneco_be reads its
`cost` and `covered`), never from the UI. The window is refused by
`check_window` (the `window_*` errors below). The answer's keys are described
in the README's bill_cost section. A day a meter has no reading for is not
always in the walk's counts, since one a feed-in meter left is billed on its
consumption and counted as seen, so it is told from the day rows of the sensors
the walk billed each side off (`_silent_meters`: those of `_metered_sides` where
it counted hours, else those of `_resolve_daily_kwh`; under
`memoise_meter_reads`, so a per-day walk's are not read again). A meter that
misses any day of the window is named in `meters_silent` with how many, and the
answer is not covered: nothing recorded, stopped or started inside the window,
away for a while, or its sum started over, whose drop is no reading
(`_read_deltas`). Any day, where the year to date gives a meter two
(`_REGISTER_STOPPED_AFTER_DAYS`), and by the day on an hourly contract too: a
feed-in sensor that goes to sleep with the inverter has no reading for the hours
of the night. A day reported in part has a row, so a meter that goes dark during
the window's last day, or is back by the next, is not named, a known limit. A
meter whose read failed is named in `meters_not_read` instead.

### `energy_rate`

The entry's energy price of each month from `start`'s to `end`'s (both
required, dates), register by register, for a supplier's coming bill to be
projected with (`energy_rates`, `energy_rate.py`). Registered with
`async_register_admin_service` and response-only, as `bill_cost`. Every hour
of the months is walked as the year-to-date walk prices it: the month's card
from `_month_snapshot_cache` (`cohort.py`), the card in hand for a month
after this one, the hour's spot or month index from `_hour_spot` and its
register from `_register_for` (`spot_stats.py`), and its energy from
`compute_breakdown` (`pricing.py`), weighted on the load profile only where
a register's price moves within its month (`_varies`). The profile is the
one the entry's tick holds, else the installation's shared curves, so a call
never loads one into the entry. The running month's index stands on its own
mean to date. An hour to come with no day-ahead, and a later month whose
index is not out yet, one of the running quarter included, take the last
closed month's spot, or the index its card states, of
their register (`_later_spot`), which is walked for that even when the
window starts later and fails nothing. A Bolt variable month is resolved
after the day-ahead is fetched, on those hours and its own year's curve
(`walk_registers`, `month_registers.py`), the ones its single index is
taken on, as the year-to-date walk resolves it; a month after this one on
the card in hand at the last closed month's indices (`ahead_of`), the month
its single index comes from. The window is refused by `check_months`, and a
month that cannot be priced fails with `window_not_priced`. The answer's
keys are described in the README's energy_rate section.

### Service exceptions

All handlers raise localized `ServiceValidationError`s keyed under
`exceptions.*` in `strings.json` (`strings.json`):

| translation_key | Raised when |
| --- | --- |
| `not_enough_hours` | fewer matching slots than requested |
| `not_enough_contiguous_hours` | enough slots, but no contiguous run of the requested length |
| `duration_too_small` | `duration_hours < 1` |
| `no_loaded_entry` | no loaded entry and no `entry_id` given |
| `no_loaded_entry_with_id` | given `entry_id` matches no loaded entry |
| `entry_reloading` | target entry is mid-reload (`runtime_data` not a coordinator) |
| `price_table_empty` | `data.hourly` is empty |
| `snapshot_not_loaded` | backfill called before the first snapshot loaded |
| `datetime_out_of_range` | a window service's datetime too far in the past or the future to convert (`services.py`) |
| `backfill_start_too_early` | a backfill `start` before the first month any card read reaches (`backfill_window.py`) |
| `window_reversed` | `bill_cost` or `energy_rate` end before its start (`check_window`, `bill_cost.py`; `check_months`, `energy_rate.py`) |
| `window_not_closed` | `bill_cost` end not before today |
| `window_too_early` | `bill_cost` start before the first month any card read reaches |
| `window_too_long` | `bill_cost` window longer than `MAX_DAYS` |
| `window_before_switch` | `bill_cost` or `energy_rate` start before the last recorded supplier switch |
| `bill_start_too_early` | `energy_rate` start before 1 January two years back (`earliest_month`, `energy_rate.py`) |
| `rate_end_too_late` | `energy_rate` end more than `MONTHS_AHEAD` (14) months after this one |
| `window_not_priced` | `energy_rate` month no hour of which could be priced, or on a card without the entry's network (a `HomeAssistantError`) |

## Diagnostics (`diagnostics.py`)

`async_get_config_entry_diagnostics` (`diagnostics.py`) returns a single
dict a contributor downloads via "Download diagnostics" on the entry. If the
entry is mid-reload (`runtime_data` is absent, since Home Assistant deletes it
on unload) it returns
`{"status": "coordinator_not_ready"}` instead of raising (`diagnostics.py`).
An entry that is loaded but holds no snapshot, because its supplier's card
cannot be read and no cached one could stand in, returns
`{"status": "no_snapshot", "last_error": ...}` for the same reason: raising
here would block the bug report the user is trying to file.

Top-level dump keys:

| Key | Contents |
| --- | --- |
| `entry.title` | the title the integration gave the entry (supplier, contract and region), or `**REDACTED**` for one the user typed (`_shown_title`) |
| `entry.data` / `entry.options` | config, with `CONF_API_KEY` and the sensor settings redacted via `async_redact_data(..., TO_REDACT)` |
| `coordinator` | live snapshot metadata and the full hourly price table (see below) |
| `consumption.rolling_year_kwh` / `.ytd_kwh` | raw recorder-summed consumption of every wired sensor over the rolling-year sensor's 365 days (today and the 364 before it) and year-to-date, the latter from the day `current_year_cost` counts from (`ytd_window_start`: 1 January, or the contract start when the entry bills from it) |
| `injection.rolling_year_kwh` / `.ytd_kwh` | same for injection |
| `consumption.billed_from` / `.billed_ytd_kwh` / `.read_once_a_day` and the same under `injection` | the sensors the bill reads each side off, named by the setting that holds each (`consumption_kwh`, `day_consumption_kwh`, ...), and whether the side reports once a day and had each day spread over its hours (`_spread_daily_readings`, a day/night pair register by register over the hours of its band, `_spread_pair_readings`) after the register pair, totals and silent-side rules, read the way the last bill was, over the days the entry's own contract bills (from the switch, when one is recorded): per day (`_resolve_daily_kwh`) when that bill left `days_seen` in its breakdown, as a fixed or variable contract's does, since the per-day walk decides the pair against the totals sensor on days rather than hours, and otherwise hourly (`_metered_sides`, the only reader with hours to spread, so `read_once_a_day` is `null` on a per-day bill). `billed_ytd_kwh` is the year-to-date kWh that last bill priced, from its breakdown (`consumption_ytd_kwh` / `injection_ytd_kwh`, today's live reading included), so a month it left out whole, which shows as `days_priced` or `hours_priced` under the days or hours seen on the `current_year_cost` attributes, is not in it; `null` when that bill left none. All three are `null` on a side that cannot be billed, an empty list on the injection side of an entry with no solar regime, which does not read it. `rolling_year_kwh` and `ytd_kwh` beside them are the raw sums of every wired sensor, and the two disagreeing is the tell |
| `silent_meter` | the sensors, named by their settings, of a side that stopped recording while the other carried on: a consumption side whose later days the bill leaves out of both sides, or an injection side whose feed-in it leaves out while billing the consumption, which includes one that recorded nothing in the window; empty otherwise |
| `consumption.rolling_year_sensor_kwh` / `.rolling` and the same under `injection` | what the rolling-year sensor shows and its `volume_basis`: the bill's reading of the side over the last 365 days, scaled across missing days, where `rolling_year_kwh` is the raw sum |
| `consumption.projected_year_kwh` / `.projection` and the same under `injection` | the calendar-year projection and its basis (`volume_basis`, `ytd_kwh`, `remaining_kwh`); `ytd_kwh` there counts from 1 January to yesterday whatever the billing window |
| `monthly_snapshot_labels` | `{ "YYYY-MM": publication_label or null }` for this (supplier, contract, region) |
| `spot_cache_by_month` | `{ "YYYY-MM": {hours, mean, min, max} }` over the day-ahead prices `current_year_cost` is replayed from, in EUR/kWh: a month whose mean sits far off the Belgian day-ahead average is the cache, not the card |
| `spot_quarter_hours_by_month` | `{ "YYYY-MM": hours }` whose 15-minute prices are held; empty unless the entry's feed-in formula is floored, where an hour missing here is replayed off its mean and under-credits |
| `shared_failure` | sibling-coordinator negative-fetch marker, or null |

The `coordinator` block (`diagnostics.py`) mirrors the current-price
attributes plus these `CoordinatorData` figures (not the month's cost, the
billed peak and its months, the spot source, the resolution, the EV rate or
whether the card is the last one or was read by OCR):
`snapshot_publication`, `signing_card`, `snapshot_age_hours`, `snapshot_stale`,
`snapshot_valid_until`, `last_error`, `energy_index_mtd`, `monthly_peak_kw`, `monthly_peak_month`,
`capacity_cost_eur`, `prosumer_cost_eur`, `yearly_fixed_fee_eur`,
`energy_fund_eur_per_month`, `injection_price_eur_per_kwh`,
`current_year_cost_eur`, `projected_year_cost_eur`, `year_end_cost_eur`,
`year_end` (what that one was projected on), `annual_kwh_priced` (the
yearly volume the excise band, the network ceiling and any volume tranche were
resolved against, which a blended tiered rate otherwise hides),
`annual_kwh_netted` (what a meter on compensation nets off it, which the tranche
alone leaves out), and `hourly` (every slot as `{start, energy, network, taxes,
all_in}` rounded to 6 dp).

It also carries `injection_price_current_slot`, which is not a `CoordinatorData`
field but the value the `injection_price` entity is showing at dump time. The two
injection numbers can differ once the dump falls in a later slot than the tick
(they still match when both slots price the same, as two consecutive off-peak
hours do), so reporting both keeps a triage dump comparable against the entity
the user is looking at.

### Redaction

`TO_REDACT` (`diagnostics.py`) holds `CONF_API_KEY`, the six kWh sensor
settings (`METER_SENSOR_KEYS`) and `CONF_CAPACITY_PEAK_SENSOR` (together
`METER_SETTINGS`), and `CONF_ENECO_BILL`, the Eneco bill sensor, whose entity
id is named after the meter's EAN: the entity ids
the household reads are not needed to debug a price and should not travel with
an issue report. `async_redact_data` recurses, so a recorded switch's earlier
contract under `previous_contracts` is masked too. So is a title the user
typed, which can be a name or an address: `_shown_title` keeps the entry's
title only when it is the one `_entry_title` (`config_flow.py`) makes of the
entry's data, which names nothing the data does not. Where the dump names the
sensors a bill read (`billed_from`, `silent_meter`) it gives the setting that
holds each sensor instead of its entity id (`**REDACTED**` for one no setting
holds). The keys are `METER_SETTINGS` (`energy_meters.py`), and the log names a
meter the same way: every log line about one, warning or debug, goes through
`meter_setting` (`energy_meters.py`), which finds the setting holding the
entity id in an entry's settings or an earlier contract's copy of them, or
`meter_settings` for the list of meters a busy recorder did not answer for, so
a log pasted into an issue does not carry the ids the dump redacts. `async_redact_data` masks only known config keys, so free-text error fields (`last_error`,
`shared_failure.error`) get a second scrub via `_scrub_secret`
(`diagnostics.py`), which replaces the API key literal anywhere it appears
with `**REDACTED**`. This is defence-in-depth: an ENTSO-E transport error string
can, in narrow cases, embed the request URL and thus the `securityToken`.

### How a contributor uses the dump to debug a mis-parse

1. Read `coordinator.snapshot_publication` and `snapshot_valid_until` to confirm
   the extractor picked the expected card and validity period.
2. Read `coordinator.last_error`: empty means the extractor parsed cleanly; a
   non-empty string with a served price table means stale cached data.
3. Scan `coordinator.hourly` for the wrong `energy` / `network` / `taxes` split,
   which localizes a mis-parse to a pricing component.
4. Check `monthly_snapshot_labels` to confirm the right cards landed for past
   months (relevant to the YTD `current_year_cost` path).
5. `consumption` / `injection` roll-ups show whether the user's kWh sensors are
   wired: `null` means no sensor configured for that side, `0.0` means a wired
   sensor that genuinely reads zero (`_kwh_window`, `diagnostics.py`), which
   tells apart an unconfigured sensor from a zero-reading one.
6. `shared_failure` (`diagnostics.py`) shows whether sibling coordinators
   for the same (supplier, contract, region) backed off, with the scrubbed error
   and consecutive-failure count, without the reporter having to grep logs.

## Internationalization (`strings.json` and translations)

`strings.json` is the source of truth for every entity name, service name and
field, config/options step, selector option, exception message and repair-issue
text. `translations/en.json` mirrors it, and `translations/{de,fr,nl}.json`
mirror `en.json` (all four exist under `translations/`). When adding or
renaming an entity, service field or selector option, edit `strings.json` and
propagate the same keys to all four translation files.

Top-level keys in `strings.json`:

| Key | Contents |
| --- | --- |
| `config` | config-flow steps, `abort`, `error` (see [config-flow.md](config-flow.md)) |
| `options` | options/compare flow steps |
| `selector` | option labels for `region`, `capacity_mode`, `meter`, `dso_tariff_mode`, `connection_kva_tier`, `solar_regime`, `custom_injection_mode`, `day_hours` |
| `services` | names and field descriptions for the six services |
| `exceptions` | `ServiceValidationError` messages |
| `issues` | Repairs cards: `snapshot_stale`, `extractor_failed`, `extractor_unreachable`, `extractor_card_missing`, `extractor_unreadable`, `extractor_unreadable_no_prices`, `card_read_by_ocr`, `entsoe_auth_failed`, `supplier_deprecated`, `supplier_deprecated_no_successor`, `supplier_deprecated_ended`, `supplier_deprecated_ended_no_successor`, `contract_withdrawn`, `contract_withdrawn_no_spots`, `exclusive_night_rate_missing`, `impact_rates_missing`, `prosumer_tariff_missing`, `feed_in_uncredited`, `compensation_kva_missing`, `connection_fee_missing`, `brussels_power_term_missing`, `excise_law_unread`, `recorder_missing`, `time_zone_not_belgian`, `direct_debit_unanswered`, `register_pair_incomplete`, `register_pair_covered`, `brussels_power_term_indicative`, `federal_levies_unread`, `bill_check_off` |
| `entity` | entity names under `sensor.*`, `binary_sensor.*` and `button.*` |

Entity names are resolved by `translation_key`, which each description sets equal
to its `key`, so a new sensor `key` must have a matching entry under
`entity.sensor.<key>.name` (`strings.json`) or HA falls back to the raw key.
The `entity.sensor` block lists every possible sensor even though a given
entry only instantiates the subset its region and solar regime allow.
