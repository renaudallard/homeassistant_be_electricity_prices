# Architecture

This document is the big-picture map of the Belgian Electricity Prices integration: what it
computes, how its modules divide the work, the domain model it encodes (region, DSO sub-area,
supplier, contract, meter, plus the orthogonal DSO tariff mode and solar regime), and the
end-to-end path a value travels from a supplier's published tariff card to a Home Assistant
sensor. It is written for contributors who know Python and Home Assistant but not this codebase
or Belgian electricity billing. Read it first, then dive into the per-area docs it links.

Related deep-dive docs:

- [glossary.md](glossary.md): Belgian-energy and HA vocabulary used throughout.
- [coordinator.md](coordinator.md): the refresh lifecycle, caching, and data dict in full.
- [pricing-model.md](pricing-model.md): `compute_breakdown`, the tax, injection, and capacity math.
- [provider-framework.md](provider-framework.md): the extractor protocol, dataclasses, and registry.
- [config-flow.md](config-flow.md): the config and options wizard.
- [data-sources.md](data-sources.md): the ENTSO-E spot client, recorder backfill, the Synergrid profiles and the CREG home charging rate.
- [entities.md](entities.md): sensors, the binary sensor, services, diagnostics, i18n.
- [ci-and-testing.md](ci-and-testing.md): the live-check harness, test suite, and CI workflows.
- Per-supplier notes live under [providers/](providers/) (one file per extractor).

## What the integration does

The integration exposes the true all-in residential price paid for electricity in Belgium, as a
single EUR/kWh value per price slot, plus a solar injection (feed-in) credit. A Belgian bill is
not one number from one party: it fuses three independently sourced inputs.

1. The supplier energy formula, fetched live from that supplier's own published tariff card (a
   PDF, an HTML listing, or a small API), never hardcoded. See `const.py`
   ("No prices live here") and `providers/base.py` ("No SUPPLIER EUR values live in Python source").
2. The DSO (distribution grid operator) network and capacity overlay, parsed from the same card
   for the sub-area the user selected.
3. Federal and regional taxes and levies, and, for solar, the injection tariff.

The headline formula the coordinator builds for each slot is:

```
all_in = (energy + distribution + transport + levies) x (1 + VAT)
```

The design rule that shapes the whole codebase: no EUR value is ever stored in Python source.
Every rate comes from a live fetch of a supplier's card. Adding a supplier is therefore a
self-contained task, one new module plus a registry line, and the test suite is fixture-driven
against real card samples rather than hardcoded numbers.

### Home Assistant metadata

From `manifest.json`:

| Key | Value | Why it matters |
| --- | --- | --- |
| `domain` | `be_electricity_prices` | Config-entry namespace and service prefix; also the `DOMAIN` constant (`const.py`). |
| `name` | Belgian Electricity Prices | Display name. |
| `integration_type` | `service` | It provides derived data (prices), not a physical device. |
| `iot_class` | `cloud_polling` | It polls remote cards and ENTSO-E on a timer, no push. |
| `config_flow` | `true` | Set up entirely through the UI wizard (`config_flow.py`). |
| `requirements` | `pypdf>=6.21.2`, `pdfplumber>=0.11.9`, `defusedxml>=0.7`, `pyxlsb>=1.0.3` | PDF parsing (pypdf, pdfplumber) for tariff cards; pdfplumber 0.11.9 pins a pdfminer.six (20251230) that reads its CMaps as JSON, where 0.11.0 to 0.11.7 pin one that unpickles whatever file a card's font names, wherever it lies, and 0.11.8 one that still unpickles, from its own folders; pypdf 6.7.1 is the first that maps at most 100 000 codes for a font, which the decode bound counts once the map is built, and its text extraction loads its fonts through `Font.from_font_resource` (from 6.6.0), which the bound counts too, wherever the release keeps its font module (`pypdf.generic._font` from 6.20.0). 6.20.0 is the first release whose plain text the Belvus, Aspiravi and Eneco readers are written for: below it Belvus's energy price check, Aspiravi's Belpex row and an Eneco June 2025 heading are not found. The manifest asks for the floor the gas integration does: Home Assistant upgrades a requirement inside the running process, so had electricity loaded an older pypdf, adding gas would upgrade it under the modules already imported, and gas's config flow fails to import until a restart. defusedxml to parse the ENTSO-E XML and the Synergrid SPP workbook safely; pyxlsb to read Synergrid's binary RLP workbooks, 2026's and earlier (`synergrid_rlp.py`). |
| `after_dependencies` | `energy`, `file_upload`, `recorder`, `utility_meter` | The integration writes cost statistics into the recorder and plugs into the Energy dashboard, and the setup flow reads a YAML utility_meter's settings to pre-fill the meter sensors, and the options flow takes an uploaded file, but it must not hard-require any of them, so they load first when present. |
| `version` | `2027.1.7` | Manifest version. CI auto-tags and publishes a release when this bumps on `main`. |

Home Assistant 2026.2.3 or newer is the declared minimum (README, `hacs.json`):
the release the test suite runs on (`requirements-dev.txt`), which
`tests/test_manifest.py` holds the three to.

## The module map

Every Python module in `custom_components/be_electricity_prices/`. Paths in this table are
relative to that package directory.

