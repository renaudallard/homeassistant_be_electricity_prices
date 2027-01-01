# Config and options flow

This document covers the config-flow package -- `config_flow.py` plus the
modules split out of it (`flow_schemas.py`, `flow_contracts.py`,
`flow_schemas_custom.py`, `flow_schemas_meters.py`, `flow_decimal.py`, `flow_switch.py`, `flow_wizard.py`,
`flow_card_answers.py`, `flow_prefill.py`, `compare_quote.py`,
`compare_weighting.py`, `compare_table.py`, and the compare branch: `compare_flow.py`, `compare_sweep_flow.py`,
`compare_engine.py`, `compare_household.py`, `compare_year.py`, `compare_spots.py`,
`compare_inputs.py` and `compare_placeholders.py`) -- the multi-step wizard that turns a user's
supplier, region, DSO, meter, solar, and sensor choices into a config entry. It
walks the config-flow steps in order, the branching between them, the validation
rules that reject impossible combinations, and the parallel options flow (edit
plus the one-off "compare another supplier" quote). Energy, network and tax
rates are fetched live by the coordinator from each supplier's own publication,
so the flow mostly collects *structural* choices (who, where, which meter, which
sensors). Two branches do ask for EUR figures: `signed_rate`, the optional
rate a household signed a fixed or spot-priced contract at, which wins over the
archived card of its signing month, on any other contract the yearly fee
without a rate, and on each the welcome discount it was signed with, and the
expert custom supplier's `custom_*` steps, which ask for the whole tariff
because that supplier has no card.

Related docs:

- [architecture.md](architecture.md) - where the config flow sits in the module map
- [coordinator.md](coordinator.md) - what the coordinator does with the collected `entry.data`
- [pricing-model.md](pricing-model.md) - how `compute_breakdown` consumes region/DSO/meter/mode
- [provider-framework.md](provider-framework.md) - `Contract`, the extractor registry, `all_extractors`
- [data-sources.md](data-sources.md) - the ENTSO-E client the api-key steps validate against
- [entities.md](entities.md) - `strings.json`/translation keys shared with entities and services

## Two flows, one shared step chain

`config_flow.py` defines the two flow classes; the step chain they share,
`_WizardStepsMixin`, lives in `flow_wizard.py`, and `_CompareStepsMixin` in
`compare_flow.py`:

| Class | Base | Role |
| --- | --- | --- |
| `_WizardStepsMixin` | - | The shared step chain (`async_step_contract` through `async_step_meters`) plus the branch helpers (`flow_wizard.py`) |
| `BePricesConfigFlow` | `_WizardStepsMixin, ConfigFlow` | Install-time flow; entry step `async_step_user`, finalizes with `async_create_entry` (`config_flow.py`) |
| `BePricesOptionsFlow` | `_WizardStepsMixin, _SweepStepsMixin, OptionsFlow` | Post-install; menu -> `edit` (re-runs the chain pre-filled), `switch` (records a supplier switch, then re-runs the chain), `remove_switch` (only while a switch from the running year is recorded), `compare` (throwaway quote), `compare_all` (ranking), `reset_monthly_peak` (only where a Flemish capacity charge is billed), `load_monthly_peaks` (only where that peak is read off a DSMR meter's monthly peak entity), `import_monthly_peaks` (only where it is read off any sensor) or `bill` (only on an Eneco entry) (`config_flow.py`). `_SweepStepsMixin` (`compare_sweep_flow.py`) extends `_CompareStepsMixin` |

Both flows walk the *same* chain: `supplier/region -> contract -> (settlement) ->
(signed_rate) -> dso -> meter -> (analog_replaced) -> (professional) ->
(direct_debit) -> (green_option) -> (domicile) -> (dso_tariff_mode) -> (api_key) -> (custom_energy) -> (capacity) ->
(connection_power) -> solar -> (custom_injection) -> (injection_api_key) ->
(custom_dso) -> (custom_tax) -> meters`. The four `custom_*` steps run only for
the expert custom supplier, which is asked `injection_api_key` after
`custom_injection`, since only that answer says whether its feed-in needs the
month's mean. Only the entry step and `_finalize` differ. The
mixin's docstring in `flow_wizard.py` states the invariant: `_after_meter` is
overridden in `BePricesConfigFlow` to add the install-time unique-id reject, and
`_finalize` is abstract (`flow_wizard.py` raises `NotImplementedError`).

The OptionsFlow pre-fills every field with the current value, so a user can change
anything post-install (including supplier, contract, and region). On finalize it
writes back to `entry.data` (not `entry.options`) and updates the entry title
when it is still the one the wizard made; a title the user typed is kept
(`config_flow.py` module docstring, `config_flow.py`).

## Config-flow step reference

Steps in call order. "Written keys" are the `CONF_*` values `self._data.update`
persists at that step. Steps in parentheses in the chain above are conditional;
the "Shown when" column gives the gate.

| Step id | Method | Asks | Writes | Shown when / branch |
| --- | --- | --- | --- | --- |
| `user` | `async_step_user` (`config_flow.py`) | Supplier, region | `CONF_SUPPLIER`, `CONF_REGION` | Always (install entry step) |
| `contract` | `async_step_contract` (`flow_wizard.py`) | Contract (region-filtered), optional start / tariff card / end date | `CONF_CONTRACT`, `CONF_CONTRACT_START_DATE`, `CONF_TARIFF_CARD_DATE`, `CONF_CONTRACT_END_DATE`, `CONF_SIGNED_ON_CARD_DATE` | Always. The signing day box (`CONF_SIGNED_ON_CARD_DATE`) is shown only for a supplier that reads cards by day (`reads_cards_by_day`, Bolt, EnergyVision and Mega), refused ticked without a tariff card date (`signing_day_needs_card_date`), popped on save when the date is gone or the supplier reads no card by day, popped with the dates by a recorded switch (`_record_switch`), whose copy of the contract left keeps it, and offered empty after a move to another supplier or region (`_drop_left_contract_answers`). A supplier/region mismatch is now caught on the step where BOTH are chosen (`_region_mismatch_error`) and re-shows that form with `supplier_region_unavailable` on the supplier field, instead of aborting a step later and discarding every other edit made in the same options run; rejects a future start, a tariff card month still to come (`card_date_in_future`: any day of the running month names its card, so only a date the signing day box says is the day signed is held to today, `signing_day_in_future`), an end not after the start, or a start before the last recorded supplier switch (`start_date_before_switch`), since the contract configured is the one supplying since that switch, or, on a withdrawn product that declares the cards it reads (`Contract.signing_cards_from`), a signing month outside them (`card_month_unread` on the card month or else the start date, its text naming the first and last card through the step's placeholders, which the frontend also applies to errors), unless the entry already holds that month on the same contract (`_stored_data`), so an entry set up before the check still saves an edit, and a rejected form comes back with the answers typed (`add_suggested_values_to_schema`), as does a refused `switch` date. The card month is deliberately NOT ordered against the start date: a switcher signs before supply begins and a renewal re-signs a years-old supply onto a recent card. In Edit settings the dates and the year-to-date box are offered empty after a move to another supplier or region, and another contract of the same supplier asks the card month again ([Edit path](#edit-path)). With a date on the form, held or typed and refused, the step also offers the `remove_dates` box (`_REMOVE_DATES`, `flow_switch.py`), never stored: ticked, `_without_dates` takes the three dates and the signing day box out of the answers before they are checked, so they are removed as a blanked date is, and a card month set aside is not put back. The frontend's date field cannot be emptied (ha-selector-date passes no `canClear` to ha-date-input), so without it a date once set could not be removed |
| `settlement` | `async_step_settlement` (`flow_wizard.py`) | Which settlement this household is on | `CONF_QUARTER_HOURLY` | Only on a contract whose supplier sells both (`Contract.quarter_hourly_option`); runs directly after `contract`. In Edit settings it starts unticked after a move to another supplier or region |
| `signed_rate` | `async_step_signed_rate` (`flow_wizard.py`) | The rate actually signed at: single / peak / offpeak / exclusive night, or spot factor / base, plus the yearly fee and, with a contract start date, the welcome discount in percent | The 8 `CONF_MANUAL_*` keys (`_MANUAL_RATE_KEYS`) | `_needs_manual_rate` true (`flow_wizard.py`): a start date or a tariff card month is set on a contract of any supplier but the custom one, the social tariff and Wase Wind, which bills every customer the month's card (`holds_signing_card`) (the two spot-priced kinds sign a coefficient pair, so they get the factor / base boxes; fixed gets the rate boxes; variable, time-of-use and Tarif Impact get no rate box, #224; the yearly fee is on every form, and the welcome discount (#234) on every one with a contract start date, which its first year counts from). Offered whether or not the supplier archives past cards, because what is typed wins over the archived card. The kind test is `takes_signing_rate` (`providers/__init__.py`), which the runtime shares: when the step is skipped the keys are dropped (`_after_settlement`), and so are they when an edit moves the entry to another supplier, contract or region (`_another_contract`, `flow_switch.py`) or is on a contract asked for no rate while holding per-kWh figures (`_left_signing_rate`), so the boxes start empty rather than offering the old contract's rate for the new card, and `_cohort_legs` (`cohort.py`) refuses a typed rate on any other kind, so a rate left on an entry moved to a variable card is never billed on it. The fee of such a contract is billed on its own (`_signed_fee_alone`, `cohort_legs.py`), and not beside a stored per-kWh figure, which the step clears there: an entry holding one kept both from the contract it left. In Edit settings each box also shows what the current card gives it (`_card_figures`, `config_flow.py`), per-kWh figures as a typed one is read, which is as the entry holds them but for the green contribution, inside them where the card signed on prints its prices so (`renewables_signed`), a spot-monthly pair as the card prints it rather than with a first-1.800-kWh tranche folded in (`card_formulas`), the fee including VAT, and the card's welcome discount in whatever shape it has, since a typed one takes its place; setup shows none, since the card is not fetched until the entry exists, and neither does an edit that moves the entry to another supplier, contract or region, which recording a switch always does, since the card loaded is the one being left |
| `dso` | `async_step_dso` (`flow_wizard.py`) | Distribution operator | `CONF_DSO` | Always |
| `meter` | `async_step_meter` (`flow_wizard.py`) | Meter type, and on a Flemish entry the day tariff hours and whether the meter is still analog | `CONF_METER`, `CONF_DAY_HOURS`, `CONF_ANALOG_METER` | Always; option list narrows by the EFFECTIVE contract kind, which the settlement step may have moved. The day hours field (07:00-22:00 or 06:00-21:00, Fluvius's municipality list) is on the schema only for Flanders, and the step drops a stored answer on any other region, unless a contract recorded by a switch was held in Flanders (`held_in_flanders`, `flow_switch.py`): its days are billed on the answer, which removing the switch puts back with the contract. Every earlier contract recorded by a switch reads the entry's answer, which belongs to the meter rather than the supplier, so a correction made after the switch reaches the months before it; a switch keeps none in its copy (`_ENTRY_FACTS`, `contract_periods.py`). The analog box is on the schema where `offers_analog_meter` (`snapshot_resolve.py`) holds for a meter the form can pick: a Flemish entry, and not on a contract only a digital meter carries; the step drops the answer wherever it does not hold for the meter picked, a dynamic one included, but stores it unticked on a Flemish entry that was analog or holds a replacement day. A copy kept at a switch recorded before the question was asked takes the entry's answer (`_UNASKED_FACTS`, `contract_periods.py`). A Flemish entry that is not analog, the box unticked or not offered, leads to `analog_replaced` where it holds no answer to it, and so does unticking the box on an entry stored ticked, or moving such an entry onto a meter or contract the box is not offered on; ticking it, or a move out of Flanders, drops a stored replacement day or blank answer |
| `analog_replaced` | `async_step_analog_replaced` (`flow_wizard.py`) | The day Fluvius put a digital meter in place of the analog one, an optional `DateSelector` suggesting the day held and nothing else, since a suggested day is billed when accepted | `CONF_ANALOG_REPLACED` | Right after `meter`, on a Flemish entry the box leaves digital: unticked, or not offered on the smart meter or a contract only a digital meter carries. Once where the entry holds no answer (`CONF_ANALOG_REPLACED` absent): at setup, and on the first edit of an entry stored before it was asked, which 0.42.1 and earlier stored with no analog answer at all and 0.43.0 to 0.44.2 with the box alone. In Edit settings when the analog box goes from ticked (as stored, `analog_meter(_stored_data())`) to unticked, or to not offered: the smart meter, or a contract only a digital meter carries, which a switch to a dynamic contract picks. Also on every edit of a Flemish entry holding a day with the box unticked, while that day falls in this year or the last (`_day_still_billed`), the years whose days the year-to-date walks and a backfill still price, so a wrong day can be changed; an older day stays stored for a backfill. Left blank, no day is analog, the way a box ticked by mistake bills, and the key is stored as `None`, the answer that keeps the step from coming back on every edit. With a day on the form, held or typed and refused, the step offers the `remove_dates` box (`_analog_replaced_schema`, `flow_schemas.py`), never stored, which drops the day from the answer (`_without_dates`, `flow_switch.py`) so it is stored as `None` like a blank: the frontend's date field cannot be emptied. A day is stored with `CONF_ANALOG_METER` unticked, also where the box was not offered: a social entry holding no answer would take the kept contract's (`analog_answer`) and ignore the day. A day in the future is refused with `analog_replaced_in_future`; an earlier one is kept whatever the year, since a backfill can reach back into it. Every day before it bills as analog (`analog_meter` with a day, `snapshot_resolve.py`), whatever meter the entry has since; dropped when the box is ticked again or the entry moves out of Flanders, another connection. A contract kept at a switch recorded while the box was still ticked, or before it was asked, takes the day too, being the same meter (`replaced_meter_facts`, `snapshot_resolve.py`, through `_unasked_facts`); one that answered digital keeps its answer. Removing the switch keeps the entry's day, or its blank, where the copy holds none and the contract put back is not analog, one that answered digital included (`_remove_last_switch`, `flow_switch.py`) |
| `professional` | `async_step_professional` (`flow_wizard.py`) | Whether prices include VAT, and the estimated yearly consumption | `CONF_INCLUDE_VAT`, `CONF_ANNUAL_CONSUMPTION_KWH` | Only on a professional contract (`Contract.professional`, through `_contract_is_professional`); runs after `meter`. Not asked means both keys are DROPPED (`_ask_professional`) |
| `direct_debit` | `async_step_direct_debit` (`flow_card_answers.py`) | Whether this household pays by direct debit | `CONF_DIRECT_DEBIT` | Only on a contract some of whose cards price a direct-debit payer differently (`Contract.direct_debit_discount`) or take a loyalty discount off for one (`Contract.loyalty_discount`, Luminus's four Comfy products); runs after `meter` and after the professional step, where nothing downstream reads it. Not asked means the stored key is DROPPED (`_ask_direct_debit`), so an answer given on one contract cannot come back into force on another the day the user switches to a card that does grant a reduction |
| `green_option` | `async_step_green_option` (`flow_card_answers.py`) | Whether this household took the card's green electricity option | `CONF_GREEN_OPTION` | Only on a contract whose card prices one (`Contract.green_option`); runs right after `direct_debit`'s place in the chain |
| `domicile` | `async_step_domicile` (`flow_card_answers.py`) | Whether someone is domiciled at the connection | `CONF_DOMICILED` | Only on a Flemish residential supplier card (`asks_domicile`, `entry_answers.py`): not on a professional card, the social tariff or the custom supplier; runs right after `green_option`'s place in the chain, and dropped where not asked |
| `dso_tariff_mode` | `async_step_dso_tariff_mode` (`flow_wizard.py`) | DSO billing mode (simple/bi/impact) | `CONF_DSO_TARIFF_MODE` | Region == Wallonia AND the contract is not `tou_impact` (`flow_wizard.py`) |
| `api_key` | `async_step_api_key` (`flow_wizard.py`) | ENTSO-E token, or the keyless box (one of the two required) | `CONF_API_KEY`, `CONF_KEYLESS_SPOTS` | Contract kind == `dynamic` or `spot_monthly` (both are spot-indexed) |
| `custom_energy` | `async_step_custom_energy` | Commodity formula (mode-dependent fields) and, optionally, whose contract it is | `CONF_CUSTOM_ENERGY_*`, `CONF_CUSTOM_YEARLY_FIXED_FEE`, `CONF_CUSTOM_SUPPLIER` | Custom supplier only, after the energy/api-key step. The peak / off-peak energy boxes carry **no default** (`_add_custom_num(..., fallback=True)`): the pricing engine falls back to the single rate when they are absent, and a `vol.Optional` default is submitted verbatim when the user leaves the box alone, which wrote 0,00 into the entry and billed zero. They are shown for **both** `bi` and `dynamic` meters, matching `bi_capable` in `pricing.py`; gating on `bi` alone billed a fixed contract on a smart meter at the single rate for all 24 hours. A blanked box is popped (`_drop_blanked`), and each of the two steps pops only its own keys (`_CUSTOM_ENERGY_FALLBACK_KEYS` here, `_CUSTOM_DSO_FALLBACK_KEYS` on `custom_dso`), shown or not: popping every absent key from both made `custom_dso` throw away the energy split this step had just stored, so a bi-hourly card billed its single rate every hour. The monthly-average mode adds a factor and base per meter (`CONF_CUSTOM_ENERGY_FACTOR_PEAK`, `CONF_CUSTOM_ENERGY_BASE_PEAK` and their off-peak and exclusive-night twins) under the same meter rule and the same no-default rule, a blank box taking the energy factor or base, and the **Belpex RLP** box (`CONF_CUSTOM_ENERGY_RLP_WEIGHTED`) |
| `capacity` | `async_step_capacity` (`flow_wizard.py`) | Peak source (sensor/fixed) + value | `CONF_CAPACITY_MODE`, `CONF_CAPACITY_PEAK_SENSOR`, `CONF_CAPACITY_FIXED_KW` | Region == Flanders and the meter is not an exclusive-night circuit (`bills_capacity`, `fees.py`): Fluvius bills that circuit's quarter-hours with the main meter's, on the main entry, so the night entry has no peak to give and is not offered the household's DSMR peak sensor. Nor on an analog meter (`analog_meter`, `snapshot_resolve.py`), billed on the minimum peak with nothing to read. Their stored answers are left as they are and read by nothing |
| `connection_power` | `async_step_connection_power` (`flow_wizard.py`) | Brussels connection-power tier | `CONF_CONNECTION_KVA_TIER` | Region == Brussels (`flow_wizard.py`) |
| `solar` | `async_step_solar` (`flow_wizard.py`) | Inverter kVA + regime | `CONF_SOLAR_KVA`, `CONF_SOLAR_REGIME` | Always |
| `injection_api_key` | `async_step_injection_api_key` (`flow_wizard.py`) | ENTSO-E token or the keyless box (both optional) | `CONF_API_KEY`, `CONF_KEYLESS_SPOTS` | `_needs_optional_api_key` true (`flow_wizard.py`) |
| `custom_injection` | `async_step_custom_injection` | Injection formula (flat / spot / monthly-mean, floor; plus an SPP-weighted toggle on the monthly-average and fixed modes, whose formula settles on the month's mean) | `CONF_CUSTOM_INJECTION_*` | Custom supplier on the injection regime |
| `custom_dso` | `async_step_custom_dso` | Hand-entered DSO overlay (region/meter-relevant fields) | `CONF_CUSTOM_DSO_*` | Custom supplier only. A first box, `CONF_CUSTOM_DSO_FROM_FLUVIUS`, `CONF_CUSTOM_DSO_FROM_BRUGEL` or `CONF_CUSTOM_DSO_FROM_CWAPE` by region (`_NETWORK_SOURCE`, `flow_schemas_custom.py`), takes the overlay from the published sheet of the delivery year instead, Fluvius's for the area, Brugel's, or the CWaPE's grid for the operator (`_resolve_fluvius_network`, `_resolve_brugel_network`, `_resolve_cwape_network`, `snapshot_resolve.py`), the figures typed standing in until one is read. The `distribution_peak` / `distribution_offpeak` / `distribution_exclusive_night` boxes carry **no default**, for the same reason as the energy ones: they all fall back to `distribution_single`, so a submitted 0,00 zeroes the network leg. The bi-hourly pair is shown for **both** `bi` and `dynamic` meters, matching `pricing.network_eur_per_kwh` (`pricing.py`), which routes both through that split when the DSO mode is not `simple`. A dynamic / TOU contract forces `METER_DYNAMIC`, so gating on `bi` alone left those entries unable to supply the rates their own network leg bills on. The Walloon CWaPE **Impact triplet** (`pic` / `medium` / `eco`) carries no default for a sharper version of the same reason: `network_eur_per_kwh` takes the Impact branch as soon as all three are non-None, so a defaulted 0,00 does not fall back to the single rate, it bills **no distribution at all** in every band and every hour. A Walloon Impact entry that filled in only `distribution_single` lost 0,1198 EUR/kWh, about EUR 419/yr at 3500 kWh, across the live tick, the year-to-date walk, the backfill and the compare quote, and raised no Repairs card because `_sync_impact_gap_issue` tests for `None` and a stored zero is not `None`. Entries that already hold the zeros are cleared by `_migrate_zeroed_custom_impact_bands` at setup, which drops an **all-zero** triplet only: a genuine tariff has no zero bands, and a partly filled one is the user's own data. The step's description says so: the day, night and band boxes are left blank when a tariff has no such split, and 0 is only for the other charges |
| `custom_tax` | `async_step_custom_tax` | Hand-entered taxes/levies + VAT rate | `CONF_CUSTOM_TAX_*`, `CONF_CUSTOM_VAT_RATE` | Custom supplier only. The connection-fee box is offered on Walloon entries only: the redevance de raccordement is the only Belgian levy of that shape and the pricing engine bills `region_connection_fee` for Wallonia alone, so on a Flemish or Brussels entry the box was stored and never priced (discussion #93, a Flanders customer typed the WKK levy into it). `_build_taxes` zeroes it outside Wallonia too, so a value stored before the gate cannot linger. The renewables box takes GSC + WKK together in Flanders and the green-energy contribution in Wallonia and Brussels, and its label now says so. A last box, `CONF_CUSTOM_PROFESSIONAL`, marks a business: `entry_answers._custom_professional` then passes `professional=True` to `resolve_federal_contribution` and `resolve_federal_excise` for the custom card only, so the professional excise and contribution typed here are billed as typed rather than replaced by the residential figures, and the step's description says which months a household's typed ones still count for; the typed VAT rate is untouched either way, and at 0 on such an entry `_build_taxes` states 0 as the card's own rate (`card_vat_rate`), so the regulators' figures the resolvers add, the Flemish network ceiling and Brugel's power term, stay excluding VAT like the typed ones (`on_card_basis`), which the step's description says |
| `meters` | `async_step_meters` (`flow_wizard.py`) | kWh sensors (registers or totals) | 6 `CONF_*_KWH` keys | Always (final step, then `_finalize`). Rejects a **half-wired day/night pair** with `register_pair_incomplete` on the night field: the coordinator needs both halves or neither (`_resolve_daily_kwh`, `_hourly_consumption_sensors`), and one half alone silently collapsed `current_year_cost` to the fees-only floor with no error, repair or visible log line. The injection side is checked only with a solar regime, since without one the coordinator never reads it (`_bills_injection`, `energy_meters.py`). Also rejects one sensor picked in two of the six fields with `meter_sensor_reused` on the later one (`_reused_meter_sensors`): every reader would count its kWh twice |

### Flow diagram

```
                  ┌──────────────────────────────────────────────┐
                  │ user (install)  /  edit (options)            │
                  │   CONF_SUPPLIER, CONF_REGION                 │
                  └───────────────────────┬──────────────────────┘
                                          │
                          async_step_contract  (region-filtered)
                                          │
 _after_contract → offers_quarter_hourly? ┼── yes → async_step_settlement
                                          │              │
                          _after_settlement  ◄──────────┘
                                          │
                     _needs_manual_rate? ─┼── yes → async_step_signed_rate
                                          │              │ (all fields optional)
                          async_step_dso  ◄─────────────┘
                                          │
                          async_step_meter  (kind-narrowed list)
                                          │
    unasked, or was analog, or day held? ─┼── yes → async_step_analog_replaced
                                          │              │
                          _ask_professional  ◄──────────┘
                                          │
                       professional card? ┼── yes → async_step_professional
                                          │              │
                          _ask_direct_debit  ◄──────────┘
                                          │
          asks_direct_debit? ─────────────┼── yes → async_step_direct_debit
                                          │              │
                          _ask_green_option  ◄──────────┘
                                          │
          offers_green_option? ───────────┼── yes → async_step_green_option
                                          │              │
                          _ask_domicile  ◄──────────────┘
                                          │
          asks_domicile? ─────────────────┼── yes → async_step_domicile
                                          │              │
                          _after_meter  ◄───────────────┘
                                          │  install adds unique-id reject
                                          │
                     region == wallonia? ─┼── yes → async_step_dso_tariff_mode
                                          │        (skipped for tou_impact,
                                          │         which forces mode=impact)
                          _after_dso_tariff_mode  ◄────────────┘
                                          │
       kind == dynamic | spot_monthly? ──┼── yes → async_step_api_key
                                          │            (validate ENTSO-E)
                          _after_api_key  ◄───────────┘
                                          │
                       _after_energy_key  ── custom? → async_step_custom_energy
                                          │
          bills_capacity and not analog? ─┼── yes → async_step_capacity
                                          │              │
                          _before_solar  ◄──────────────┘
                                          │
                     region == brussels? ─┼── yes → async_step_connection_power
                                          │              │
                          async_step_solar  ◄────────────┘
                                          │
        _after_solar ── custom? → _custom_tail → (custom_injection) →
                                          │      (injection_api_key) → custom_dso → custom_tax
                                          │                                            │
                 _needs_optional_api_key? ─┼── yes → async_step_injection_api_key       │
                                          │              │ (optional, skippable)       │
                          async_step_meters  ◄──────────┴─────────────────────────────┘
                                          │
                          _finalize  (create entry / update entry)
```

The branch helpers that join the conditional steps back into the main line are all
in the mixin: `_after_contract`, `_after_settlement`, `_ask_professional`,
`_ask_direct_debit`, `_ask_green_option`, `_ask_domicile` (`flow_card_answers.py`), `_after_meter` (`flow_wizard.py`), `_after_dso_tariff_mode`
(`flow_wizard.py`), `_after_api_key` (`flow_wizard.py`), `_before_solar`
(`flow_wizard.py`), `_after_solar` and `_after_injection_key` (`flow_wizard.py`).

## Step details and the billing constraint behind each branch

### `user` / `edit`: supplier + region

Schema `_user_schema` (`flow_schemas.py`). Two dropdowns:

- Supplier: `_supplier_options()` (`flow_schemas.py`) lists every registered
  extractor by `id`/`label`, ordered by label with the expert custom supplier
  last, minus any carrying `deprecated_until` (a supplier that
  has announced it is leaving the residential market -- you cannot sign up for a
  contract being transferred away). The contract step still lists a product its
  supplier has stopped selling (`Contract.withdrawn`), marked †, because a household
  can still be under contract on it (issue #135); the compare pages list it only
  for the entry already on it: the one-off quote for its own what-if, the ranking
  as its own row.
  A supplier whose every product is withdrawn stays listed for them: DATS 24 since
  issue #169, whose households EnergyVision took over on the same contract.
  Region filtering happens on submit instead: a supplier
  with no product in the chosen region re-shows this form with
  `supplier_region_unavailable` on the supplier field (`_region_mismatch_error`,
  `flow_contracts.py`) rather than being hidden, and the answers typed stay in
  place.

  `_user_schema` serves BOTH the install step and the options-flow `edit` step, so
  it passes `keep=defaults.get(CONF_SUPPLIER)` and the filter re-admits the entry's
  own stored supplier. This is load-bearing, not defensive: HA's `SelectSelector`
  validates with `vol.In(options)`, so a default outside the option list makes every
  submit of the edit form fail and an existing entry on a withdrawn supplier becomes
  impossible to edit at all (`tests/test_options_flow.py`,
  `test_edit_branch_offers_a_withdrawn_supplier_it_already_has`).
- Region: the `REGIONS` tuple (`const.py`), rendered with `translation_key="region"`
  so `selector.region.options` in `strings.json` supplies the localized labels.

`async_step_user` seeds `self._data = {}` on first entry (`config_flow.py`).
The OptionsFlow's `edit` step seeds instead from `{**entry.data, **entry.options}`
(`config_flow.py`), which is why every later step can pre-fill.

### `contract`: region-filtered product list

Schema `_contract_schema` (`flow_schemas.py`). Contracts come from
`_contracts_for(supplier_id, region, withdrawn=True)` (`flow_contracts.py`), which
reads `get_extractor(supplier_id).contracts` and keeps only those whose
`Contract.regions` frozenset contains the region. `withdrawn=True` keeps the products
the supplier no longer sells, labelled with a trailing ` †` that the step's
description explains; the one-off compare page calls it without, so it drops them, all
but the entry's own contract, which it passes as `keep=` for its own what-if, and the
ranking's `_sweep_candidates` skips them. `Contract` is defined at
`providers/_rates.py`; its `kind` is one of the `TariffKind` literals
`fixed | variable | dynamic | tou | tou_impact | spot_monthly` (`providers/_rates.py`).

Guard: the entry step catches a supplier with no contract in the region, for
example a Flanders-only supplier selected with region Wallonia, and re-shows its
form with `supplier_region_unavailable` (`_region_mismatch_error`).
`async_step_contract` keeps an abort of the same name for an empty filtered list
(`flow_wizard.py`) as a backstop. The default is pre-selected only when the stored
`CONF_CONTRACT` still exists in the filtered set (`flow_schemas.py`); a stale id
leaves the field unset so the user must repick.

### `dso`: distribution operator

Schema `_dso_schema` (`flow_schemas.py`). Options come from `DSO_CHOICES[region]`
(`const.py`) via `_region_dso_options` (`flow_contracts.py`): 8 Fluvius
sub-areas in Flanders, 5 operators in Wallonia, Sibelga only in Brussels. The DSO
keys are canonical and stored verbatim in `CONF_DSO`; `const.py` warns they are
"stable forever" because they key into `SupplierSnapshot.dsos`. As with the contract
step, a stored value is only defaulted when it is still a valid slug for the region
(`flow_schemas.py`).

### `settlement`: which settlement this household is on

Schema `_settlement_schema` (`flow_schemas.py`), shown only when the chosen contract's
registry entry sets `quarter_hourly_option` (`offers_quarter_hourly`,
`providers/__init__.py`). Two suppliers sell one card on both settlements:

- **Frank Energie**'s dynamic tiers price per clock hour and its app moves the account
  onto the 15-minute grid from the start of any month, on the same coefficients. Both
  sides are `kind="dynamic"`, so only `DynamicRates.quarter_hourly` moves. Its variable
  tiers are priced on the month's index and offer no such choice.
- **Bolt** settles the same printed `Belpex * factor + base` formula either against the
  RLP-weighted month or per quarter-hour. Those are different `EnergyRates` kinds, so
  the CONTRACT KIND moves with the answer (`effective_kind`).

That second case is why this is its own step, and why it sits directly after `contract`.
It cannot live on the contract step, whose schema is built before the contract it depends
on is picked; it cannot live on the meter step, because on Bolt the answer decides what
that step may offer; and it has to precede `signed_rate`, which offers a coefficient pair
for a dynamic settlement and per-meter rates for a monthly one. The mandatory ENTSO-E key
(`_after_dso_tariff_mode`) and the ranking page's `KIND_GROUP` cell read the same kind.

`resolve_settlement_grid` applies the answer beside the VAT treatment and the excise band,
which puts it on every path that produces a snapshot and means unticking the box takes
effect without a refetch.

Answering leaves the entry, so `_after_contract` also has to un-answer: a contract that
does not offer the choice pops `CONF_QUARTER_HOURLY`, exactly as `_ask_professional` pops
the VAT treatment. Left behind, a stored `True` sits inert on the new card and comes back
into force the day the user switches to a supplier that does offer the choice, for a
reason they long since forgot agreeing to.

An edit that moves to another supplier or region drops the stored answer on the entry
step, with the old contract's dates (`_drop_left_contract_answers`, `flow_switch.py`),
so the new supplier's question starts unticked as on a new setup. The answer is the
household's arrangement with the supplier it leaves, Frank's app or Bolt's settlement on
request: pre-ticked from Frank's quarter-hour grid and submitted as shown, it made a Bolt
variable card dynamic. Another product of the same supplier keeps it, since the account's
grid does not change with the product.

### `professional`: VAT treatment and yearly volume, pro contracts only

Schema `_professional_schema` (`flow_schemas.py`), gated on `_contract_is_professional`
(`flow_contracts.py`) reading `Contract.professional`. A professional card is published
excluding VAT and may band the federal excise by annual volume, so the step asks whether
prices should include VAT (`CONF_INCLUDE_VAT`, default on) and the estimated yearly
consumption (`CONF_ANNUAL_CONSUMPTION_KWH`, default 3500 kWh). The volume is what
`entry_annual_kwh` (`annual_volume.py`) falls back to until a full year has been
measured. A NaN volume, which the number field's bounds let through from a client other
than the frontend, brings the step back with `invalid_number`. On a residential contract
`_ask_professional` pops both keys, so a switch back from a professional contract cannot
leave an ex-VAT preference in force.

### `direct_debit`: how the household pays, where the card prices it

Schema `_direct_debit_schema` (`flow_schemas.py`), one box, gated on
`asks_direct_debit` (`providers/__init__.py`): `Contract.direct_debit_discount`, or the
loyalty discount below.
Brusol's Groene stroom prices it as a lower standing charge, 250 EUR/yr and 230 on
domiciliëring on its cards up to September 2026; on the Mega cards that carry it, the first-year ristourne depends on it
instead (`welcome_credit_requires_direct_debit`, `welcome_credit_direct_debit_eur`).

Its own step for the reason the settlement box has one, the contract step's schema being
built before the contract is picked. It sits after `meter`, and after the professional step
where that runs, because unlike the settlement answer it narrows no later option: it moves
one yearly figure and nothing else.

The reduction itself is read off the card, never written here, and it is the REDUCTION that
is stored rather than the reduced fee, so it cannot silently disagree with the standing
charge beside it. The extractor checks its own reading against the total the same sentence
states and refuses a footnote that stops adding up.

`resolve_direct_debit` (`providers/_resolve.py`) applies the answer beside the VAT treatment,
the excise band and the volume tranche, which is what puts it on all six paths that price a
standing charge (the live tick, the year-to-date, the backfill accrual, the config-flow
estimate and both comparison quotes) instead of teaching each of them about it. It runs
BEFORE the tranche, which can turn a spot-monthly leg into a fixed one: the fee travels
across that conversion but a reduction still waiting to be applied would not.

`_direct_debit` (`entry_answers.py`) requires both halves, the stored answer and the
registry flag of the CARD IN HAND, exactly as `_quarter_hourly` does. On the comparison page
that is what carries the household's payment method onto a target whose card prices it and
nowhere else: unlike the settlement grid, which is a property of the product and must be
stated per target, how someone pays their bills follows them to whichever supplier is being
quoted.

On Luminus's four Comfy products the answer decides a loyalty discount instead
(`rewards_loyalty`, `resolve_loyalty` in `entry_answers.py`), which comes off the costs and is
owed to a customer of the contract alone. So the comparison page asks a household on one of
them, and not one that only has it quoted (`offers_direct_debit`): what a newcomer pays
never depends on it.

Not asked means un-answered: `_ask_direct_debit` pops `CONF_DIRECT_DEBIT` on a contract that
grants neither, the way `_after_contract` pops the settlement answer and
`_ask_professional` the VAT treatment. An entry set up before its product asked holds no
answer either, which the notice `direct_debit_unanswered` says and the comparison page asks.

### `green_option`: the green electricity option, where the card prices one

Schema `_green_option_schema` (`flow_schemas.py`), one box, gated on `offers_green_option`
(`providers/__init__.py`) reading `Contract.green_option`, set on Engie's two Dynamic
contracts and its pro Direct Online, and on Dots' two. Engie's cards print the option per
kWh beside the consumption formula or rates, "Option énergie verte", and Dots' in a footnote, "Optie Dynamic Green", "Afname groen" since January 2027; each reader
takes it into `SupplierSnapshot.green_option_eur_per_kwh` on the card's own basis. Its own step, after `direct_debit`, for the same reasons.

`resolve_green_option` (`providers/_green_option.py`) adds the figure to the dynamic leg's
base, or to every rate and formula base of a variable leg, when the household took it and
clears the field either way. It runs first in `_resolve_snapshot`, before the VAT steps, so
they move it with the base it joins, and it records the amount on the leg
(`green_option_base`) so a signing base typed over
the card's (`_manual_energy_leg`) keeps the option on top. `_green_option`
(`entry_answers.py`) requires both halves, the answer following the household onto a
comparison target whose card prices the option and nowhere else, and `_ask_green_option`
pops the answer on a contract that prices none. Unticked, the default, bills the card's
price without the option. The live check holds the flag and the parsed figure to each
other both ways (`_expect_green_option_registry`).

### `domicile`: whether someone is domiciled at a Flemish connection

Schema `_domicile_schema` (`flow_schemas.py`), one box, ticked by default, gated on
`asks_domicile` (`entry_answers.py`): Flanders, a supplier card that is neither
professional, social, the custom supplier nor a product sold to a connection nobody is
domiciled at (`Contract.non_domiciled`, `sold_without_domicile`: Engie Empty House, whose
card bills the "sans domicile" row). Only a natural person domiciled at the
connection is a residential customer for the Flemish energy fund, which is the figure the
residential cards print (0 since 2023); a second home, the common parts of a building or a
separate garage connection pays the non-residential rate. A professional card prints that
rate already, the social tariff exempts a protected customer either way, and the custom
supplier bills the fund its tax step takes. Its own step, after `green_option`, for the
reason the direct-debit box has one.

Unticked, `resolve_domicile` (`energy_fund.py`) sets `taxes.energy_fund_eur_per_month` to
the non-residential rate of the delivery month's year, read off the Flemish government's
tariff page (see [data-sources.md](data-sources.md#part-9-the-flemish-energy-fund-read-from-vlaanderenbe-energy_fundpy)),
and leaves the card's figure where that year has not been read. It runs in
`_resolve_snapshot` beside the direct-debit answer, so every cost path bills one figure;
`apply_vat` never touches the fund, so its place among the VAT steps does not matter.
`_domiciled` (`entry_answers.py`) asks the gate about the CARD IN HAND, so on the
comparison page the household's answer reaches a Flemish residential target and nowhere
else, a professional one keeping the rate it prints, save past the year of the last card
of one no longer sold, which takes the table's (`past_last_card`). `_ask_domicile` pops the answer where
the step is not asked. An Engie Empty House entry holds none and counts as nobody
domiciled (`_domicile_answer`), so its comparison quotes bill a residential target the
non-residential rate, while its own card bills its "sans domicile" row as printed. The
answer kept with a contract recorded before a switch is billed on that contract's days
(`_UNASKED_FACTS`, `contract_periods.py`), and `reads_energy_fund_table` reads the table
for it too, as it does for a professional product no longer sold.

### `meter`: type, narrowed by contract kind

Schema `_meter_schema` (`flow_schemas.py`). The key rule (`flow_schemas.py`):

- If contract kind is `dynamic`, `tou`, or `tou_impact`, the only option is
  `METER_DYNAMIC` and the default is `METER_DYNAMIC`.
- Otherwise the full `METER_TYPES` list applies (`mono`, `bi`, `dynamic`,
  `exclusive_night`; `const.py`) with `METER_MONO` as the fallback.

Why: dynamic/TOU/Impact contracts bill energy by quarter-hour or hour-of-day and
require a smart (SMR3) meter. Picking `bi` on a TOU contract would route
distribution through the bi-horaire DSO peak/offpeak split while the supplier still
billed energy by TOU slot, two billing modes that do not mix (`flow_schemas.py`
comment). `_contract_kind` (`flow_contracts.py`) resolves the kind from the
registry and returns `""` when the stored contract is no longer in the catalogue,
so a stale OptionsFlow entry still renders the meter step with a sensible default
rather than raising.

The option list is read through the EFFECTIVE kind, not the registered one: a Bolt
variable card settled per quarter-hour IS one of the smart-meter kinds, and offering
it a mono meter would bill a 15-minute energy leg against the bi-horaire distribution
split. The `settlement` step below is what answers that first.

A Flemish entry is also asked `CONF_ANALOG_METER`, a `BooleanSelector` off by
default, wherever `offers_analog_meter` (`snapshot_resolve.py`) holds for a meter
the form can pick: not on a contract only a digital meter carries. On the custom
supplier and the social tariff it is asked, their own network figures (typed on
the first, the CREG's on the second) still billed as they are
(`_resolve_analog_meter` skips their card): for the custom supplier's capacity
peak, and on both for the cards the comparison page quotes against them, the
social card having no capacity term at all. The box starts from
`analog_answer`, which on a social entry never asked is the answer of the
contract kept at its switch; Edit settings seeds it into the flow's data
(`_seed_data`, `config_flow.py`), so a switch away from the social tariff keeps
it rather than showing the box unticked. The step drops the
answer when the meter picked is one it does not hold for (a dynamic one, or after
a move out of Flanders), so it cannot come back into force unasked. A Flemish
entry that was analog, or holds a replacement day, keeps it unticked instead: a
day always follows a "not analog" answer, and a social entry holding none would
take the kept contract's again and ignore the day. What it
changes is in [pricing-model.md](pricing-model.md#capacity-tariff).

The answer is one per entry, so a box unticked once Fluvius has replaced the
meter, or left unticked by a household set up after it did, would bill every day
of the year on the digital meter. The flow therefore asks the day the meter was
replaced (`analog_replaced`) of a Flemish entry that is not analog: once where it
holds no answer, at setup and on the first edit of an entry stored before the
question existed, and again when the box goes from ticked to unticked, or when a
Flemish entry stored analog moves to a meter or contract only a digital meter
carries, where the box is not offered, a switch to a dynamic contract included;
it keeps it under `CONF_ANALOG_REPLACED`: the days before it bill as analog,
those from it on the digital meter
([pricing-model.md](pricing-model.md#analog-meters)), and the contract kept at
such a switch takes the day too (`replaced_meter_facts`). The step comes back on
every edit while the day held falls in this year or the last, to change it. A
blank answer clears it and is kept as `None`, so a meter digital all along, or a
box ticked by mistake, is not asked again. Ticking the box again drops the day
or the blank, and so does a move out of Flanders: another connection, none of
whose days were on the replaced meter, asked again if it comes back.

The `exclusive_night` meter is not a first-class branch of the wizard: per
`const.py`, a dedicated night circuit (electric water heater, night-storage
heater) is configured as a *second* config entry pointing at the exclusive-night
kWh sensor; the primary (day) meter stays mono/bi/dynamic. The night-circuit entry
gets its own unique id because that one meter type is appended to the key, so it no
longer collides with the household's main entry on the same
supplier:contract:region:dso tuple; see the unique-id note below.

### `dso_tariff_mode`: Wallonia-only DSO billing mode

Schema `_dso_tariff_mode_schema` (`flow_schemas.py`), default `DSO_MODE_BI_HORAIRE`.
Options are `DSO_TARIFF_MODES` = `simple | bi_horaire | impact` (`const.py`),
`translation_key="dso_tariff_mode"`.

Reached only when region is Wallonia (`_after_meter`, `flow_wizard.py`). Tarif
Impact is the CWaPE 3-band hour-of-day distribution tariff (PIC 17-22, MEDIUM 7-11
+ 22-1, ECO 1-7 + 11-17, per `strings.json`) and needs a smart meter. Outside
Wallonia only `simple`/`bi_horaire` are meaningful and the coordinator falls back
automatically when the DSO does not publish Impact rates (`const.py`), so the
step is skipped entirely (Brussels has only Sibelga, Flanders bills via the
capacity tariff; `flow_wizard.py` comment).

### `api_key`: ENTSO-E token for spot-indexed energy (required)

Schema `_api_key_schema` (`flow_schemas.py`), a `PASSWORD` text field holding the
stored key as a suggestion, and the keyless box (`CONF_KEYLESS_SPOTS`). Both are
`vol.Optional`: a ticked box with a blank key stores the keyless setting, drops any
stored key and moves on without asking ENTSO-E (the entry then fetches from
energy-charts and SMARD alone, see `docs/data-sources.md`). The box is stored only
when ticked (`_set_keyless`, `flow_wizard.py`), so an entry that never used it holds
nothing new. Reached
from `_after_dso_tariff_mode` when the contract kind is `dynamic` or
`spot_monthly` (both price off ENTSO-E spots — live per-slot for dynamic, monthly
mean for spot-monthly). The typed key is stripped, rejected outright when what is
left is empty, kept without asking ENTSO-E when it is the key already stored (every
options edit of a dynamic or spot-monthly entry walks through this step, and asking
again blocked every edit while ENTSO-E answered an exhausted quota, which reads as an
invalid key), and otherwise validated live against the ENTSO-E day-ahead endpoint
by `_validate_entsoe_key` (`flow_schemas.py`) before the flow proceeds:

- returns `None` on success,
- `"invalid_api_key"` when ENTSO-E returns 401, *and* on an HTTP 200 that comes
  back as an `Acknowledgement_MarketDocument` with no `TimeSeries`, which
  `parse_day_ahead_xml` also raises `EntsoeAuthError` for, unless it reads
  "No matching data",
- `"cannot_connect"` on transport/parse error, on that "No matching data"
  acknowledgement (a plain `EntsoeError`), and on a document that parses but
  covers none of the requested window.

The two outcomes are handled differently, because only one of them is the user's to
fix. `"invalid_api_key"` keeps the user on the form: ENTSO-E answered and refused the
token. `"cannot_connect"` diverts to the `api_key_unreachable` **menu**
(`flow_wizard.py`), which offers *Check the key again* and *Continue without
verifying*, in that order. ENTSO-E was unreachable for over a day at the end of August
2026 and nobody could add a contract meanwhile (discussion #77): while the platform is
down there is no way to tell a good key from a bad one, so blocking setup only punishes
the user for someone else's outage.

It is a menu rather than a silent pass because the user is choosing to finish setup on
a key nothing has verified, and that choice should be theirs and visible. Continuing
stores the key as typed; the coordinator validates it for real on the first refresh and
raises the existing `entsoe_auth_failed` Repairs card if it was wrong. A re-check that
comes back `"invalid_api_key"` returns to the form with that error rather than leaving
a *continue anyway* the user should not take. Both key steps share the path, so the
optional injection key behaves the same way.

The blank check comes first for that reason: while ENTSO-E is down *every* key
validates as `"cannot_connect"`, an empty one included, so without it the menu
would offer to store `""`. That is the one value nothing downstream recovers from.
`_fetch_spot_prices` (`coordinator_spots.py`) raises `ENTSO-E: missing API key`
before `fetch_day_ahead_or_fallback` is ever called when the keyless setting is off,
so an entry holding an empty key never reaches the keyless sources that a merely
*wrong* key would have been priced from until ENTSO-E came back to reject it. With the
box unticked the step answers `"empty_api_key"` itself and sends no request; the
message names the box as the other way through.

The validator queries a 24h window anchored on yesterday (`flow_schemas.py`). A
rejected token is answered HTTP 401, and an acknowledgement other than "No
matching data" is grouped with that refusal: it keeps the user on the form
instead of offering them the continue-anyway menu. "No matching data" says
nothing about the key, so it is grouped with the outage, which the BE bidding
zone, effectively never a full local day without publication, keeps rare. The
two error strings map to `config.error.invalid_api_key` /
`config.error.cannot_connect`, and the blank one to `config.error.empty_api_key`
(`strings.json`).

### `capacity`: Flanders capacity-tariff peak source

Schema `_capacity_schema` (`flow_schemas_meters.py`). Reached from `_after_api_key` or
`_after_dso_tariff_mode` when `bills_capacity` (`fees.py`) holds: a Flemish entry
whose meter is not an exclusive-night circuit (`flow_wizard.py`). Fluvius bills a
household with an exclusive-night meter one monthly peak, the highest
simultaneous sum of both meters' quarter-hour peaks, so the main entry carries it
and the night entry is billed none. Skipped on an analog meter too, which
Fluvius bills on the minimum peak.
Fields:

- `CONF_CAPACITY_MODE`: `sensor` (default) or `fixed`, `translation_key="capacity_mode"`.
- `CONF_CAPACITY_PEAK_SENSOR`: an `EntitySelector` restricted to
  `device_class=["power","apparent_power"]` (`flow_schemas.py`). The restriction
  is deliberate (issue #19): a kWh/unitless/temperature sensor would inflate the
  capacity bill. The coordinator already scales W/kW/VA/kVA, but cutting the long
  tail at the picker is the only guarantee the bug class cannot recur
  (`flow_schemas.py` comment).
- `CONF_CAPACITY_FIXED_KW`: a `DecimalSelector` text field (`flow_decimal.py`), 0-50 kW, default
  `capacity_floor_kw()` (`fluvius.py`), the minimum monthly peak Fluvius bills
  against as this year's tariff sheet states it (2.5 kW on every sheet from 2023 to
  2026), else the latest earlier sheet held, else `VREG_CAPACITY_FLOOR_KW`
  (`const.py`) before any sheet has been read.

Pre-fill: before rendering, `async_step_capacity` copies `self._data` and calls
`_apply_energy_manager_capacity_default` (`flow_prefill.py`), which tries two
sources in order. Only where the step is new to the entry: at install, or on an
edit that moves a stored entry the step did not apply to (outside Flanders, on an
exclusive-night circuit, or on an analog meter, whose peak Fluvius cannot measure)
onto one it does (`_stored_data`, `flow_wizard.py`): a household whose analog
meter was replaced is offered the new meter's peak sensor as at install. A Flemish entry that cleared its sensor had it picked again
on every later edit submitted as shown.

First `_dsmr_monthly_peak_sensor` looks for the meter's own monthly peak: a
registry entity on the `dsmr` platform whose `translation_key` is
`maximum_demand_current_month`, matched on the translation key rather than the
entity id because the user may rename the latter. That entity is what a Belgian
DSMR 5B meter publishes on the P1 port, and it is the highest quarter-hour
offtake of the month, i.e. exactly the quantity Fluvius bills. Preferring it
means the coordinator's hourly sampling cannot lose anything: the value is a
monthly maximum that only rises within a month, so reading it once an hour and
keeping the running max is lossless. Disabled entities are skipped, since they
never report a state.

Only when there is no such entity does the helper fall back to the Energy
dashboard walk: dashboard kWh grid source -> Riemann `integration` helper config
entry -> the helper's `source` (the kW sensor). That source is *instantaneous*
power, so the resulting peak is an hourly-sampled estimate of a quarter-hour
average rather than the billed figure; the config-flow description says so. The
fallback pre-fills `CONF_CAPACITY_PEAK_SENSOR` only when that source is a real power sensor
(device_class power/apparent_power, or unit W/kW/VA/kVA). It is skipped when the
user already picked a sensor, the energy component is not loaded, the dashboard
lists no grid import meter or several, or the consumption sensor is not a Riemann child (`flow_prefill.py`
comment). A non-power source is left blank so the device_class-filtered picker
forces a deliberate choice (issue #19 again, `flow_prefill.py`).

### `connection_power`: Brussels connection-power tier

Schema `_connection_power_schema` (`flow_schemas.py`), default
`DEFAULT_CONNECTION_KVA_TIER` = `le6` (`const.py`). Options are the eight
tiers of `CONNECTION_KVA_TIERS` (`const.py`), `le1_44` through `le13` for the
households on 13 kVA or less and `le18` through `gt56`
(`CONNECTION_KVA_TIERS_ABOVE_13`) for a 3x400 V / 25 A connection with a heat pump
or a charger, `translation_key="connection_kva_tier"`. Reached from
`_before_solar` when region is Brussels (`flow_wizard.py`). Brussels bills a
Brugel OSP (Obligations de Service Public) annual fee scaled by contractual
connection power, so the tier is asked before solar. Every band the card prints
is offered, not just the four at or below 13 kVA: a 3x400 V / 25 A residential
connection is 17,3 kVA, and the same answer also picks Sibelga's power term,
which bands at the same line (`fees.py`). The key is matched against the
parsed OSP table (`const.py`). Other regions have no such fee and go
straight to solar (`flow_wizard.py` comment).

### `solar`: inverter kVA + regime

Schema `_solar_schema` (`flow_schemas_meters.py`). Fields:

- `CONF_SOLAR_KVA`: `DecimalSelector` text field, 0-50, default 0.0 (0 means no
  panels, no prosumer cost; `const.py`). With the compensation regime the step
  refuses 0 (`compensation_kva_missing` on `solar_kva`, via
  `compensation_lacks_kva` in `fees.py`): that regime bills the prosumer fee per
  kVA, and leaving the pre-filled 0 in place dropped it from every cost path in
  silence. An entry saved before the check gets the Repairs card of the same
  name.
- `CONF_SOLAR_REGIME`: `translation_key="solar_regime"`, options built from
  `SOLAR_REGIMES` (`const.py`) with a region filter.
- `CONF_DOUBLE_FLOW_METER`: `BooleanSelector`, default off, present only where
  the compensation regime is on offer (Wallonia). Says the meter counts draw
  and injection apart, which is what makes CWaPE bill the network on the gross
  draws under the article 81 cap (`bills_gross_network`, `fees.py`; see
  [pricing-model.md](pricing-model.md#prosumer-term)). Asked, not inferred: an
  injection sensor in Home Assistant can come from the inverter rather than
  the DSO meter.

The region filter (`flow_schemas.py`): `SOLAR_REGIME_COMPENSATION` is offered
only when `CONF_REGION == REGION_WALLONIA`. Compensation ("terugdraaiende teller" /
net-metering, "compteur qui tourne a l'envers") is Walloon-only: that meter pays
the prosumer tariff and no capacity tariff, so offering it in Flanders would
double-count the Flemish capaciteitstarief. Outside Wallonia only `none` and
`injection` apply. If the stored regime is not in the filtered list (for example a
compensation entry re-edited after switching region away from Wallonia), the default
falls back to `SOLAR_REGIME_NONE` (`const.py`).

### `injection_api_key`: optional ENTSO-E token for an index-linked leg

Schema is inline (`flow_wizard.py`), an *optional* `PASSWORD` field. The gate is
`_needs_optional_api_key` (`flow_wizard.py`), which is true when the contract's
kind has no key step of its own (dynamic or spot-monthly energy collects one on
`api_key`) and either:

1. `_contract_is_month_indexed(supplier, contract)` is true: the contract's ENERGY
   is indexed on the delivery month's mean and its card prints an earlier month's figure
   (`Contract.month_indexed_energy`; the README's
   [ENTSO-E key section](../README.md#getting-an-entso-e-api-key) lists the
   contracts). Offered on EVERY solar regime, since the key
   is what lets `_month_indexed_leg` bill the running month on its own mean; or
2. `CONF_SOLAR_REGIME == SOLAR_REGIME_INJECTION` and
   `_contract_has_spot_injection(supplier, contract)` is true; or
3. the expert custom supplier's fixed mode on the injection regime with a
   feed-in formula (`CUSTOM_INJECTION_MODE_FORMULA`), which settles on the
   delivery month's mean (`providers/custom.py`). No registry flag says so, so
   the step is asked from `custom_injection` and continues to `custom_dso`
   (`_after_injection_key`). With no day-ahead source that feed-in is never
   credited.

The step keeps its historical id, which is what the translations are keyed on.

`_contract_has_spot_injection` (`flow_contracts.py`) reads the registry's
`Contract.spot_indexed_injection` flag (`providers/_rates.py`). That flag marks a
non-dynamic product whose *feed-in* is index-linked while the energy leg fetches no
spots, which is most of the static range across a dozen suppliers: the energy is
priced without a spot but the feed-in credit needs the day-ahead curve, per hour or
as a delivery-month mean. Unlike the required `api_key`
step, this one is skippable (`flow_schemas.py` docstring): submitting blank pops
`CONF_API_KEY` and continues to `meters` (`custom_dso` for the custom supplier), with the keyless box stored as answered.
With neither, a feed-in price settled per slot, or the custom supplier's formula, stays unavailable until a key is
added or the box ticked through Edit settings, and a leg indexed on the
month at the index the card's figure was printed at until a later card settles the closed month
or quarter where the supplier prints the index it closed at. A typed key is
validated by `_validate_entsoe_key` the same way as the dynamic step (`flow_schemas.py`),
except the one already stored, which is kept without asking ENTSO-E so an edit of
another setting does not fail while it is down.

The step is offered whether or not a key is stored, with the stored one as a
suggestion rather than a default (a default is re-injected on a blank submit, so
it could never be removed). It is the only place these contracts take a key, and
it used to be skipped once one was stored: a key ENTSO-E later rejected could
not be replaced, while the `entsoe_auth_failed` Repairs card sends the user to
the options to do exactly that.

### `meters`: cumulative kWh sensors (current-year cost)

Schema `_meters_schema` (`flow_schemas_meters.py`). All six fields are optional
`EntitySelector`s restricted to `device_class="energy"` (`flow_schemas.py`) so a
power/temperature/unitless sensor cannot be read as raw kWh. A stored entity id is
rendered as a `description={"suggested_value": ...}`, never a `default`: ha-form
omits a blanked selector from `user_input` entirely and voluptuous re-injects a
default, so a wired sensor came straight back and could not be unwired. The step
handler pops any of `_METER_SENSOR_KEYS` missing from `user_input`, which is what
actually clears one. The capacity-peak picker uses the same shape. There are two
wirings per side, both feeding the `current_year_cost` computation:

| Wiring | Keys | Behaviour |
| --- | --- | --- |
| Day/night registers | `CONF_DAY_CONSUMPTION_KWH`, `CONF_NIGHT_CONSUMPTION_KWH`, `CONF_DAY_INJECTION_KWH`, `CONF_NIGHT_INJECTION_KWH` | Used as-is; exact from the start, no warm-up |
| Single cumulative totals | `CONF_CONSUMPTION_KWH`, `CONF_INJECTION_KWH` | On a bi-hourly or dynamic meter each day's total is split into day and night by binning the recorder's hourly statistics on the entry's day start (`_recorder_daily_band_ratio`, `meter_daily.py`); a day those statistics cannot split takes the share of hours the entry's day/night schedule puts in each band (`_default_band_ratio_for`). Nothing is persisted, the split is read back from the recorder on every walk; a mono meter puts the whole day in the day band |

When both are filled for the same side, the day/night registers win (more accurate;
`flow_schemas.py`) while they report whole: the total stands in for a pair that cannot be billed whole, a dead, frozen or late half or halves reporting different periods (`_total_stands_in`, `meter_faults.py`). Each side (consumption, injection) is resolved independently,
so the user can mix one side as registers and the other as a total
(`strings.json`). All three resolvers enforce that precedence:
`_kwh_sensor_ids` (daily path plus diagnostics), `_hourly_consumption_sensors`
and `_hourly_injection_sensors` (hourly path plus backfill). The hourly pair
used to check the totals sensor first, so a user with both wirings was billed
off a different meter depending on their contract kind and the two figures
drifted apart.

Energy-dashboard defaults: `async_step_meters` copies `self._data` and calls
`_apply_energy_manager_defaults` (`flow_prefill.py`) before rendering, but only
at install (`_stored_data` is None, `flow_wizard.py`) and only when *none* of
the six keys is already set (`flow_schemas.py`). On an edit the fields hold what
the household chose, and one that cleared them all had the dashboard's sensors
wired back by any later edit submitted as shown.
`_energy_grid_stats` collects the dashboard's grid import (`stat_energy_from`)
and export (`stat_energy_to`) statistic ids from every storage shape: the
unified one Home Assistant 2026.3 migrated to (one grid source per connection,
either field possibly None), the legacy `flow_from` / `flow_to` lists, and the
one 2027.1 migrated to, which keeps the unified fields but lists the sources
under `sources` instead of `energy_sources` and stores a grid connection as
`resource: electricity` with `type: meter` instead of `type: grid`. A
side is pre-filled only when the dashboard lists exactly one id for it and that
id starts with `sensor.` (`_entity_stat`): a P1 meter wired as tariff 1 and
tariff 2 registers would otherwise put one register in the totals field, and a
recorder-only statistic id would render as a broken `EntitySelector` default. For each side it then tries
`_utility_meter_day_night_children` (`flow_prefill.py`) to also pre-fill the
day/night registers from a `utility_meter` helper rooted at the same source. That
helper:

- checks UI-configured `utility_meter` config entries (source + tariffs in options),
  and YAML-configured helpers, whose children publish their tariff but not the
  source: that is read from the meter's settings, which `utility_meter` keeps in
  `hass.data` with the children it made, under its own `DATA_UTILITY` key, read
  only once `utility_meter` is set up: before that it holds no meter, and
  importing its keys would load the whole package from disk on the event loop,
- classifies each tariff name via `_classify_tariff` (`flow_prefill.py`), which
  tokenizes on `_-`/whitespace and matches English/French/Dutch day/night tokens
  (`peak/day/jour/dag/piek` vs `night/nuit/nacht/dal`, plus a contiguous `offpeak`
  special-case),
- bails to `{}` on any ambiguity (a name carrying both a day and a night token, or
  two children mapping to the same slot), because a wrong day/night pick mis-bills
  the year cost (`flow_schemas.py` comment),
- resolves each classified tariff of a UI helper to its child by matching the registry unique id
  **exactly** against `f"{entry_id}_{tariff}"`, the shape HA's `utility_meter`
  builds. It used to test `endswith(f"_{tariff}")`, which binds the wrong child
  whenever one tariff name ends with another across an underscore: with the common
  `["off_peak", "peak"]` pair, `<entry>_off_peak` also ends with "_peak", so the day
  slot took the off-peak register and night kWh got billed at the day rate. As a
  backstop it also refuses a result where both slots resolved to the same entity.

Anything pre-filled stays editable (`strings.json`).

## Validation and rejection rules

| Rule | Where | Reason |
| --- | --- | --- |
| Supplier has no contract in region -> form error `supplier_region_unavailable` on the supplier field | `flow_contracts.py` (`_region_mismatch_error`) | Judged on the step where both are picked, so the options flow keeps every other edit |
| Dynamic/TOU/Impact contract forces `METER_DYNAMIC` | `flow_schemas.py` | Smart meter required; mixing bi-horaire network with TOU energy mis-bills |
| `dso_tariff_mode` (incl. Impact) only in Wallonia | `flow_wizard.py` | Impact is CWaPE-only; other regions bill differently |
| `capacity` step only in Flanders, never on an exclusive-night circuit | `flow_wizard.py` | Only Flanders has the capaciteitstarief, and Fluvius bills a night circuit's quarter-hours with the main meter's |
| `connection_power` step only in Brussels | `flow_wizard.py` | Only Brussels charges the Brugel OSP fee |
| Compensation regime only in Wallonia | `flow_schemas.py` | Avoids double-counting the Flemish capacity tariff |
| Peak sensor restricted to power/apparent_power | `flow_schemas.py` | Issue #19: a kWh sensor would inflate the capacity bill |
| kWh sensors restricted to device_class energy | `flow_schemas.py` | A non-energy sensor would be read as raw kWh |
| ENTSO-E key validated live before finalize | `flow_wizard.py` | Prevents finalizing an entry that fails on first refresh |
| Duplicate (supplier, contract, region, dso) tuple rejected | `config_flow.py` | Two coordinators on the same tuple double-poll the supplier |
| A typed figure that is not digits with one decimal comma or point (and a minus where negative is allowed), or falls outside its field's bounds -> form error `invalid_number`, the form back as typed, a box left blank staying blank rather than taking back the stored value its schema suggests; a whole kWh volume that is a NaN -> the same error, its field showing what it held | `flow_decimal.py` (`reads_decimals` on `signed_rate`, `capacity`, `solar`, `professional` and the four `custom_*` steps, `read_decimals` on `compare_solar`) | A browser's number field refuses the decimal comma Belgian cards print, or sends it on as empty, so every figure is a text field (`DecimalSelector`) carrying the bounds its number box had; a blanked one is dropped, as ha-form left out a blanked number box, and a stored one is shown without the exponent `str()` gives a small figure (`decimal_text`). The volumes stay number fields, whose bounds a NaN passes: the frontend sends none, a script calling the flow may |

Note on partial register-pair wiring: every one of the six kWh fields is
`vol.Optional`, but the meters step refuses a day/night pair with only one half
filled when no totals sensor covers that side (`_incomplete_register_pairs`,
`flow_schemas_meters.py`, error `register_pair_incomplete` on the night field).
A totals sensor rescues the pair, as it does in the coordinator, and the injection
side is checked only with a solar regime, since it is read only then.

All three billing paths share one predicate for that rule,
`_partial_register_pair` (`energy_meters.py`). Only the static per-day path used to
enforce it: the hourly path (TOU / Impact / dynamic / exclusive-night) and the
backfill resolved each side independently and bailed only when BOTH were empty, so
a half-wired consumption pair collapsed to "no consumption sensors" while a wired
injection sensor kept crediting. That billed the feed-in credit against zero
consumption and drove the YTD negative instead of resting on the fees-only floor.

### Unique id and duplicate rejection

The unique id is built by `_unique_id_for` (`config_flow.py`): the string
`supplier:contract:region:dso`, **plus the meter for an exclusive-night circuit**.
On install, `BePricesConfigFlow._after_meter` (`config_flow.py`) sets it after
the meter step and calls `_abort_if_unique_id_configured`; the same tuple already
running its own coordinator would double-poll the supplier and break shared-snapshot
dedup. The OptionsFlow enforces the same at finalize (`config_flow.py`): if the
edited key differs from the entry's current unique id, it scans other `DOMAIN`
entries and aborts `already_configured` on a collision. Setting the id on install
also aborts `already_in_progress` while another setup holding the same key is still
open (Home Assistant's `async_set_unique_id` checks the flows in progress): one in
another window, tab or device, or one left open in a window closed since, which
Home Assistant keeps until it restarts. The abort strings are
`config.abort.supplier_region_unavailable` / `already_configured` /
`already_in_progress`.

Only the exclusive-night meter extends the key, for a reason worth keeping straight.
That circuit is a whole-entry meter type, so the docs tell the user to add it as a
second entry — but a household has one contract on one DSO, so that second entry
carried the identical tuple and **always** aborted: the documented setup could not be
performed at all. Appending just that one meter unblocks it while the standard meters
keep claiming the exact string existing entries were created with, so an existing
entry still matches and a real duplicate is still caught, and two night circuits on
one tuple still collide with each other. It does not reintroduce the double poll
either: the snapshot, archive and spot caches are shared per
(supplier, contract, region) across entries. Install and edit **must** build the key
through the same helper, or editing a night-circuit entry computes the plain tuple,
finds the main entry holding exactly that, and aborts.

### Defaults selection pattern

Every schema builder follows the same "default only if still valid" pattern so a
stale stored value never renders as an invalid pre-selection:

- `_contract_schema` defaults `CONF_CONTRACT` only if it is in the region-filtered
  id set (`flow_schemas.py`).
- `_dso_schema` defaults `CONF_DSO` only if it is a valid slug for the region
  (`flow_schemas.py`).
- `_meter_schema` clears the default when the stored meter is not in the
  kind-narrowed option list (`flow_schemas.py`).
- `_solar_schema` falls back to `none` when the stored regime is filtered out
  (`flow_schemas.py`).

## Options flow

`BePricesOptionsFlow` (`config_flow.py`) opens on `async_step_init`
(`config_flow.py`) with a menu (`async_show_menu`) of four items, one more while
a switch is recorded in the running year, one more on an entry billed the
Flemish capacity charge, another when its peak is read off a sensor, another
when that sensor is a DSMR meter's monthly peak, and one more on an Eneco entry:

| Menu option | Step | Effect |
| --- | --- | --- |
| `edit` | `async_step_edit` (`config_flow.py`) | Re-run the whole step chain pre-filled, save back to `entry.data` |
| `switch` | `async_step_switch` (`config_flow.py`) | Record a supplier switch, then re-run the chain for the new contract; the switch path below |
| `remove_switch` | `async_step_remove_switch` (`config_flow.py`) | Only offered while a switch is recorded in the running year (`_removable_switch`, `flow_switch.py`): one from an earlier year is a real, settled change, still read for a new customer's credit, for the meter a social-tariff entry that never answered the analog box was on, for the energy fund table, by a backfill reaching into that year and by the actions and checks that price nothing before it. Names the last one and, on submit, puts the entry back as it stood before it was recorded (`_remove_last_switch`, `flow_switch.py`). Only an empty answer is a submit (`_confirmed`), not the menu choice sent twice. Aborts `no_switch_recorded` if there is none this year |
| `compare` | `async_step_compare` (`compare_flow.py`) | One-off quote against another supplier; nothing saved |
| `compare_all` | `async_step_compare_all` (`compare_sweep_flow.py`) | Rank every candidate card for the household; the ranking branch below |
| `reset_monthly_peak` | `async_step_reset_monthly_peak` (`config_flow.py`) | Only offered where `bills_capacity` (`fees.py`) holds. Names how many monthly peaks are banked and, on submit, calls `reset_monthly_peak` (`coordinator_peak.py`) and aborts `monthly_peak_reset`. Only an empty answer is a submit (`_confirmed`), not the menu choice sent twice. Aborts `compare_all_entry_reloading` while the entry has no coordinator. It replaces the diagnostic button any user could press: the options flow is for administrators only |
| `load_monthly_peaks` | `async_step_load_monthly_peaks` (`config_flow.py`) | Only offered where `_loads_monthly_peaks` holds: `bills_capacity`, sensor mode, not `analog_meter`, and a peak sensor that is the dsmr integration's `maximum_demand_current_month` entity (`reads_dsmr_monthly_peak`, `peak_statistics.py`). Lists what `recorded_peaks` (`coordinator_peak.py`) finds for the closed months with none banked and, on submit, calls `bank_recorded_peaks` and aborts `monthly_peaks_loaded`. Only an empty answer is a submit (`_confirmed`), not the menu choice sent twice. Aborts `monthly_peaks_unreadable` when the recorder does not answer, `no_recorded_peaks` when there is nothing to add, and `compare_all_entry_reloading` while the entry has no coordinator |
| `import_monthly_peaks` | `async_step_import_monthly_peaks` (`config_flow.py`) | Only offered where `_measures_peak` holds: `bills_capacity`, sensor mode, not `analog_meter`. Uploads the monthly peaks CSV of Mijn Fluvius, `CONF_PEAK_EXPORT`, read in the executor by `read_uploaded_export` (`peak_export.py`); a file it refuses shows the form again with `peak_export_unreadable`, `peak_export_connections`, `peak_export_conflict` or `peak_export_upload`. Aborts `compare_all_entry_reloading` while the entry has no coordinator. Nothing of the file but the peaks is kept |
| `confirm_monthly_peaks` | `async_step_confirm_monthly_peaks` (`config_flow.py`) | Lists the months to add or change and those the file has no peak for; on submit calls `bank_recorded_peaks` with `replace` on the months it listed and aborts `monthly_peaks_imported`. Shown again until an empty answer comes (`_confirmed`), so when the flow is reopened or the upload is sent twice. Aborts `no_exported_peaks` when `bankable_peaks` (`coordinator_peak.py`) finds nothing new or different, and `compare_all_entry_reloading` while the entry has no coordinator |
| `bill` | `async_step_bill` (`config_flow.py`) | Only offered on an Eneco entry. Picks the eneco_be integration's Last yearly bill sensor, `CONF_ENECO_BILL`, held to a last bill sensor of an electricity meter on submit (`_not_a_bill`, `flow_schemas_meters.py`), or clears it; saves straight back to `entry.data`. It creates the `bill_check` sensor (`bill_check.py`). The meters step drops it on an entry that leaves Eneco |

Menu labels live in `options.step.init.menu_options` (`strings.json`).

### Switch path

`async_step_switch` asks `CONF_SWITCH_DATE`, the first day the new contract
supplied, and, where the contract being left asks how the household pays
(`asks_direct_debit`) and the entry was set up before it did, `CONF_DIRECT_DEBIT`
(`_switch_schema`): the answer goes into the settings kept for that contract, which
nothing asks about once it is left, and pre-fills the new one's. It asks `CONF_RENEWED`
too, whether the contract left was a renewal, where that changes what it can still owe of its
standing charge (`_asks_renewed`, `flow_switch.py`): a term that counts from the day the
household took the product, or came to the supplier, cannot count from a renewal's start date.
It is not asked where a recorded switch falls on the start date: the contract before it is
known, unless its card was typed (`SUPPLIER_CUSTOM`) and the household named the same supplier
for it (`CONF_CUSTOM_SUPPLIER`) or none. Nor is it
asked for a later contract's sake: where only the next product of the same supplier charges
its new customers, their term counts from the start date of the first as it stands.
The answer stays with the contract left; removing the switch drops it, to be asked again.
`_validate_switch_date` (`flow_switch.py`) refuses a date
of an earlier year, whose bill is closed, a date after today, one not after the
last switch recorded, and one on or before the start date of the contract being
left, which cannot end before it began (`switch_date_outside_year`, `switch_date_before_last`,
`switch_date_before_start`). A switch on 1 January leaves the contract before it
no day this year: `previous_periods` prices nothing of it, and it is kept for what
the new contract is owed, since a customer of its supplier earns no new customer's
credit (`_resolve_new_customer_credit`, `snapshot_resolve.py`). `_record_switch`
(`flow_switch.py`) then appends `{"until": <date>, "data": <the settings as
they stand>}` to `CONF_PREVIOUS_CONTRACTS`, dropping the records of earlier years
but those the contract held into this year depends on (`records_behind`,
`contract_periods.py`): the last, which says who supplied the household before
it, or every contract held with its supplier until then (`renewed_contracts`), since
a loyalty discount counts from the first it renews and a new customer's months from
the first of all. On the social tariff every record is kept, for the day the household
goes back to its supplier's own products. It moves `CONF_CONTRACT_START_DATE` to the switch date and pops what
belonged to the old contract: its tariff card month, the signing-day box
(`CONF_SIGNED_ON_CARD_DATE`), a typed signing rate, yearly fee and welcome discount (`_MANUAL_RATE_KEYS`), its end
date, `CONF_RENEWED`, the supplier a typed card named (`CONF_CUSTOM_SUPPLIER`) and
`CONF_YTD_FROM_CONTRACT_START`, which would leave the earlier contract out of the year. The copy kept for the
contract left still holds that box and its start date, and `previous_periods`
(`contract_periods.py`) starts its days there, so a household whose first
contract began mid-year still bills nothing before it. The step then hands off to
`_async_entry_step`, so the chain runs pre-filled exactly as on the edit path
and `_finalize` saves the lot. The whole settings are kept rather than the
contract keys alone, so the old contract is priced on exactly what was
configured for it, meter, sensors and regime included. Pricing is in
`contract_periods.py`; see [coordinator.md](coordinator.md).

Because the kept copy is the whole settings as they stood, it is also the way
back. `async_step_remove_switch` shows the last record's date and contract and,
on submit, `_remove_last_switch` makes that copy the entry's settings again,
keeping the records before it. Five settings are not taken from the copy:
`CONF_RENEWED` is dropped,
the Flemish day hours and the card archive box are always the entry's
(`_ENTRY_FACTS`, `_with_entry_facts`), a question added after the switch was
recorded (`_UNASKED_FACTS`, the double-flow box) keeps the entry's answer
(`_unasked_facts`, `contract_periods.py`), the same answers the earlier
contract's period reads while the switch stands, and the analog meter's
replacement day, or its blank answer, is the entry's where the copy holds none
and the contract put back is not analog. That last one even on a copy that
answered the box unticked, whose period does not read the day while the switch
stands: the day is the connection's. A copy ticked analog takes a day through
`replaced_meter_facts`, the box unticked with it, and is put back as it was
after a blank. It is the only way to correct a switch date:
`_validate_switch_date` refuses a new switch on or before the last one, and
recording one would keep the contract set up since as the one left. An entry
already set up for its new contract before the switch step existed has to be
edited back to the old contract first, then the switch recorded, then the new
contract picked again; README.md says so.

### Edit path

`async_step_edit` seeds `self._data = {**config_entry.data, **config_entry.options}`
(`config_flow.py`) so every downstream schema pre-fills from the live entry,
then shows the same supplier/region form as the install flow's first step
(`_async_entry_step`, `flow_wizard.py`, under the step id `edit`), whose submit
hands off to `async_step_contract`, joining the exact same shared chain as the
install flow. Because supplier/region/contract/DSO are all editable, the live
choices are re-read on each render: `_supplier_options`, `_contracts_for`,
`_region_dso_options` all query the registry and `DSO_CHOICES` fresh, so a supplier
that added or dropped a product since install shows the current catalogue. The
kind-dependent meter narrowing and every region branch re-evaluate against the
edited values, so changing region from Flanders to Wallonia mid-edit drops the
capacity step and adds the `dso_tariff_mode` step on the next pass.

A move to another supplier or region also leaves the old contract's dates
behind. The entry step drops the stored start date, tariff card month, end date
and `CONF_YTD_FROM_CONTRACT_START` while they still hold the stored values
(`_drop_left_contract_answers`, `flow_switch.py`), so the contract step offers
them empty, as `_record_switch` does for a switch. Pre-filled, they were
submitted as the new contract's own, and the card month put it on the card of
the month the old contract was signed, which a newly typed start date does not
override (`_tariff_card_month`, `signing_month.py`). A supply that began in an earlier
year cannot be recorded as a switch, so this path is how that change is made. Only a
value still equal to the stored one goes, so the start date a switch has just
moved to the switch day stays. So does a stored start date on the day of the
last switch recorded this year (`_removable_switch`): it is when the contract
after that switch began, whichever supplier an edit correcting the switch picks,
while one on a switch from an earlier year belongs to a settled contract and
goes. Another contract of the same supplier and region
is only known once the contract step is submitted: when it comes back with the
stored card month as shown (`_carried_card_month`, `flow_switch.py`), the step
is re-shown with `card_date_of_other_contract` and the box empty, and what is
submitted then is taken as typed, the same month included. The month is set
aside meanwhile (`_left_card_month`, `flow_wizard.py`): picking the stored
contract back with the box left empty shows it again, without the error, to
keep or to remove with the other dates (`remove_dates`, which also forgets the
month set aside).

`_finalize` (`config_flow.py`):

1. Recomputes the unique id from the edited tuple and aborts `already_configured`
   on collision with another entry (`config_flow.py`).
2. Computes the new title via `_entry_title` (`config_flow.py`),
   `"<supplier label> - <contract label> (<Region>)"`, but only when the entry's
   title still equals the one `_entry_title` gives for its stored settings. A
   title the user renamed the entry to is kept as it is.
3. Skips the write entirely when nothing changed. The no-op check compares against
   the *merged* `{**data, **options}` (`config_flow.py`), not `entry.data`
   alone; `self._data` was seeded from that merge, so comparing against
   `entry.data` would never match for an entry that already carried options and
   would force a needless reload on every re-edit. When unchanged in data, title,
   and unique id, the write is skipped so HA's update listener does not tear down
   entities and the warmed snapshot for no benefit (`config_flow.py` comment).
4. Otherwise calls `async_update_entry(data=self._data, options={}, title=...,
   unique_id=...)`: values persist to `entry.data`, stale options are discarded, a
   generated title and the unique id refresh. It returns `async_create_entry(title="", data={})`,
   the OptionsFlow idiom for "I already wrote the entry myself".

Reconfigure vs re-add: there is no separate `async_step_reconfigure`; editing an
existing entry through the options `edit` path *is* the reconfigure surface, and it
mutates `entry.data` in place (same entry id, entities preserved unless supplier/
contract/region/DSO changed enough to force a reload via the update listener).
Adding a brand new entry from scratch goes through `BePricesConfigFlow` and is
rejected as a duplicate if it collides with an existing tuple; the message tells the
user to edit the existing entry instead (`strings.json`).

### Compare path (one-off quote, nothing saved)

The compare branch (`compare_flow.py` onward) walks `compare -> compare_contract
-> (compare_settlement) -> (compare_direct_debit) -> compare_meter -> compare_solar
-> (compare_api_key) -> compare_result` and exits
via `async_abort`, so it creates no entry and writes no options. Region, DSO and
peak stay fixed to the current entry so the quote is apples-to-apples;
supplier, contract, (for static targets) meter, the DSO tariff mode and the
solar regime vary.

The meter override applies to the TARGET side only: it is a billing mode the
quoted contract can differ on. So does the DSO tariff mode, and for one product
family it is not optional: a `tou_impact` card carries three CWaPE band rates
and no mono/bi structure at all, so the band schedule prices its energy whatever
the household is on, while the network leg and the Walloon terme fixe follow the
mode. Quoting such a target on the household's own bi-horaire settings therefore
banded the energy, billed the network off the standard jour/nuit columns and
charged a fixed term the incitative tariff does not have. The target side is
forced to `DSO_MODE_IMPACT` for that kind, mirroring what `_after_meter` already
does at install, and it rides the `_QuoteEntry` proxy rather than a parameter
because the fee leg and the year-to-date engine both read the mode straight off
`entry.data`. The gate is the registered kind, which leaves `totalenergies_impact`
out on purpose: it is registered `variable` and its impact bands are read only in
impact mode, so a household on the standard configuration quoting it still bills
the target's network leg off the jour/nuit columns, worth about EUR 29/yr on a bi
meter and EUR 113 on a mono one. It is left un-forced for the reason
`_IMPACT_DEFAULT_CONTRACTS` gives (`flow_schemas.py`): that card states only
that a communicating digital meter is required, so a holder on the standard
configuration genuinely exists and forcing would under-bill them by the same
amount in the other direction. The install flow pre-selects the mode for it and
lets the user say otherwise; the compare flow has no step to ask, so it does not
decide. The solar regime override applies to BOTH sides,
because the regime belongs to the grid connection rather than to the supplier, so
two suppliers at one address are necessarily on the same one. That symmetry is
also why it barely moves `delta_annual`, and why the result page prints the user's
own contract priced both ways inside `{solar_note}`: with both sides moving
together the printed supplier delta barely shifts, so without that clause the
question "what does leaving compensation cost me" would have no direct answer on
the page. The clause predates the picker offering the user's own contract
(`e2a52af`); picking yourself is now a second route to the same number, and the
table below is the authority on what the picker excludes. Picked, the own
contract is priced as the contract held rather than as a new signer: the target
card is spliced with the same signing-cohort legs as the own side
(`_cohort_legs`), and it carries what is left of the household's own first-year
welcome credit and its loyalty discount (`_own_credits`, on the signing card)
instead of the credit the card grants a customer signing today, so a quote that
changes nothing reads zero.

A quoted card is resolved like the entry's own, by one helper for the page and
every ranking row (`_resolve_quoted`, `compare_household.py`), which first reads
this year's network sheet for a card that prices another year
(`ensure_delivery_year_sheet`): a December card still quoted in January bills
the new year's network once that sheet is read (`network_year.py`), and the tick
reads it for the entry's own card alone, so a supplier late with its January
card was quoted on the old year's grid. The sheet a product reads whatever its card,
since some of them print an earlier year's table (`ensure_custom_network`), is asked for
the card quoted and not for the contract the entry holds. Each reader keeps the sheet per
area and year, so a ranking reads it once.

A card billed on the delivery month's or quarter's index prints a rate worked at
an earlier one's. The own side is spliced onto the running one
(`_month_indexed_leg`, `cohort_legs.py`), and any other contract's energy is put on
it by the same reader, `month_index_leg`, on the page and in the ranking alike
(`_on_running_month`, `compare_household.py`): both sides of a delta are then of one
month. It holds only where the page's day-ahead covers every day of the period so far
(`_spots_cover`), read from the page's one fetch of the month or the quarter
(`_page_month`); short of a day, or with no source at all, the printed rate stands
and the note names it (`_card_caveats`). It also stands where the own side is itself
on a printed rate, an entry with no source on such a card, whatever key is typed on
the page: moved alone, a candidate on the very same card read a year dearer. The feed-in
is still read off the card before the move (`raw_snapshot`), since Cociter credits it
per hour beside a monthly energy.

A Bolt variable card is billed on the month's own register indices instead
(`month_registers.py`), its energy off the load curve and its feed-in off the solar one,
as the page holds them (`_quote_registers`). For a home that sells its export a quote
takes both or neither (`_day_ahead_for`, `compare_household.py`): where one of the two is
not held its proxy is given no day-ahead source (`day_ahead`, `_quote_entry`), so the whole
card stays at the quarter it prints, `_on_running_month` leaves it there, and the note and
the `NO PROFILE` tag say so (`_index_gaps`, `compare_spots.py`). Rebuilt on the load curve
alone, its energy stood on December 2026's index beside a feed-in at the third quarter's.
Beside an own contract on such a card, as configured, the candidates follow the own side
instead (`_quoted_whole`): its sensors keep the month's energy beside the feed-in printed,
and so do the other Bolt cards. The contract quoted as configured keeps the entry's own
source, as its own side does.
A key typed on the page, or its keyless box, is such a card's source like a stored one,
on the page and in the ranking alike, unless the own side stays at a printed rate as
above. The proxy says it by the keyless setting and never carries the key, which stays in
the page's answers. The year to date of such a card reads its day-ahead from the first
day of the quarter of the month before (`quoted_year`): no month of a quarter settles
before the next quarter's card.

The year to date of another contract is the walk the `current_year_cost` sensor takes, on
that contract's own card and index of every month, or nothing (`quoted_year`,
`compare_year.py`). A closed month is billed on its archived card at the value a later card
settled it at, and where none did on the month's own index, as the running month is on the
current card: `_cohort_legs` hands the walk the leg `month_index_leg` makes of the card,
whatever source the entry has. Before the walk each month is asked for its card
(`archived_months_present`) and for what its index is read off (`_index_held`): the
day-ahead of its hours for a card billed on the spot, of every day of the month or the
quarter so far for an indexed one, and the Synergrid curve the card names; the feed-in's
too, for a household that sells its export. The first month short of one leaves the figure
out with the reason (`year_gaps`, `YTD_NO_CARD` and `YTD_NO_INDEX`, `year_gaps.py`), and no
card is read past it: the running month goes first, on the card at hand, since each closed
month's is a file to fetch, for some sixty rows in a ranking, and the load curve, which can
take every month's card to name, goes last. A month on a
stand-in card, or on the rate its card printed at an earlier index, still makes a figure:
on 23 December 2026 the ComfyFlex cards read 79 EUR low that way and Eneco's Power Flex
11 EUR high. The days come from the coordinator's cache (`held_day_ahead`). For a card
indexed on the month or the quarter the page's own fetch is laid over them (`_page_month`),
from the month before the running one: what that one settled at is on the card after it,
which a supplier publishes some days into the month. A card billed on the price of each hour
takes every day of the year, so the fetch is made for it only where these months are the ones
still lacking: in January and February, or beside a cache that holds the others.

The own contract quoted on its own settlement skips the questions, on another meter or regime
too, and is billed as its sensor bills it, stand-ins included, so a quote that changes nothing
reads zero. It skips them for the days it was held: the ones before a recorded switch to it
are nothing its sensor billed, and are asked about like another contract's.

Under compensation both sides spread the net on the household's load curve
(`_load_shape`). A home on another regime holds none, so with compensation picked on the
page it is taken from the installation (`_what_if_load_shape`, `compare_inputs.py`), and
without one both figures are left out with `YTD_NO_INDEX`: as metered, the net was up to
39 EUR out. A compensation entry without its curve has its own year as its sensor bills it,
with the note, and no other contract's, whatever the installation holds.

The own year is the sensor's figure (`own_year`), so it is walked first and judged after
(`billed_gap`, `year_gaps.py`). Short of a day or more, by the walk's own counts
(`left_off`), it is left out with the reason: days of a month whose card has no rate to bill
them at, hours of energy or export the entry holds no day-ahead price for, or days of export
on a typed formula of the month's index with none. A few hours are ones the exchange
published no price for, cents of a year. Otherwise it is shown, and the
note says where a month of it is on another month's card or at another index than its own,
which the same questions tell: a home with no day-ahead source is billed there at the rate
its card prints, 29 EUR a year over the real index on ComfyFlex in December 2026. The
feed-in counts only where these days exported some, so a home that sells nothing yet has its
year whatever its card credits. The contracts held before a recorded switch are judged the
same way when they are priced (`PricedPeriod.gap` and `short`, `contract_periods.py`) and the
year lacks what any of them lacks: one billed on the card of the contract that came after it
is said, and one short of a day or without a price leaves the year out. A year that cannot be
made at all says a card is missing, as another contract's does.

A solar regime picked on the page is one no sensor bills. A home on compensation holds no
day-ahead for a feed-in it does not sell, so with the injection tariff picked its own year
stood at the figures its cards print beside a year fetched for the contract quoted, and a
contract quoted on itself did not cost what it costs. `_year_rows` reads `_quoted_day_ahead`
once and hands it to both sides, the contracts held before a switch included, and the own
note leaves the sensor out (`billed`). The own feed-in of the yearly bill takes the page's
source the same way (`_credit_month_spot_for`, `compare_spots.py`). The tick loads no curve
for a regime it does not bill, so a Bolt variable contract of the household's own is then
resolved as a quoted card is (`_own_card`, `compare_household.py`), on the curves the
installation holds and whole at the quarter it prints without them: on the tick's curves
its feed-in stood at the quarter before's beside December 2026's energy. The energy does not move
with the regime: with no source of the entry's own it stays at the rate each card prints,
and the note says so (`reprices`, `year_gaps.py`).

Neither year is shown where the recorder did not answer for a meter while these were
walked, or where none runs (`noting_failed_reads`), and the note says that once: an
unanswered read reads as a meter that measured nothing, and put the household's year at
291,69 EUR of fees where it had cost 1186,95.

### The ranking branch

`_SweepStepsMixin` (`compare_sweep_flow.py`) is a separate branch reached from the
last menu entry. It subclasses `_CompareStepsMixin` because it reuses
`_resolve_household` and the live-validated key prompt; only the menu entry and
the steps are separate. `_sweep_candidates` (`flow_contracts.py`) narrows to
the entry's own `KIND_GROUP`, region and professional segment, and drops the
entry's own contract - the opposite of the one-to-one picker, which keeps it on
purpose. It also drops what the household cannot sign: a product sold in the
region to the supplier's existing customers alone
(`Contract.existing_customers`), and one sold where nobody is domiciled
(`Contract.non_domiciled`) unless the entry says so, as only one in Flanders can
(`asks_domicile`). The one-to-one page quotes both. An empty cell aborts
`compare_all_no_alternatives`, which is an answer rather than a failure: a
Brussels `tou` household has exactly one slot contract in the region and it is
theirs.

The pricing itself is not in the flow. `_SweepEngine` (`compare_engine.py`)
holds only an entry, a hass and the dialog's what-if overrides, which is
everything `_resolve_household` (`compare_household.py`), `_sweep_own_row`
(`compare_engine.py`) and `_sweep_one` (`compare_engine.py`) ever read
off the flow they used to live on. That is what lets a sweep run with nobody
watching. Faking a flow object would work today, since `OptionsFlow.config_entry`
resolves through the handler, but it would tie a scheduled job to flow-manager
internals that move between Home Assistant releases.

`build_sweep` (`compare_engine.py`) resolves the cell for both callers, so
the dialog and the schedule never drift on which contracts count. It returns
the abort reason as a string rather than raising, because the dialog turns
that into an abort and the scheduled run into a log line.

#### The scheduled ranking

Opt-in per entry (`CONF_DAILY_COMPARE`, default off), a box on the `meters`
step. The box after it, `CONF_CARD_ARCHIVE` (default on), is the one
opt-out of the same step: it keeps the entry from asking the card archive for
anything: a past month the supplier no longer serves, a card to stand in for one
that cannot be read, and the VAT, excise, energy fund and network figures it keeps.
Those are the only calls the integration makes to GitHub. `_archive_allowed`
(`snapshot_months.py`) reads it, and a caller with no entry in hand keeps the
default. Those months are then priced on the current card, as they were before
the archive existed, but for one whose card the entry held as it ended
(`_file_ended_card`, `coordinator_snapshot.py`). The last box,
`CONF_EV_HOME_CHARGING_RATE` (default off), creates the
`ev_home_charging_rate` sensor and is the only thing that lets the entry
contact creg.be: the tick fetches the CREG's file only for an entry that
ticked it (`creg_ev.py`). The Eneco bill is not asked here: it has its own
options menu item, `bill`, and this step drops a stored one when the entry
is no longer on Eneco.
 `async_run_daily_compare` (`compare_sweep_flow.py`) drives
`run_full_sweep` (`compare_engine.py`) and parks the result on
`coordinator.daily_compare`, which is all the delivery the sensor needs: it is
a `CoordinatorEntity`, so setting the attribute and calling
`async_update_listeners` is the whole path, with no dispatcher. The time
listener in `__init__.py` is a callback that starts the sweep as a background
task of the entry, so an unload or a reload cancels a sweep still running; a
coroutine listener runs as a task Home Assistant owns, which an unload leaves
alone.

Three things differ from the dialog's sweep, all for the same reason - nobody
is watching:

- **No budget and no skipping.** `COMPARE_SWEEP_BUDGET_S` exists because a
  progress bar is on screen. Stopping early on a schedule would publish a
  ranking whose cheapest row is only the cheapest that *fitted*.
- **Sequential, not gathered.** Every supplier at once is a burst on as
  many servers to save minutes nobody is waiting through, and the listing
  memo only pays off when candidates sharing a listing page run adjacently.
- **Failures are swallowed and logged.** A supplier that changed its site
  overnight must not take the entry down; the sensor keeps the previous
  answer and timestamps it.

The time of day is `crc32` of the entry id over `DAILY_COMPARE_WINDOW_MINUTES`,
the same spreading the midnight rebuild uses, salted so an entry does not land
on a time correlated with its rollover second. Derived rather than randomised
each day: an install that runs at a different time every day cannot be
reasoned about when it fails.

A minute that falls before the day's first tick has priced waits for it
(`_priced_since`, `__init__.py`): the midnight rebuild runs 15 to 59 seconds
into the day, and one entry in 1408 ranks at 00:00, where on 1 January its own
row carried December's excise beside other contracts on January's, 11,13 EUR a
year at 3500 kWh. `coordinator.priced_day` is the day the last tick that asked
for the card and priced on it began, set once it has, so neither a tick still
fetching nor the month's 23:59 close counts. The wait ends after three hours,
past the rebuild and two hourly ticks, and the ranking then runs on the card in
hand. An entry with Home Assistant's polling off does not wait at all.

Cheap in the steady state. Seventeen of the twenty-one suppliers publish a
freshness probe, including the two slowest cards, so a day on which nothing
was republished costs a handful of conditional requests rather than the minutes
of fetching a cold sweep costs; cards move about monthly. No figure is pinned
here on purpose: the last one was measured before a supplier joined the sweep
and nothing re-measures it. What the sweep reserves per supplier is
`SupplierExtractor.sweep_cost_s`, which is derivable and is what orders the
rows.

| Step | Method | Notes |
| --- | --- | --- |
| `compare_all` | `compare_sweep_flow.py` | Resolves the cell through `build_sweep`. When the entry ranks on a schedule and a result is stored, jumps straight to the result step: the wait disappears rather than moving |
| `compare_all_progress` | `compare_sweep_flow.py` | One `asyncio.Task` per candidate. HA re-renders a progress step only when the step returns a new result, and a step only returns when its task finishes, so one task for the whole sweep could never move the counter. The live task is re-shown before a new one is created, because the flow manager re-enters the step on every frontend poll |
| `compare_all_result` | `compare_sweep_flow.py` | One `{ranking}` token carrying the whole table, headed by the volume it is priced on and, when the card the contract was signed on could not be read, by the fact that the own row is priced without it (`_ranking_basis`, stored with a daily ranking as `DailyCompare.basis`), plus the opt-in for the year-to-date pass. A row tagged `OCR` was priced off the archive's reading of a card published as images; a row tagged `NO DIRECT DEBIT` (`direct_debit_assumed`) is priced as not paying by direct debit, because its card rewards direct debit and the entry holds no answer; a row tagged `NO FEED-IN` holds no feed-in credit for a household that sells its export (a card printing no feed-in price its contract may pay, or a per-slot one short of a full year of day-ahead and export, `_feed_in_left_out`), and one line under the table says so; a row tagged `NO PROFILE` (`profile_missing`) is priced without the Synergrid profile its card's index is weighted by, which the dialog never downloads, and it has its line too; a row marked `~` (`provisional`, `compare_engine._provisional`) is priced on a value its month or quarter may still move, an index not settled yet or a running month mean (a feed-in index only for a household that sells its export on the injection tariff), and it has its line too. A row billed at the day-ahead price of each hour (`dynamic`) holds the prices of the day of the ranking for a year, and one line under the table says so. A household with no day-ahead source gets one line instead of a tag on most rows: every feed-in indexed on a month is credited at the index the month's card was printed at (said when a row carries `day_ahead_missing`), naming the own contract only when its own row carries it, and the one-off note only when the own side's feed-in is one of them. The own side reads the entry's own source alone, as its sensor does, so with a key typed on the page only the own contract can be at that index, and the line then says so of it alone. The one-off quote's `{card_note}` names the profile gaps per side and leg, says that line once for the page, and says each caveat once when both sides are the same card. A stored ranking dates itself, offers the year-to-date pass only when the scheduled run left no row with a year-to-date figure, and offers `refresh`, which clears the rows and the resolved household and sweeps live, own row included, then offers the year-to-date pass again on the rows just priced; nothing is reported pending, since the scheduled run skipped nothing. A live sweep that ran out of time offers `refresh` too, with a new budget: the cards already read come from the shared cache |
| `compare_all_ytd` | `compare_sweep_flow.py` | Second pass, now a thin wrapper: the pass itself is `_SweepEngine.fill_ytd_column`, so the nightly sweep runs the same one. It runs as one task behind a progress step (`progress.pricing_year`), since with the months' cards not cached it reads several hundred of them. Every row is priced by the walk the one-off quote's year to date takes (`quoted_year`, `compare_year.py`), on the contract's own card and index of each month of the window, or comes back with what it lacks (`RankedRow.ytd_gap`), which the table prints as a tag, `NO CARD` or `NO INDEX`, with one line under it. A closed month's card counts as held when an archive answered it (`archived_months_present`, which counts the months after a withdrawn product's last card as held, since that card bills them for good, `after_last_card`); the running month is priced on the current card whether or not the supplier also answers it by date (Mega never does, Eneco does from the first). The day-ahead is the coordinator's cache, read once for the pass (`held_day_ahead`). The cache of an entry with no day-ahead source that does not cover the window, from the first day of the quarter it opens in, counts as empty (`_keyless_stale_spots`, `compare_inputs.py`): such an entry restores none, so what it holds is the year of a contract it held earlier, fetched with that contract's key, and nothing brings it up to date. The household's own row reads its own day-ahead (`own_day_ahead`, `spot_stats.py`), which is what its current_year_cost sensor bills on: the cache, or none for an entry with no source. It is shown as the sensor bills it, and a line under the table says so when a month of it took another month's card or another month's index; it is left out, with its tag, where the sensor's own bill is short of a day or more of energy or feed-in (`own_year`, `compare_year.py`). After a recorded supplier switch the own walk starts on the switch day and the earlier contracts' own pricing is added to it (`previous_as_quoted`), while a candidate replays every month of the window on its own cards. Where an earlier contract read other meter sensors, or ran on a meter of the other kind, no candidate has a figure (`YTD_METERS`) and one line says so. A meter read the recorder did not answer stops the pass, and every row is left without a figure (`YTD_UNREAD`): such a read reads as a meter that measured nothing. One line says so, and the box to run the pass is offered again, on a stored ranking too. The window opens on the first day the year was billed (`billed_from`), not on the entry's own window start, so an earlier contract that billed from its own start date does not leave the candidates months the own row never covered |

| `compare` | `compare_flow.py` | Supplier picker via `_compare_supplier_options` (`compare_flow.py`): suppliers with at least one contract on sale in the user's region **and the entry's own segment**, the entry's own contract counting even when withdrawn (`own`, passed to `_contracts_for` as `keep=`), so its supplier stays listed for the own what-if when that is all it still sells (DATS 24), excluding the expert `custom` supplier, the social tariff, which follows a protected status rather than a choice, and any supplier leaving the market. Aborts `compare_no_alternative` if none |
| `compare_contract` | `compare_flow.py` | Contract picker via `_compare_contract_schema` (`compare_flow.py`), spans static and dynamic kinds but never crosses the residential/professional line: a pro card is published ex-VAT and bands the excise by annual volume, so `_resolve_snapshot` grosses it at the entry's own rate and the row is neither what the household would pay nor a contract it could sign. The entry's segment is `_entry_is_professional` (`flow_contracts.py`): the registry's flag for a card, the tax step's Business contract box (`CONF_CUSTOM_PROFESSIONAL`) on the expert custom supplier, which has no card for the registry to describe. Such an entry is never asked `CONF_INCLUDE_VAT`, so `_include_vat` (`entry_answers.py`) reads its tax step instead: a 0 `CONF_CUSTOM_VAT_RATE` with the Business contract box ticked quotes a card printed excluding VAT without it, and any other answer with it, since a household types 0 for figures entered VAT-inclusive and pays VAT on Ecopower's cards, which print a household's prices excluding it. On the user's own supplier it lists their own contract too, withdrawn or not, so the meter and solar steps after it can quote that same contract on another meter or regime. Aborts `compare_no_alternative` when nothing remains |
| `compare_settlement` | `compare_flow.py` | Shown when `offers_quarter_hourly` (`providers/__init__.py`) says the target card can settle per quarter-hour (Bolt's variable family and Frank Energie's dynamic tiers): which settlement to quote the TARGET on. Defaulted from the household's own answer only where the target is a card of the household's own supplier and its own contract offers the same choice, since the settlement is an arrangement with the supplier; read off the entry for another supplier it would quote a Bolt card per quarter-hour because the user happens to be on Frank's quarter-hourly settlement |
| `compare_direct_debit` | `compare_flow.py` | Shown when the entry holds no answer and either side of the quote prices one (`_direct_debit_asked_for`): the target, where `offers_direct_debit` says some of its cards price a direct-debit payer differently (Mega's ristourne cards, EnergyVision Groene stroom / Brusol), this month's or an earlier one of the year to date, or the household's own contract, where `asks_direct_debit` says it asks and the entry was set up before it did. The step names the target where it does, else the own contract. The answer goes to the target, the household's own side and the contract as configured beside a what-if, through the `direct_debit` override of `_quote_entry` (`compare_inputs.py`), so all are quoted as if it were stored and only a card that prices it moves; the contracts held before keep their own (`previous_as_quoted`). The ranking cannot ask, so it prices such a row as not paying by direct debit and tags it `NO DIRECT DEBIT` |
| `compare_meter` | `compare_flow.py` | Only for static targets; dynamic/TOU/TOU-Impact targets are forced to `METER_DYNAMIC` and skip the step (`const.py`) |
| `compare_solar` | `compare_flow.py` | What-if solar regime via `_compare_solar_schema` (`flow_schemas_meters.py`), narrowed to the region by the shared `_regime_options` (`flow_schemas_meters.py`). Skipped for an entry with no solar. Reached from both exits of `compare_meter`, so a dynamic target gets it too |
| `compare_api_key` | `compare_flow.py` | Shown when `_after_compare_meter` (`compare_flow.py`) finds the quote needs spot data the entry lacks: a spot-priced target (`SPOT_PRICED_CONTRACT_KINDS` - dynamic per slot, spot-monthly on the delivery month's mean), a target whose energy bills its month's or quarter's index (`_contract_is_month_indexed`, as `_needs_optional_api_key` asks an entry on it), or (injection regime) a spot-indexed-injection contract on *either* side. `_sweep_start` (`compare_sweep_flow.py`) asks once for a ranking where any candidate is one of these. Key used only for the quote, not saved. The step also carries the keyless box, which fetches the quote's day-ahead without a key, for that quote only. Not shown when the entry holds a key or the keyless setting (`spots_available`). Skippable like `injection_api_key`: a blank submission asks ENTSO-E nothing and goes straight on, since a quote is a one-off and every reader of the key falls back to the entry's own with `or` |
| `compare_unread` | `compare_flow.py` | In place of `compare_result`, `compare_all_progress` or `compare_all_ytd` while the recorder does not answer for a wired meter (`MetersUnreadError`, raised by `read_household`, `compare_engine.py`). An empty form: submit runs that step again (`_ask_again`) with every answer given kept |
| `compare_result` | `compare_flow.py` | Renders a side-by-side annual + YTD estimate via `_build_compare_placeholders` (`compare_placeholders.py`); submit aborts `compare_done`. Each side is priced on the spot its own energy shape bills. A dynamic leg is linear in the spot, so its year bills the year's prices weighted by what the household draws, which one or two days do not give: it is priced on the closed days of day-ahead held for the past year, each hour weighted by the household's own consumption in it (`_draw_year_spot`, `compare_inputs.py`, the rule `_credit_year` sets for export), once a full year of both is held, and on the mean of the fetched day-ahead window weighted by the household's hourly shape until then; its feed-in follows it onto the past year of export where one is held (`year_basis`, `_compare_injection_credit`). A spot-monthly leg is priced on the DELIVERY MONTH's mean, which is the flat rate it actually bills, held for the year. `{card_note}` says which of these each priced side holds (`_day_ahead_note`, `compare_table.py`). The ranking keeps the window for a dynamic row (`_resolve_household` without `year_basis`): its month-indexed rows are priced on the running month, and a year beside a month would set rows of one table on different prices. A static card's per-slot feed-in credit is quoted on the closed days of day-ahead the entry holds for the past year, each hour weighted by the household's own export in it (`_credit_year`, `compare_inputs.py`), the window the projection credits it on, once a full year of both is held; short of that it is left out, as the projection leaves it out, and the solar note names it, since the day-ahead window in front of the page moved a year of export by hundreds of euro from one day to the next. The daily ranking prices it the same way. The year-to-date rows are the ranking's (`_year_rows`): the own one as the `current_year_cost` sensor prices it, on the entry's own day-ahead, and the quoted one on its own card and index of each month (`quoted_year`, `compare_year.py`), or a dash with the reason in `{card_note}`. The page fetches a year of day-ahead only for a feed-in that follows the spot per slot (`_quoted_day_ahead`), never for a spot-priced side, whose year then has a figure only where the entry's own cache covers the window, as it does on an entry that is spot-priced itself |

The quoted supplier's freshly fetched card is resolved through
`snapshot_resolve._resolve_snapshot`, the same helper the live path uses, so it gets
**both** per-entry transforms: `apply_vat` and `resolve_excise_band`. It previously
called `apply_vat` alone, which priced a banded professional card at its first
excise tier however much the household uses (1,421 c€/kWh instead of 1,139 at
60 000 kWh/yr, about 169 EUR/yr) while the user's own side, coming off the
coordinator, was fully resolved — a comparison biased against the alternative.
Anything that turns a parsed card into a priced one belongs in that helper, not
inlined at a call site.

That fetch is forced, so it fails once a withdrawn product's file is gone (Eneco
Zon & Wind Vast answers 404 from its November 2026 card), while the picker still
offers that product for the entry's own what-if and the coordinator keeps pricing
the card it holds. When the quoted contract is the entry's own and neither the
fetch nor the page-image fallback gives a card, the coordinator's card as parsed
(`parsed_snapshot`) stands in and is resolved the same way, so the page prices
it as the own side and the ranking's own row do. With no card held the page
names the failure.

The compare-meter narrowing mirrors the install `_meter_schema` exactly (dynamic/
tou/tou_impact all require a smart meter; `flow_schemas.py` comment). The
compare result never mutates coordinator state: both places that borrow the
historical spot walk run it on `_detached_spot_view` (`compare_inputs.py`), a
shallow copy of the coordinator holding its own copies of `_historical_spots`,
`_historical_spot_quarters`, `_complete_spot_days`, `_quarter_grid_days` and
`_spot_day_retry_at`, so the tick that runs on the same loop while the page
fetches a year of day-ahead keeps reading, saving and extending its own caches,
and nothing the page fetched is persisted. All five go into the copy because
the walk decides what to fetch from all of them: a day listed in the
completeness set counts as fully present without consulting the dicts, so an
isolated view with the coordinator's set would skip every day it had already
walked, the grid set is persisted, and a retry marker left by one dialog's
failed fetch would hold the next dialog back from the same days. The lock is
shared, so the page still waits for a walk the coordinator has in progress.
Saving the caches, emptying them for the fetch and putting them back after
it, which this replaced, left a tick in that window billing current_year_cost
without its per-slot feed-in credit and threw away what the coordinator's own
walk added meanwhile. The month-mean borrow merges
(`compare_spots.py`). The year-to-date one (`_quoted_day_ahead`,
`compare_placeholders.py`) runs for a feed-in that follows the spot per slot
where the days held do not cover the window, with the key typed on the page or
the entry's own. It asks for the missing days alone, or for every day where
those held are an earlier contract's on an entry with no source of its own
(`_keyless_stale_spots`), so a day that contract's key failed on is asked for
again. What it fetches is laid over the days held and used where the two cover
the window: a fetch that stops short counts as none, so no part of the export
goes uncredited in silence.
With no key typed the target reads a stale cache as none, as the ranking's
candidates do, so a feed-in that follows the spot per slot leaves its year to
date out. The household's own row never reads
what the page fetched: it is priced on the entry's own day-ahead, none for an
entry with no source, whatever was typed, since its current_year_cost sensor
bills on it (`own_year`, `compare_year.py`), and it is left out where a day or
more of it needs prices the entry does not hold; its annual feed-in
credit likewise stays at the index the card was printed at (`compare_spots.py`). The month-mean
borrow starts empty rather than from such an entry's stale cache
(`_keyless_stale_spots`), which can only be an earlier contract's days.
The builder is in two halves: `_resolve_household` (`compare_household.py`) resolves everything that does not depend on which contract is being quoted -- the meter reads, the recorder walk, the measured hour shapes, the day-ahead window and the means read off it (`_household_spots`, `compare_spots.py`) -- and returns a `_HouseholdQuote` (`compare_inputs.py`); the rest of `_build_compare_placeholders` (`compare_placeholders.py`) is the target side, recomputed per contract. The household half is O(1) in the number of contracts compared, which is what makes quoting more than one affordable. Placeholder
tokens map to `options.step.compare_result.description` (`strings.json`), which
references `{current_annual}`, `{delta_ytd}`, the ASCII bar charts
`{annual_chart}`/`{ytd_chart}`, `{card_note}` (per-side caveats about what a card
does not print, built by `_card_caveats`), and so on; `_build_compare_placeholders` always
populates every token so HA never renders a raw `{token}`. While the entry has no
coordinator (mid-reload) it returns `None` and the step aborts with
`compare_all_entry_reloading`, the reason the ranking already used.

Both pages resolve the household through `read_household` (`compare_engine.py`), which
raises `MetersUnreadError` where any read behind it failed: the volumes of the day, the
hours a card with more than one rate is weighed on, either side of the meter. A busy
recorder answers with nothing, which priced a home of 3.263 kWh on the 3.500 kWh default
with no feed-in, 2.098 EUR a year for 996, and told it to wire the sensors it has. The
`compare_unread` step says the recorder did not answer and asks again; the household is not
kept, so a ranking stored overnight keeps its rows and its volume. The capacity peak is the
coordinator's and is not read here. A Home Assistant that runs no recorder
(`recorder_loaded`) would be asked for ever, so it is quoted on the default, and
`{consumption_source}` and `{solar_note}` say that nothing was read from the wired sensors.

No placeholder carries a slug: the meter the target is quoted on is said in the
template's own words (the one picked on `compare_meter`, or the digital meter a
dynamic or time-of-use contract forces), as the ranking leaves out its region and
group. A few tokens still carry English prose in every language, on purpose: the
flow cannot know which language the reader's frontend renders, and a template
cannot branch on a value. They are `{consumption_source}` (where the yearly volume
came from, with its day count, built by `_volume_of` in `compare_quote.py` or by
`_resolve_household`), `{solar_note}`, `{card_note}`, `{error}`, `{ranking}` (the
notes under the table and the reason on an unpriced row) and, for a contract
quoted against itself, the labels of `{annual_chart}` and `{ytd_chart}`. Each is a
variable, figure-bearing explanation rather than a fixed label, so translating it
would mean a template per case.

## strings.json and translations

Every step id, field key, selector option, abort reason, and error code the flow
emits has a matching entry under `config.step.*` / `config.abort.*` / `config.error.*`
(install) and `options.step.*` / `options.abort.*` / `options.error.*` (options) in
`strings.json`. The wizard steps run in both flows, so each error they raise is
under both `config.error` and `options.error`; only the errors of options-only
steps (the switch, the Eneco bill, the what-if volumes) and of an edit (a start
before a recorded switch, a card month carried over from the contract left) are
under `options.error` alone (`_OPTIONS_ONLY_ERRORS`, `tests/test_coordinator_helpers.py`). The correspondence:

| Flow surface | strings.json path |
| --- | --- |
| `step_id="user"` + fields | `config.step.user` (`strings.json`) |
| Each `async_step_<x>` | `config.step.<x>` (title, description, `data.<CONF>`) |
| `errors[CONF_API_KEY]="invalid_api_key"` | `config.error.invalid_api_key` (`strings.json`) |
| `errors[CONF_API_KEY]="empty_api_key"` | `config.error.empty_api_key` (`strings.json`) |
| `async_abort(reason="...")` | `config.abort.<reason>` (`strings.json`) |
| `translation_key=` on a selector | `selector.<key>.options.*` (`strings.json`) |
| Options menu + every options step | `options.step.*` (`strings.json`) |

The `translation_key` selectors (`region`, `capacity_mode`, `meter`,
`day_hours`, `dso_tariff_mode`, `connection_kva_tier`, `solar_regime`,
`custom_injection_mode`) resolve their option
labels from `selector.<key>.options` (`strings.json`), not from the raw enum
values; the compare step's supplier picker carries its labels on the options
themselves. The options-flow steps reuse the
config-flow strings through `[%key:component::be_electricity_prices::config::step::...%]`
references (for example `options.step.edit.title` -> `config.step.user.title`,
`strings.json`), so the same text is not duplicated.

`translations/en.json` is the compiled/expanded form of `strings.json`: identical
except that the `[%key:...%]` cross-references in the options section are resolved to
their literal English text (verified by diffing the two files; the only differences
are the expanded key references). The `de.json`, `fr.json`, and `nl.json` files
mirror the same key structure with translated values. When you add or rename a step,
field, selector option, abort reason, or error code in `flow_wizard.py` or `config_flow.py`, add the
matching key to `strings.json` and to all four translation files (`en/de/fr/nl`),
keeping the option enums (meter types, regimes, tariff modes, kVA tiers) in lockstep
with `const.py`.