| Module | Responsibility |
| --- | --- |
| `__init__.py` | Integration entry point. Registers domain services once at `async_setup`, sets up and tears down each config entry (`async_setup_entry` / `async_unload_entry` / `async_remove_entry`), and owns the slot-boundary push and one-shot backfill scheduling. |
| `services.py` | The `refresh`, `cheapest_window`, `most_expensive_window`, `backfill_statistics`, `bill_cost` and `energy_rate` service handlers `async_setup` registers, and the window helpers behind the two window services. |
| `energy_rate.py` | The `energy_rate` action: the energy price of each month per register, walked hour by hour as the year-to-date prices it and weighted on the load profile where a register's price moves, for a supplier's coming bill to be projected with. |
| `bill_cost.py` | The `bill_cost` action: what the meters recorded over a closed run of days cost, as one window of the year-to-date walk, for a supplier's bill to be held against. |
| `bill_check.py` | The unit prices of an Eneco bill, read off the eneco_be integration's last bill sensor, held against this entry's own for the same days (`check_bill`), and the `BillCheckSensor` that shows it. |
| `coordinator.py` | The `DataUpdateCoordinator` subclass. Owns `__init__`, the framework hook `_async_update_data` and the forced refresh; the mixins it is composed from, and the `_ProfilesMixin` that `_SpotsMixin` mixes in, carry the rest of the class, and the leaf modules under them are plain functions the tick calls. |
| `coordinator_data.py` | `CoordinatorData`, the record every sensor reads, and the year and month window helpers that say which day a running total started from. A leaf, so a mixin that builds one can import it. |
| `coordinator_tick.py` | `_TickMixin`: one update tick start to finish, assembling `CoordinatorData` from what the two mixins below return. |
| `coordinator_prices.py` | `_PricesMixin`: the tick's day-ahead curve, profiles and month means, the per-slot price table, the feed-in leg, and the background fills of the year's spots and the profiles that the first tick defers so setup fits Home Assistant's stage-2 budget. |
| `coordinator_costs.py` | `_CostsMixin`: the year and month to date, the projections and the year end, the background fill of the archived month cards, and the pricing of earlier contracts. |
| `coordinator_persist.py` | `_PersistMixin`: what the entry keeps in its Store between restarts and how each row is re-checked against the schema version and the clock before it is trusted. |
| `coordinator_snapshot.py` | `_SnapshotMixin`: the snapshot fetch / freshness state machine. Probe, TTL, the shared cross-entry cache and its adoption, and the negative-fetch cache. |
| `coordinator_meters.py` | `_MeterReadsMixin`: the daily meter reads behind the yearly volume (`_ensure_annual_volume`) and the meters the register Repairs card names (`_find_meter_faults`). |
| `coordinator_issues.py` | `_IssuesMixin`: the Repairs handlers and the shared `_sync_issue` helper they all raise and clear through. A pure reader of coordinator state. |
| `coordinator_spots.py` | `_SpotsMixin`: ENTSO-E fetching. The live day-ahead curve, the historical spot cache and its week-sized backfill. |
| `coordinator_profiles.py` | `_ProfilesMixin`: the Synergrid load and production profiles, shared across entries and persisted, and the weighted monthly means they buy, for the entry's own pricing and for the cards a comparison quotes. |
| `coordinator_peak.py` | `_PeakMixin`: the Flemish capacity peak (`_track_monthly_peak`) and the past months' peaks it keeps. |
| `peak_export.py` | The monthly peaks of a Mijn Fluvius CSV export (`parse_peak_export`, `read_uploaded_export`): the one layout its site is known to write, refused whole where it departs from it |
| `peak_statistics.py` | The monthly peaks a DSMR meter recorded before the entry banked any (`recorded_monthly_peaks`), read out of the recorder's statistics where the peak sensor is the meter's own monthly maximum (`is_dsmr_monthly_peak`). |
| `snapshot_store.py` | The shared cross-entry snapshot cache with its lock, negative-fetch cache and eviction, and the tuple generation counter both caches are gated on. |
| `snapshot_codec.py` | Snapshot serialization to and from `.storage`, `_SNAPSHOT_SCHEMA_VERSION` and the schema-version gate. |
| `migrating_store.py` | `_MigratingStore`, the Store the snapshot, the held costs and the load profiles are kept in: it drops a blob written under an older storage version, says whether a write reached the disk and lets an unload wait for one already on its way. |
| `snapshot_figures.py` | The figures of a row read off the card archive held to their unit (`_check_figures`), so a broken or tampered row is refused whole. |
| `month_registers.py` | Bolt's variable cards billed on each month's own index per meter register and CWaPE band (`resolve_month_registers`, first step of `_resolve_snapshot`): the load-profile-weighted mean of the month's hours of each register for the energy, the solar-weighted one for the feed-in figures, on the national weekday 07:00-22:00 day (`register_means`), from the entry's coordinator (`month_register_source`) or, on the comparison page, the month fetched into a copy of it (`registers_from`). Only with a day-ahead source; otherwise and for a month too thin to average the quarter path stands. |
| `snapshot_resolve.py` | `_resolve_snapshot`: the per-entry VAT, excise-band, settlement-grid and direct-debit resolution applied to a parsed card on load, the network off the regulator's sheet for a custom entry asking for it and for a withdrawn product past its last card's year (`past_last_card`) or any card billed in a year other than its own once that year's sheet is read (`network_year.py`), and `_proxy_for_month`, the current card standing in for another month. |
| `annual_volume.py` | How much a household draws and feeds in over a year (`entry_annual_kwh`, `entry_annual_injection_kwh`, `entry_annual_netted_kwh`), the one answer the excise band, the network ceiling, a volume tranche and a first-year credit are resolved against. |
| `entry_answers.py` | The answers an entry gave that decide how `_resolve_snapshot` resolves its card: the VAT treatment (`_include_vat`), the settlement grid (`_quarter_hourly`), direct debit (`_direct_debit`) and the loyalty discount it decides (`resolve_loyalty`), the green option (`_green_option`), the domicile (`_domiciled`, `asks_domicile`) and a custom entry's business levies (`_custom_professional`), each gated on the card in hand where the answer only means something on some cards. |
| `snapshot_months.py` | One month's card: the archive reader and the per-month cache it fills. |
| `snapshot_month_rows.py` | The rows of that cache an entry keeps on disk: written to its store blob (`monthly_rows_to_store`) and seeded back at setup (`restore_monthly_rows`). And the card an entry held as its month ended, filed as that month's (`file_held_card`). |
| `snapshot_areas.py` | `_with_nearest_area`: a month's card short of the entry's network area, completed from the nearest card of the same calendar year that prints it, for the callers billing that month (`nearest_area`, `month_card`). |
| `snapshot_stand_ins.py` | The archive's row standing in for a card an entry cannot have: the running month's for a card published as page images (`card_for_unreadable_month`), a withdrawn product's last card (`card_of_last_month_sold`) and the newest row held (`newest_archived_card`). What settled the row's own month, its realised index and the mark that its figures are the settled ones, is taken off a row of an earlier month than the running one (`_unsettled`): it stands in for every month after its own, and each of those settles on its own index. The running month's row keeps them, that month being its own. None is provisional, as no card an entry holds is: an entry keeps a row an older parser read under that row's own schema instead (`ArchivedCard.schema_version`). |
| `snapshot_feed_in.py` | The current card standing in for a closed month no archive holds (`stand_in_for_month`), credited the feed-in figures per register of the month's own quarter off the card the supplier names (`SupplierExtractor.stand_in_reference`, Bolt's fixed card of the quarter after), whose rows the entry's blob keeps (`reference_rows_to_store`). |
| `cohort.py` | Signing-cohort pricing: retrieves the archived signing-month card and splices its energy leg onto the delivery month's overlays. |
| `signing_month.py` | The month the household signed (`_tariff_card_month`: the tariff card month, else the contract start date) and what a card read for a later month owes it from the one signed: no feed-in floor where that card granted none (`resolve_signed_feed_in_floor`, wired into `_resolve_snapshot`; `Contract.feed_in_floor_from`), no welcome credit tied to another signing month or signed before the product's first card (`_signed_in`, `_signed_as`), and the discount the household typed in its place (`with_typed_discount`). |
| `cohort_legs.py` | The legs a cohort is priced on: the typed signing rate, the energy and injection legs of the archived card, and a month-indexed leg re-priced on its delivery month. |
| `quarter_indices.py` | The quarter indices a supplier publishes apart from its cards, Eneco's alone today, for a contract signed on a quarter-indexed card (`on_published_quarters`). |
| `signing_card.py` | The signing card read by the day the household signed, or its supply began, for a supplier that issued more than one card within a month (`fetch_on_day`): the day's row in the month cache, its failure marker, and its store key `signing_cards`. |
| `cohort_green.py` | The green energy cost a signed leg pays beside it on a card that carries it in its energy row: read off the newest card that still printed it; past a card it cannot read it fetches nothing more and carries on only through the cards it already holds. |
| `injection.py` | The injection taxonomy: which shape a card is, the per-slot rate shared by the live scalar and the YTD walk, and the historical rate. |
| `fees.py` | Standing charges: capacity tariff, Brussels OSP, prosumer forfait, and the annual static-fee sum the three cost paths share. |
| `welcome_credit.py` | The one-off credit a new contract is granted: its worth, the days it falls due on and the ceiling it is held to. And the loyalty discount of a customer kept: the day each step starts, its share, and the tally the bill walks keep for both. |
| `month_credit.py` | A month's bill as a second pass of the year's over a shorter window, with the welcome credit taken off the year's (`month_bill`): the entry's running month and the last month of a contract left in it. |
| `ytd_cost.py` | The year-to-date cost walk itself: which months it covers, what each is billed on, and the total the sensor publishes. |
| `first_year.py` | What the first contract year charged for the components a welcome credit may come off, walked on its own for a lump capped at it (`first_year_charges`), a calendar year at a time on each year's load curve (`_year_pieces`), and what it metered, the volume a per-kWh credit, a percentage credit and a feed-in bonus ride once that year has closed (`first_year_volume`), each kept on the coordinator once that year is over. |
| `ytd_energy.py` | The two legs that have to replay the year hour by hour: the energy a spot-priced contract is billed at, and the feed-in credit settled the same way. |
| `ytd_legs.py` | The legs charged per day rather than per kWh: the standing charges, the Walloon prosumer fee and the Flemish capacity term, each pro-rated over the days the contract covered. |
| `projected_cost.py` | The rolling-year cost behind `projected_year_cost`: one pass at today's tariffs over the entry's own metered volume of the last 365 days, plus the basis strings that say what was measured and what was assumed. |
| `vat_rates.py` | The Belgian VAT rates by delivery month, residential and standard: the rate of a month the table holds, else the last month before it that it holds, else the constants. The table is the card archive's `vat.json` (the rate three suppliers or more state and none contradicts), read by the tick once a day under the card-archive option and kept in each entry's store. Read where a card's own VAT basis was an assumption (`providers/_resolve.resolve_vat_rate`), for the regulated figures published excluding VAT, and for a signing cohort's leg billed in a later month; the snapshot is resolved again when the rates it was resolved at move (`coordinator_snapshot._reresolve_snapshot`). |
| `law_archive.py` | The excise the card archive kept by delivery month (`law.json`), read daily by an entry that lets the archive be read and kept in the store: `excise_law.py` bills it only for a month the law it read does not give, ahead of the rates typed beside the law. |
| `network_year.py` | A card billed in a year other than its own, held into a later year or standing in for an earlier one: its months of that year take the entry's area off the regulator's sheet of that year once it is read (`delivery_year_network`), the card's table standing until then; the card's year (`card_year`) and the sheet fields of a year's own sheet (`own_year_sheet`). |
| `network_archive.py` | The network sheets the card archive kept by delivery month and DSO (`network.json`): the overlay fields each regulator's sheet gives, read daily by a custom entry that takes its network from a sheet and lets the archive be read, and kept in its store. The resolver takes from it the fields the entry's own reading of the month's own year leaves unset, ahead of an earlier year's sheet standing in and of the figures typed. |
| `archive_table.py` | The daily read of the archive's tables, `vat.json`, `law.json` and `network.json`, each held to `ARCHIVE_TABLE_MAX_BYTES` (`const.py`), a failure waiting six hours, a table its reader cannot hold one too. A figure of a table that is no JSON number (true or false, a string, NaN, an integer no float holds) is not read (`providers/_parse.finite_number`). |
| `year_ahead.py` | The switch the year-end cost sets around its one walk: the first day read off last year and the card billing the months after it, read by the recorder read and the month card lookup. |
| `year_end_cost.py` | `projected_year_end_cost`: the year-to-date walk run to 31 December under `year_ahead`, and when the rest of the year has no rate to price it on. |
| `projected_volume.py` | The rolling-year consumption and injection (the last 365 days, the volume `projected_year_cost` prices) and the calendar-year projections: this year's closed days plus last year's same remaining days, with a Synergrid profile fallback only where the entry already holds one. |
| `energy_meters.py` | Reads the configured kWh entities out of the recorder and the live state machine, and fans register pairs into band slots. |
| `meter_faults.py` | Judges the registers those reads come from: a pair wired by halves, a register that stopped or started late, a totals sensor standing in for a pair. |
| `meter_held.py` | The rows a read already held answers a narrower read of the same meter with, the daily rows built out of its hours as Home Assistant builds them. |
| `meter_warm.py` | The one hourly read per meter a tick answers every window from, and the rows kept between ticks so an ordinary tick reads only the days from the day before yesterday again. |
| `meter_hourly.py` | The hourly kWh series an hourly-billed contract is walked on, with once-a-day meters spread over their hours and the running day topped up live. |
| `meter_daily.py` | Per-day kWh for the static bill, and the measured volume over a window with how much of it the meters cover. |
| `meter_outages.py` | Shares a meter outage's energy out over the days it has no statistics for, for the measured volume, unless the recorder started the meter's sum over. |
| `spot_stats.py` | Spot aggregates: the current billing slot's spot, monthly means, the SPP-weighted variants, and the per-hour grouping of a quarter-hourly curve. |
| `pricing.py` | Pure pricing engine. `compute_breakdown` fuses a `SupplierSnapshot`, the chosen `DsoOverlay`, the taxes, meter type, DSO tariff mode, and (for dynamic) the slot spot into a `PriceBreakdown`. Also the slot-grid helpers (`slot_start`, `slot_delta`, `slots_per_hour`) and `tou_slot`. No I/O, no HA imports where avoidable, so it is trivially unit-testable. |
| `day_night.py` | The classic two-register (day / night) schedule: `is_offpeak` per region, the household's Flemish day hours (`day_start_for`, `CONF_DAY_HOURS`) and the federal holidays (`is_belgian_holiday`) it and `tou_slot` read. Pure functions, split out of `pricing.py`. |
| `config_flow.py` | The config flow and the options flow: where each starts, the options menu, and how the result is saved. |
| `flow_wizard.py` | The step handlers both flows share (supplier and region, contract, DSO sub-area, meter, DSO billing mode, ENTSO-E key, capacity, connection power, solar, energy meters). |
| `flow_card_answers.py` | `_CardAnswersMixin`: the steps of that chain asked only where the card picked prices the answer (direct debit, the green electricity option), each forgetting a stored answer where it does not. |
| `flow_schemas.py` | The voluptuous schema builders and validators each step calls, including the ENTSO-E key check against the live endpoint. |
| `flow_contracts.py` | Which supplier and contract a household can pick, and what each one is: sold in this region, professional, spot-settled, index-tracking. Read-only over the registry. |
| `flow_schemas_custom.py` | The four forms behind the custom supplier, where a household types its own card in leg by leg. |
| `flow_schemas_meters.py` | The capacity, energy-meter and solar step forms, and the check that a day/night meter pair is not left half filled. |
| `flow_decimal.py` | The text fields for a figure typed off a bill or a card, with a decimal comma or point (`DecimalSelector`), and the reader that turns a step's into numbers or into an error on the field (`reads_decimals`). |
| `flow_switch.py` | The contract's start, end and tariff-card dates, and recording or removing a supplier switch. |
| `flow_prefill.py` | Suggests meter and capacity defaults from Home Assistant's Energy dashboard and the entity registry. Every failure mode degrades to suggesting nothing. |
| `compare_flow.py` | The options flow's one-off "compare another supplier" branch, as a mixin: the steps, their pickers and the step-to-step branching. |
| `compare_sweep_flow.py` | The compare-all branch: the progress step that sweeps the market a slice at a time, the parked ranking, and the daily job that enters the same sweep with nobody watching. |
| `compare_engine.py` | `_SweepEngine`: prices each candidate against the resolved household and ranks them, for the dialog and the schedule alike. |
| `compare_household.py` | `_HouseholdMixin`: resolves the one picture of the home every candidate is priced against, which is most of the work and none of the ranking. |
| `compare_year.py` | `_YearMixin`: the year to date both comparison pages show, the household's own as its sensor bills it and another contract's on its own card and index of every month, or what it lacks for that. |
| `year_gaps.py` | What the bill of a year lacks to be the right one: the card of a month, or the day-ahead or Synergrid curve its card bills it on. |
| `compare_spots.py` | The day-ahead means that household's quotes are priced on: the delivery month, the quarter and the profile-weighted months, fetched once into a copy of the coordinator's spots, the index a card names that could not be resolved, and the export-weighted rate a compensation meter nets at. |
| `compare_inputs.py` | What the comparison reads off a household and what it calls things: volumes, regime, load-profile weights, the running welcome credit, and the registry's names. |
| `compare_placeholders.py` | `_PlaceholdersMixin`: everything the result page renders, from the side-by-side table to the charts and the caveats. |
| `compare_quote.py` | The annual-cost arithmetic that branch displays: the bill, the fees on it, the welcome credit and the volumes it is billed on. Kept out of `pricing.py`, which is a leaf the coordinator imports. |
| `compare_weighting.py` | Weighting a price curve by when the household uses and exports power, per hour, per register and per time-of-use slot. The bill and the comparison share these. |
| `compare_table.py` | The ranking as a record and as text: the rows, the table, the bar charts and the notes that qualify them. |
| `api.py` | The ENTSO-E day-ahead spot client (`EntsoeClient`). Fetches the Belgian day-ahead curve (hourly or native 15-minute) and parses the XML with defusedxml. Raises `EntsoeError` / `EntsoeAuthError`. |
| `synergrid.py` | The Synergrid solar production profile (SPP) for the SPP-weighted injection credit: streams the annual ex-ante workbook and parses only its small sheet, via `defusedxml` (already a requirement) so a nested-entity payload cannot be expanded, and returns hourly weights, or `{}` on any failure so the coordinator falls back to the plain mean. The download, the download page's fallback (`_listed_url`) and the streaming sheet reader (`_sheet_cells`) serve the load profile too. `WorkbookZip` reads the members of every workbook here, Fluvius's and the CWaPE's too, against a budget of the bytes they really inflate to, after checking the central directory's size ([what a workbook may unpack to](data-sources.md#what-a-workbook-may-unpack-to)). |
| `synergrid_rlp.py` | The Synergrid residential load profile (RLP) for the RLP-indexed energy legs and the compensation allocation: the year's all-DSOs workbook, binary to 2026 and read with `pyxlsb`, XML from 2027 and streamed, grouped into its distinct DSO curves in local time and reduced to every blend a card names from that one read, so the compare page can price each card on its own index. It returns hourly weights, or `{}` on any failure so the coordinator falls back to the plain mean or the metered slices. |
| `contract_periods.py` | The contracts a household held earlier in the year, recorded from the options menu when it changes supplier: the days each covers (`previous_periods`), the card it stands on (`period_card`, `period_cards.py`) and what it cost, priced through `_compute_current_year_cost` closed on the day before the switch. The coordinator prices them once a day in the background, and again when the billed capacity peak a Flemish one was priced on moves, and adds them to `current_year_cost`; the compare pages and the backfill split the year the same way. |
| `period_cards.py` | The card an earlier contract is priced on (`period_card`): its supplier's card of today, the archive's reading of one published as page images, the newest card an archive kept inside its days, or before them (`_card_before`), or the entry's own as the last resort. The card of the month it ended in, once read, is kept by the entry (`KeptCards`, `_kept_card`) and stands in before those, but for a price that follows an index (`_nearest_card`). |
| `energy_fund.py` | The Flemish energy fund of a connection nobody is domiciled at: the non-residential rate per year read once a day off vlaanderen.be's tariff table by an entry that says so on the `domicile` step, the years the card archive kept in `law.json` for one the page dropped, both kept in the entry's store, and `resolve_domicile`, which bills the rate of the delivery month's year. Never raises. |
| `excise_law.py` | The federal excise on electricity, read from the law: article 419 of the programme law of 27 December 2004 as Justel consolidates it, fetched once a day by the tick, parsed into the household rate and the protected residential customer's with the steps the law has voted and the date each took effect, and kept in each entry's store. The household schedule before that wording, by annual volume with the energy contribution, is read once from Justel's archived copy of the article, billed from the day after the last transitional rate the law that wrote it fixed (read from that law's page), for a card standing in for one of its months (`household_schedule`). The household steps of the law of 25 October 2026, which Justel had not consolidated when they took effect on 1 November 2026, are typed in and laid over a reading that starts before that day (`_AMENDED_STANDARD`), and the rates of August to October 2026 fill those months once the text read starts later (`_REPLACED`). The professional rates of December 2023 to October 2026 are typed in too, read off the professional cards (`professional_schedule`). Never raises; a month before the first step held is otherwise billed as the card prints it. |
| `creg_ev.py` | The flat-rate ceiling for reimbursing a company car charged at home, computed from the CREG's monthly prices the way the SPF Finances does: one CSV, fetched once a quarter and kept in a store for it, never raises. |
| `brugel.py` | Brugel's published Brussels distribution tariffs. One small PDF a year, stating "prix hors TVA", read for a single figure: Sibelga's `Puissance mise a disposition` annual term, the larger of the two parts of its fixed charge (50,07 of 64,80 EUR/year for a residential connection in 2026, the metering term being the rest) and the one Bolt's card is alone in not printing. A custom Brussels entry that asks for it, a withdrawn product past its last card's year, and a Bolt card from January 2027 on, takes its whole network off the same text (`cached_network_terms`, `_resolve_brugel_network`): each register's kWh rate with the per-kWh charges below the table, transport, and the metering term with each band's power term, from the final sheet only, the latest earlier one held standing in. Cached per year for the life of the process, with a short backoff on failure. Returns `None` on any failure, and `resolve_brussels_power_term` then leaves the card billing exactly what it billed before. Sibelga's own site answers 403, so the regulator is the source rather than the operator. One request per file name the sheet has been published under, "Electricite" from 2027 and "Elec" for 2026, the next asked only when one answers that it does not serve the file, and for 2025 to 2027 one fallback: the multi-year grid's page for the year, flagged as indicative until the final sheet is read (`power_term_is_indicative`, disclosed on the `brussels_power_term_missing` card). Brugel's theme page is rendered client side and carries no PDF href at all, so searching it for the year's link could never match and cost 71 KB per cold start. Fetched in `_update_body` BEFORE the snapshot is resolved, beside the annual volume and for the same reason: `_resolve_snapshot` reads the cache synchronously and cannot await, so a fetch after it left the tick that retrieved the card billing without the term. The resolver asks for the DELIVERY month's year, so `_build_context` (`backfill_window.py`) fetches every year its window spans; the tick itself only ever needs this one. |
| `fluvius.py` | Fluvius's yearly tariff sheet for the Flemish distribution network, read for the VREG `maximumtarief` of a peak-metered low-voltage connection and the minimum monthly peak its capacity term is billed on (`capacity_floor_kw`, the yearly minimum contribution over the capacity rate), both one figure for the whole of Flanders per year, for an entry on an analog meter its own area's analog kWh rate over the peak-metered one (`cached_analog_surcharge`), and for a custom entry that asks for it, or a withdrawn product past its last card's year, its area's whole network overlay (`cached_area_terms`). The year's workbook is found from the "Netkosten afname elektriciteit" listing through its publication page and read with the XLSX helpers of `synergrid.py`, in a worker thread. Cached per year for the life of the process, with a short backoff on failure, kept in each entry's store and restored beneath what is read again, and fetched in `_update_body` before the snapshot is resolved and by `_build_context` for every year a backfill spans, like Brugel's term. Returns `None` on any failure, and each figure then stands on the latest earlier sheet held (`cached_network_ceiling`, `capacity_floor_kw`, `cached_analog_surcharge`); with none held `resolve_vreg_network_ceiling` leaves the card billing the ceiling it prints. vreg.be answers nothing from this host, so the operator's copy of the approved tariffs is the source. |
| `cwape.py` | The CWaPE's approved Walloon distribution tariffs, read for a custom Walloon entry that takes its network from its operator's grid, for a withdrawn product past its last card's year and for a Bolt, OCTA+, Eneco or EnergyVision card from January 2027 on (`cached_network`, `_resolve_cwape_network`). Both the operator's grid and the transport grid every operator re-invoices are found through the documents service the CWaPE's tariff page is built from (`/rest/documents`, types 202 and 210), which lists each document's operator, year and file. An operator's grid is read off its workbook's low-voltage sheet with the XLSX helpers of `synergrid.py`, or off its PDF's low-voltage page where the workbook is the old binary format (REW's); the transport grid off its workbook. Each rate per kWh is the network use rate with the public service, surcharge and regulatory balance rates added. A grid states the days it is valid: the one valid on a delivery month is billed, else the latest begun before it, so the year before stands in from 1 January. From 2026, the first year of the current tariff structure. Cached per document for the life of the process, the listing and a failure for six hours; where a year's documents do not cover it the year before's are read too. Fetched through `ensure_custom_network` (`snapshot_resolve.py`) in the tick, the backfill and for earlier contracts. Never raises. |
| `backfill.py` | Writes historical cost statistics into HA's recorder so the Energy dashboard shows price history immediately. `backfill_if_missing` runs on install, and again until they are written when a card read failed left days out (carrying on at the next setup after a restart); `backfill_range` backs the `backfill_statistics` service, and with `prices_only` writes the price sensors of one month for `price_history.py`. |
| `price_history.py` | Once a day (`schedule_price_history`, from the tick but not setup's own), each of the last twelve closed months with an indexed leg (`indexed`: energy or feed-in, on a named index per `providers/_settle.py` or on the day-ahead's mean) is checked on the cards `_month_snapshot_cache` prices it on, the signing cohort spliced in. A month every leg of which has settled (`settled`, `_settle.is_settled`) and whose figures (`settlement`) are not those its history was last written on has its price sensors written again through `backfill_range(prices_only=True)`; one still to settle two weeks after it closed (`UNSETTLED_AFTER`) is written once on what is known, and a month written settled is never written back open. A feed-in leg counts only on the injection regime (`priced_legs`). None before the watch began (`_price_history_since`: the running month on its first run, the next month after any edit) but those a backfill wrote without their Synergrid curve (`watch_again`), before the present contract's first whole month (`terms_start`), on today's card (`has_own_card`), or with no row in the recorder. |
| `backfill_window.py` | What a run covers and what it writes into: the window clamped to what exists, the statistic ids, the recorder models and the one context the whole run is priced from. |
| `backfill_cost.py` | The cost half, which is the long one: a cost is a running sum, so a row written into the middle of a year has to continue the total before it and leave the total after it consistent. |
| `const.py` | All constants and config keys: `DOMAIN`, `PLATFORMS`, region and DSO keys, `CONF_*` option keys, meter types, DSO tariff modes, solar regimes, resolution tokens, TTLs, and the ENTSO-E endpoint. Intentionally holds zero prices. |
| `sensor.py` | The sensor platform: current price, next-hour price, year-to-date cost, injection price, fixed-fee and energy-fund sensors, and diagnostic sensors. |
| `sensor_values.py` | What the price sensors read off `CoordinatorData`: the current and next slot, the day's and tomorrow's average, minimum and maximum, the cheapest and dearest hours, and the today / tomorrow tables. |
| `binary_sensor.py` | The `tomorrow_prices_available` binary sensor (ON once ENTSO-E has published the next-day curve). |
| `button.py` | The diagnostic Refresh tariff card button: fetches the card again, at most once a quarter of an hour (`MIN_FETCH_INTERVAL`), since any user may press it. |
| `icons.json` | The icons of the entities and services; an entity with a device class keeps the icon Home Assistant gives it. |
| `markdown_text.py` | `escape_markdown`: text from outside the integration, such as what a supplier's server answered, made safe to place in a Repairs card, a fix flow, an options-flow page or an abort reason, which Home Assistant renders as markdown. |
| `repairs.py` | The fix flow of the `snapshot_stale` Repairs card (`RetryFetchFlow`): fetches the entry's card again now and closes the card only when that cleared it. |
| `diagnostics.py` | The HA download-diagnostics payload for an entry (config, snapshot metadata, last error), redacting the ENTSO-E key, the household's sensor entity ids and a typed entry title. |
| `providers/base.py` | The extractor protocol and what a parsed card amounts to: `SupplierExtractor`, `SupplierSnapshot`, `DsoOverlay`, `TaxOverlay`, and the fetch / probe / archive callable types. |
| `providers/_rates.py` | The shapes a card can print: `Contract`, the six `EnergyRates` shapes and `InjectionRates`. Data only, so an extractor can build one without reaching into the pricing engine. |
| `providers/_vat_basis.py` | The VAT basis of an energy leg: the fields a parser grosses by the card's VAT rate (`vat_grossed_fields`), moving them onto another rate (`rescale_vat`), and the rate a card states or was assumed at (`vat_basis`). |
| `providers/_resolve.py` | Turning a published card into the one a given household is billed on: VAT, the excise band, the direct-debit discount, the VREG ceiling, the Brussels power term and the volume tier. |
| `providers/_settlement_grid.py` | The settlement a household chose on a card sold on two (`resolve_settlement_grid`): Frank's hourly formula moved to quarter-hours, Bolt's variable card read as its dynamic settlement. The figures per register of its variable settlement are put on a signed contract's own formula here too (`on_signed_registers`). |
| `providers/_green_option.py` | The green electricity option a household took (`resolve_green_option`), added to a dynamic card's base, or to every rate and formula base of a variable card, on the card's own basis and recorded on the leg for a typed signing base. |
| `providers/_minimum_fee.py` | What a card has a customer who leaves early pay of its standing charge: six months, the first year or every contract year begun. |
| `providers/_settle.py` | Settling a month-indexed card's month on the index the next card names: every rate with a formula behind it rebuilt at that value, energy (`settled_energy`) and feed-in (`settled_injection`). Used by every provider that settles a closed month on a published index. `printed_injection_index` reads the index a printed feed-in figure stands at back through its formula, for TotalEnergies' settlement and for a signed feed-in formula (`cohort_legs.py`). |
| `providers/__init__.py` | The supplier registry: imports each module's `EXTRACTOR`, exposes the `EXTRACTORS` dict, and the `get()` / `all_extractors()` lookups. |
| `providers/_moved.py` | A card that left its usual address: wraps the registered `fetch` of Elegant, Engie and Luminus so that a missing card, or one of the month before, is looked for where the supplier's own pages list the product's card of the running month (`with_moved_fallbacks`). The candidates are also what `scripts/card_finder.py` reports. |
| `providers/_pdf.py` | Fetching a card: the HTTP layer, transient-error classification via `is_transient_fetch_error`, the text and download memos and the render hook the card archive listens on. |
| `providers/_render_thread.py` | Running a render in a worker thread with what pypdf logs about the card sent to the debug log; kept out of the render stamp, since it changes no text. |
| `providers/_pdf_payload.py` | What a download is: a PDF once a leading BOM or blank space is stripped, or an object store's error document served in its place, and the codec a text body is read in. |
| `providers/_pdf_render.py` | Getting text out of a card: the plain, layout and column-aligned readers and the text-layer check. The card archive stamps every stored text with a digest of this module and the decode bounds (`scripts/card_texts.py`), so only a change here renders the kept cards again. The parameters a caller hands a reader are outside that stamp, and some outside the stored text's variant key too: the aligned reader's `y_tolerance` of 3 (`fetch_pdf_text_aligned` in `_pdf.py`) and OCTA+'s word-joining threshold of 1.0 on its archive read (`octaplus.py`, stored as plain `aligned`). Changing one keeps serving the texts rendered with the old value until something in the stamp moves. |
| `providers/_pdf_bound.py` | What a card's streams may decode to, the file itself for each search and each copy pypdf makes of the whole of it included, how many pages it has, what the readers parse of it, the blanks pypdf passes over a byte at a time, the entries of a cross-reference stream and what it reads again of an object stream or of what a reference names included, build of its fonts and make of its text, how many steps pdfminer takes, how long a token or line it gathers and what it lays out and holds of it, and how many lines pypdf reads backwards, held to while pypdf, or pdfminer under pdfplumber, reads it: the decode bound, counted on each reader as it reads. Checking a move for the line or word it starts, pypdf is handed only the last character of the page. |
| `providers/_pdf_bound_pypdf.py` | The wrappers holding pypdf to that bound while a card is read (`bounded_pypdf`): what it decodes, or fails to at each draw, parses, passes over a byte at a time and reads again, the copies it makes of the whole file, its rebuilds of the file's table and the entries a table declares, the fonts it loads and builds and the text it makes. |
| `providers/_pdf_bound_pdfminer.py` | The wrappers holding pdfminer to that bound while a card is read (`bounded_pdfminer`), what it may hold at once reading the file and laying a page out, every parser's stack shown as nothing where pdfminer formats it at each keyword, how many of its own CMaps it may load, and how many names and keywords it may make for a card, which it keeps for the read alone. |
| `providers/_markup.py` | The text of a fetched HTML page with its tags taken out (`strip_tags`), in one pass, so that a page of stray `<` costs its length. |
| `providers/_links.py` | Where a card link read off a supplier's page or API answer may lead: on the page's own site (`on_page_site`) or on the hosts the supplier's cards sit on (`on_hosts`). |
| `providers/_parse.py` | Reading a figure off a line of that text: the number formats Belgian cards print in, the sign words, the DSO table columns and the regional tax overlay. |
| `providers/_included.py` | Taking a cost a card's prices include back out of every rate and formula (`without_included`): the green energy cost of Eneco's, OCTA+'s and Dots' cards from January 2027 and of TotalEnergies' cards that fold it in. |
| `providers/_validity.py` | Which month a card is for and until when it is good: the validity sentences, the month-name headings and the archive's date check. |

In addition, twenty-three supplier modules that read a published card live under `providers/`, each exposing a top-level
`EXTRACTOR`: `aspiravi.py`, `belvus.py`, `bolt.py`, `cociter.py`, `dats24.py`, `dots.py`, `ebem.py`, `ecofix.py`, `ecopower.py`,
`elegant.py`, `eneco.py`, `energiebe.py`, `energyknights.py`, `energyvision.py`, `engie.py`, `frank.py`,
`luminus.py`, `mega.py`, `octaplus.py`, `social.py`, `totalenergies.py`, `trevion.py` and `wasewind.py`. Each has its own page under
[providers/](providers/).

Twelve of them carry their card readers in sibling modules, named
`_<supplier>_cards.py` for the product legs the supplier prices and
`_<supplier>_overlays.py` for the regulated ones it only reprints: Bolt, EBEM,
Ecopower, Eneco, Energy Knights, EnergyVision, Engie, Luminus, Mega, OCTA+ and
TotalEnergies, and energie.be, whose `_energiebe_overlays.py` holds its network
table alone. Some keep a further piece apart. Mega has `_mega_green.py`, the green
energy cost its cards print beside the price or, from January 2027, inside it, and
`_mega_feed_in.py`, the feed-in cards it files apart since then.
EnergyVision has
`_energyvision_wallonia.py`, because its Walloon card is a different document in
a different language rather than a variant of the Dutch one,
`_energyvision_2027.py`, the cards from January 2027 in both languages, and
`_energyvision_contracts.py`, which holds its contract registry, as Mega's
`_mega_contracts.py`, TotalEnergies' `_totalenergies_contracts.py` and Elegant's
`_elegant_contracts.py` do, and
`_energyvision_index.py`, the listing's document index the later versions of a
month's card are found through. Bolt and Mega find the card of a month or a day
in `_<supplier>_days.py`.
Elegant has `_elegant_2027.py`, its files of two cards from January 2027.
Bolt, Ecofix, Energy Knights, OCTA+ and TotalEnergies keep their formulas,
and the units their cards state them in, in `_<supplier>_formulas.py`, and
Luminus keeps there the check that a formula still gives the price its card
prints. Luminus also keeps its signing campaign
in `_luminus_promo.py` and the cut of a card into its consumption and feed-in
sheets in `_luminus_sheets.py`, Bolt its reader of the cards printed on sheets, from
January 2027, in `_bolt_sheets.py`, Frank its variable cards in `_frank_variable.py` and
the green costs its cards print in `_frank_green.py`, EBEM its cards from January
2027 in `_ebem_sheets.py`, Energy Knights the formulas and the feed-in of its own in
`_energyknights_sheets.py`, Eneco its cards of one region, from January 2027, in
`_eneco_sheets.py`, and TotalEnergies its professional cards in `_totalenergies_pro.py`. Cociter has
`_cociter_settle.py`, which reads the BELIX its next card prints for a closed
month (`_settle.py` settles the month on it), and `_cociter_rows.py`, the
per-meter rows its card readers call: the indicative rate, the BELIX formula and
the price ceiling. Eneco has `_eneco_feed_in.py`, its feed-in reader,
`_eneco_units.py`, the units and footnotes it holds a formula to, and
`_eneco_index.py`, the indices a closed month settles on. Mega has
`_mega_settle.py`, a closed month's legs at the figures the card after it
states. Belvus has `_belvus_older.py`, which reads its cards of
January to August 2026 in the older layout into the shapes `belvus.py` reads
its later ones into, and energie.be has `_energiebe_row.py`, which reads the
price row of its cards from November 2026 by the heads above its values. The
supplier module keeps the urls, the archive and
`parse_snapshot`, which calls into them.

A twenty-fourth module, `custom.py`, is the expert escape hatch: it is not scraped (its `fetch` is a
stub) and the
coordinator builds its snapshot from the config entry. The framework they implement is
documented in [provider-framework.md](provider-framework.md).

## The core domain model

A config entry pins one point in a small product space. The primary hierarchy narrows from a
region down to a meter; two further axes (the DSO tariff mode and the solar regime) are
orthogonal to it and to each other.

```
region  (flanders | wallonia | brussels)                     const.py
  |
  +-- DSO sub-area   (which grid operator's overlay applies)  const.py
  |     flanders : 8 Fluvius sub-areas (materially different rates)
  |     wallonia : AIEG | AIESH | ORES | RESA | REW
  |     brussels : Sibelga (only one)
  |
  +-- supplier   (which extractor's EXTRACTOR is used)        providers/__init__.py
        |
        +-- contract  (a Contract with a TariffKind)          providers/base.py
        |     fixed | variable | dynamic | tou | tou_impact | spot_monthly
        |
        +-- meter     (which register split is billed)        const.py
              mono | bi | dynamic | exclusive_night

orthogonal axes (independent of the above):

  DSO tariff mode   simple | bi_horaire | impact                const.py
  solar regime      none | compensation | injection             const.py
```

### Region and DSO sub-area

The three Belgian regions (`REGION_FLANDERS`, `REGION_WALLONIA`, `REGION_BRUSSELS`, `const.py`)
each have different regional levies and a different set of DSOs. `DSO_CHOICES` (`const.py`)
maps each region to its selectable sub-areas. Flanders is split into eight Fluvius sub-areas
because their distribution rates differ materially; Wallonia has five operators; Brussels has
only Sibelga. The canonical DSO keys (`const.py`) are stored verbatim in each user's
`CONF_DSO` and are also the keys of `SupplierSnapshot.dsos`, so they are stable forever: renaming
one would silently break every existing entry. Each extractor maps its card's own DSO labels
onto these canonical keys.

### Supplier and contract

A supplier is one registry entry, a `SupplierExtractor` (`providers/base.py`). It declares
the `Contract`s it sells (`providers/_rates.py`), each carrying a `TariffKind`
(`providers/_rates.py`):

| TariffKind | Energy model | Rates dataclass | Notes |
| --- | --- | --- | --- |
| `fixed` | Constant EUR/kWh, optionally bi-hourly | `FixedRates` (`providers/_rates.py`) | Optional `exclusive_night` rate for a dedicated night circuit. |
| `variable` | Current month's effective EUR/kWh (monthly-indexed) | `VariableRates` (`providers/_rates.py`) | May carry per-meter peak/offpeak; `formula` for diagnostics. |
| `dynamic` | `factor x spot + base` per slot | `DynamicRates` (`providers/_rates.py`) | `quarter_hourly` picks the 15-minute vs hourly billing grid. |
| `tou` | 3 hour-of-day bands (peak / transition / offpeak) | `TimeOfUseRates` (`providers/_rates.py`) | Weekday schedule shared; `weekend_rule` varies per product. Needs a smart meter. |
| `tou_impact` | Wallonia CWaPE 3-band (pic / medium / eco) | `ImpactRates` (`providers/_rates.py`) | CWaPE hour-of-day bands, every day; needs SMR3 and DSO Impact opt-in. Cociter's card prints last month's BELIX per band and flags `month_indexed`, so `_month_indexed_leg` re-prices it through a banded `SpotMonthlyRates`. |
| `spot_monthly` | Flat monthly rate `factor x monthly_mean(spot) + base` | `SpotMonthlyRates` (`providers/_rates.py`) | energie.be Variabel, Energy Knights Essentia Online and Essentia Online Green, Frank Energie's Variabel tiers, Trevion Groene Stroom Flex / LifePowr / FlexiO Max, EnergyVision 1.800 kWh vast / vaste injectieprijs 3 jaar / Laadpunt / Goedkope groene stroom / Groene stroom / the withdrawn Goedkope stroom (all Belpex_RLP), and the expert custom monthly-average mode; the coordinator averages the ENTSO-E spot cache per delivery month. Needs an ENTSO-E key or the keyless setting. Distinct from `variable`, which reads a rate the card already resolved: this kind is for cards that name the index but publish only a forecast of it. Also the leg a month-indexed variable, TOU or Impact card re-prices through, carrying per-meter, per-slot or per-band coefficient pairs. |

A `Contract` also carries the `regions` it is actually published in (some products 404 outside
their home region) and `spot_indexed_injection` (`providers/_rates.py`), a flag for the
non-dynamic cards (the two Cociter variable ones, every Bolt fixed and variable card, and
every month-indexed card) where pricing the injection still needs an ENTSO-E spot.

One registry entry is not scraped: the expert **custom** supplier
(`providers/custom.py`, `SUPPLIER_CUSTOM`), an escape hatch for products with no public tariff
card. Its `fetch` is a stub; the coordinator builds the snapshot from the config entry the user
filled in (formula plus all regulated DSO + tax values) via `build_snapshot`.

### Meter

The meter type (`const.py`) selects which register split is billed: `mono` (single register),
`bi` (day/night bi-hourly), `dynamic` (per-slot), or `exclusive_night` (a dedicated night-circuit
meter for an electric water heater or night-storage heater, configured as a second config entry
pointing at that circuit's kWh sensor). The pricing engine routes `exclusive_night` through the
snapshot's dedicated exclusive-night rate and the DSO's `distribution_exclusive_night` column,
each falling back when the card does not publish a separate value.

### The two orthogonal axes

The DSO tariff mode (`CONF_DSO_TARIFF_MODE`, `const.py`) is a grid-side billing choice
independent of the supplier meter: `simple`, `bi_horaire`, or (Wallonia SMR3 opt-in) `impact`
(Tarif Impact, three distribution rates by CWaPE hour-of-day band). Outside Wallonia only
`simple` and `bi_horaire` are meaningful, and the coordinator falls back automatically when the
DSO does not publish Impact rates.

The solar regime (`CONF_SOLAR_REGIME`, `const.py`) is independent again: `none` (no panels),
`compensation` (the Walloon "meter runs backwards" regime, valid for pre-2024 installs until
2030-12-31), or `injection` (feed-in credited at the injection tariff). Belgian residential
injection is VAT-exempt, so `InjectionRates` values are never VAT-inclusive
(`providers/_rates.py`).

## End-to-end data flow

```
 config entry (region, dso, supplier, contract, meter, solar, api key)
        |
        v
 async_setup_entry            __init__.py
   |  _migrate_current_year_cost_unique_id(hass, entry)  # 0.5.2 key rename carry-over
   |  BePricesCoordinator(hass, entry, defer_meter_reads=True)
   |  entry.runtime_data = coordinator               # before the first refresh, see coordinator.md 1.2
   |  await coordinator.async_load_persistent()      # warm cache from .storage
   |  await coordinator.async_config_entry_first_refresh()  # reads no meter, publishes held costs
   |        |
   |        v
   |   _async_update_data                            coordinator.py
   |     |  probe() -> fresh?  yes: reuse cached snapshot
   |     |                     no : EXTRACTOR.fetch(session, contract, region)
   |     |        |
   |     |        v
   |     |   SupplierSnapshot (energy, dsos, taxes, injection, ...)  providers/base.py
   |     |     |
   |     |     |  dynamic / spot-indexed?  ->  EntsoeClient spot curve   api.py
   |     |     v
   |     |   for each slot: compute_breakdown(snapshot, dso_overlay,
   |     |                    taxes, meter, dso_mode, spot)  ->  PriceBreakdown   pricing.py
   |     |     v
   |     +-- CoordinatorData(hourly={slot: PriceBreakdown}, resolution, ...)  coordinator.py
   |
   async_create_background_task(refresh)             # the refresh that reads the meters
   async_forward_entry_setups(entry, PLATFORMS)      # sensor, binary_sensor, button
   async_track_time_change(...) -> push at slot boundaries   __init__.py
   async_create_background_task(backfill_if_missing) # recorder backfill
        |
        v
 sensor / binary_sensor read coordinator.data
```

Numbered walkthrough:

1. The user completes the config flow; HA stores the selections in `entry.data` and calls
   `async_setup_entry` (`__init__.py`).
2. The coordinator is constructed and immediately snapshots the `(supplier, contract, region)`
   tuple (`coordinator.py`) so a later options edit that mutates `entry.data` can still evict
   the previous tuple's cache.
3. `async_load_persistent` (`coordinator_persist.py`) loads the last snapshot from `.storage` so an
   offline boot can still serve last-known prices.
4. `async_config_entry_first_refresh` runs `_async_update_data` (`coordinator.py`). It runs
   the supplier's cheap `probe()`; only when the probe key changed (or a probe-less supplier's
   24-hour TTL expired) does it call the extractor's `fetch`. `entry.runtime_data` is assigned
   before this refresh (`__init__.py`), so the yearly volume the month rows and the ceiling are
   resolved against is the measured one restored from `meter_day` when it was read under the
   same settings; readers still type-check it, since it is absent before setup, after a failed
   one and after an unload ([coordinator.md](coordinator.md), section 1.2). This refresh reads
   no meter: it publishes the costs held from the last refresh that did, and setup then asks for
   the refresh that reads them as a background task it does not wait on (issue #107,
   [coordinator.md](coordinator.md), section 1.1).
5. `EXTRACTOR.fetch(session, contract, region)` returns a `SupplierSnapshot` (`providers/base.py`):
   the energy formula, a `DsoOverlay` per relevant DSO sub-area, the `TaxOverlay`, and optional
   `InjectionRates`.
6. For a dynamic contract (or a spot-indexed-injection one) the coordinator fetches the ENTSO-E
   day-ahead curve through `EntsoeClient` (`api.py`), at hourly or native 15-minute resolution.
7. For each slot the coordinator calls `compute_breakdown` (`pricing.py`), which fuses the chosen
   DSO overlay, the taxes, the meter type, the DSO tariff mode, and (for dynamic) the slot spot
   into a `PriceBreakdown`. See [pricing-model.md](pricing-model.md).
8. The result is packed into `CoordinatorData` (`coordinator_data.py`): the `hourly` table keyed by
   UTC slot start, the `resolution` (`RESOLUTION_QUARTER` only for quarter-hourly-billed dynamic
   suppliers, `coordinator_tick.py`), plus snapshot metadata, the injection price, fees, and the
   running year-to-date cost.
9. The platforms (`PLATFORMS`, `const.py`) are forwarded and a slot-boundary push is registered (`__init__.py`). Because `current_price` and
   `next_hour_price` read the wall clock live, the push at each `:00` (and `:15/:30/:45` for a
   quarter-hourly supplier, or a feed-in credited per quarter-hour as on Bolt's fixed cards)
   re-evaluates the sensors without a re-fetch, keeping them aligned to
   the slot the user is actually billed for.
10. A backfill background task (`__init__.py`) populates the recorder only if it has
    no statistics at the Jan 1 anchor, for a price sensor or for the running cost, so a
    normal restart adds no work. It runs once more an hour later when a card read failed,
    and that run writes the year whatever it can read.

## Freshness and caching, at a glance

The coordinator ticks hourly (`UPDATE_INTERVAL_MINUTES` = 60, `const.py`). Freshness has
three layers; the deep detail is in [coordinator.md](coordinator.md).

- Probe: each tick runs the supplier's cheap `probe()` (a HEAD or listing GET returning a
  freshness key like `Last-Modified`, `ETag`, or the resolved PDF URL). The full `fetch` runs
  only when the key changes, so a new publication is caught within an hour at near-zero
  bandwidth (`providers/base.py`).
- TTL fallback: suppliers with no usable probe (energie.be, Engie, Luminus, where the only
  cheap response is the PDF itself, the social tariff, whose CREG card changes once a
  quarter, and Dots Energy), and products whose probe has no key to give (Mega's
  professional cards, EnergyVision's Brussels cards), fall back to a 24-hour TTL (`SNAPSHOT_REFRESH_HOURS`,
  `snapshot_store.py`), cut short once the card's `valid_until` has passed, or for a card that
  states none the month its title names (`card_valid_until`, `providers/_validity.py`), so the
  new month's card is fetched on the 1st rather than up to a day later. DATS 24's withdrawn product
  has a probe whose key never changes, so its last card, July 2026's, is fetched once.
- On-disk cache: the latest snapshot is persisted to `.storage` (`STORAGE_VERSION`, `const.py`)
  so an offline boot serves last-known prices. A `STORAGE_VERSION` mismatch drops the blob rather
  than migrating it, since every field is re-derivable from a fresh fetch (`_MigratingStore`,
  `migrating_store.py`); the costs and profile stores drop an older blob the same way. That file is rebuilt on every tick and
  written whole whenever any of it moved, so whatever goes in it is written again with each change
  to the rest: the two Synergrid profiles are national and change monthly, and live in one
  installation-wide store instead (`_profile_store`, `coordinator_profiles.py`).

Two further caching behaviors are worth knowing at the architecture level. First, snapshots are
shared process-wide across config entries keyed by `(supplier, contract, region)`
(`snapshot_store.py`), so two entries on the same product never poll the same card twice; the
shared rows are evicted on unload only when no sibling entry still references the tuple
(`__init__.py`, `evict_shared_caches`). Second, a failed fetch is negatively cached briefly
(`snapshot_store.py`). A transient failure (`is_transient_fetch_error`: a network error, or a
5xx, 403, 408 or 429 answer, among others) raises the softer "could not reach the supplier"
repair issue only once it survives `_EXTRACTOR_ISSUE_THRESHOLD` consecutive attempts
(`coordinator_snapshot.py`), so a single CDN timeout does not false-alarm. One that will not
heal by itself, a layout the parser does not read or an address with no card, raises its
repair issue on the first attempt, held only in the first days of a month while a card still
prices the entry (`MONTH_START_HOLD_DAYS`).

The ENTSO-E spot curve is fetched only for contracts whose price reads it (`coordinator_prices.py`):

- a dynamic contract, for each slot's own price;
- a `spot_monthly` contract, for the delivery month's mean;
- a month-indexed variable, TOU or Impact card (`Contract.month_indexed_energy`), which with
  a key is re-priced on the delivery month's mean through a `SpotMonthlyRates` leg
  (`cohort_legs._month_indexed_leg`) and without one keeps the figure it prints, which is
  last month's;
- on the injection regime, a card whose feed-in credit is index-linked while its energy leg
  fetches no spots (`Contract.spot_indexed_injection`), fixed cards included: per slot
  (`_injection_needs_spot`) or on the month's mean, plain or SPP-weighted
  (`_injection_needs_month_spot`, both in `injection.py`). The README's ENTSO-E key section
  says how many contracts that is.

An earlier contract recorded through a supplier switch can ask for them too
(`periods_need_spots`, `contract_periods.py`). Every other contract, a fixed card with a fixed
feed-in credit for one, never touches ENTSO-E.

## Adding a new supplier

A new supplier is a self-contained change; the contract is in
[provider-framework.md](provider-framework.md). In outline:

1. Add `providers/<supplier>.py` exposing a top-level `EXTRACTOR: SupplierExtractor`
   (`providers/base.py`). It declares the
   `contracts` it sells, a `fetch` that returns a `SupplierSnapshot`, and optionally a `probe`
   (for cheap freshness) and a `fetch_for_month` (for historical year-to-date billing). No EUR
   value goes in the module; everything comes from the live card.
2. Register it in `providers/__init__.py` by importing its `EXTRACTOR` and adding it to the
   `EXTRACTORS` dict (`providers/__init__.py`). The `Eneco` module is the reference
   implementation.
3. Ship a fixture-driven unit test against a real card sample (`tests/fixtures/*.pdf`), and add
   the supplier to the daily `scripts/live_check.py` harness that fetches every real card and
   asserts the extractor still parses. See [ci-and-testing.md](ci-and-testing.md). The daily
   card archiver (`scripts/archive_cards.py`) walks the registry and needs no change.

The extractor maps the card's own DSO labels onto the canonical DSO keys (`const.py`), sets a
per-contract `regions` set for products that are not sold everywhere, and, if the card ships
ex-VAT numbers, sets `TaxOverlay.vat_rate` explicitly (the default `0.0` means "already
VAT-inclusive", `providers/base.py`). An ex-VAT snapshot is left exactly as the card prints
it; `_resolve.apply_vat` resolves it per config entry at the point the coordinator adopts it
(`_resolve_snapshot`, `snapshot_resolve.py`, called from `coordinator_snapshot.py`), because the snapshot caches above that point are shared between entries.

## Where to go next

- The refresh lifecycle, the full `CoordinatorData` shape, and every caching subtlety:
  [coordinator.md](coordinator.md).
- The tax, capacity, injection, and per-band math inside `compute_breakdown`:
  [pricing-model.md](pricing-model.md).
- The extractor protocol and dataclasses in depth: [provider-framework.md](provider-framework.md).
- The config and options wizard: [config-flow.md](config-flow.md).
- The ENTSO-E client and recorder backfill: [data-sources.md](data-sources.md).
- Sensors, services, and diagnostics: [entities.md](entities.md).
