# CI and testing

This document covers how the Belgian Electricity Prices integration is tested and released: the
fixture-driven pytest suite (`tests/`), the daily live extractor harness
(`scripts/live_check.py`) that fetches every supplier's real tariff card and asserts the
extractors still parse, the daily card archiver (`scripts/archive_cards.py`) that stores what
every extractor parsed in the `be_price_cards` repository, the six GitHub Actions workflows (`test.yml`,
`validate.yml`, `live_check.yml`, `archive_cards.yml`, `endpoint_probe.yml`, `autorelease.yml`),
and the exact local commands a contributor runs before committing. It also spells out the
version-bump policy that gates a release.

Related docs:

- [architecture.md](architecture.md) - module map and end-to-end data flow the tests exercise.
- [provider-framework.md](provider-framework.md) - the `SupplierExtractor` protocol and
  dataclasses (`FixedRates`, `VariableRates`, `DynamicRates`, `TimeOfUseRates`, `ImpactRates`,
  `InjectionRates`, `DsoOverlay`, `TaxOverlay`) that both the suite and the live harness validate.
- [coordinator.md](coordinator.md) - the refresh lifecycle and cache the runtime tests drive.
- [pricing-model.md](pricing-model.md) - `compute_breakdown` and the tax/injection/capacity math
  that `test_pricing.py` covers.
- [data-sources.md](data-sources.md) - the ENTSO-E spot client and recorder backfill covered by
  `test_api.py` and `test_backfill.py`.
- Per-provider docs under [providers/](providers/) - each names the fixtures its extractor is
  tested against.

## The test suite

Tests live under `tests/` and run with `pytest`. Configuration is in `pyproject.toml`: pytest is
in `asyncio_mode = "auto"` with `asyncio_default_fixture_loop_scope = "function"`
(`pyproject.toml`), so `async def test_*` functions run without an explicit `@pytest.mark.asyncio`
decorator and each test gets a fresh event loop. `testpaths = ["tests"]` keeps a run given no path
inside `tests/`: `tmp/` holds scratch worktrees and one-off scripts, and pytest imports every
`*_test.py` it finds, which once ran an old experiment that rewrote a live provider file.
`timeout = 60` (pytest-timeout, which the test harness already installs) fails a test that runs
past a minute, so a parser regression that loops forever fails its test instead of hanging the
job until its own 15-minute limit. The tests that lay out real cards with no text cached take
longer and carry their own `pytest.mark.timeout`, sized at about twice what each took on a loaded
Raspberry Pi 4 with the fixture text cache empty: `tests/test_bolt.py` and
`tests/test_bolt_sheets.py` (up to 254 s), `tests/test_live_check_bolt.py`, which lays out seven
of the same cards,
`tests/test_frank.py` (55 s), two tests in `tests/test_pdf_helpers.py` that read every
fixture card (382 s and 108 s), one in `tests/test_coordinator_runtime.py` that lays out two
Bolt cards, `tests/test_card_vat.py`, `tests/test_vat_rates.py`,
`tests/test_month_indexed_registry.py` and `tests/test_live_check_harness.py`, which lay out a
Bolt card among others (up to 73 s), the test of `tests/test_compare_own_contract.py` that lays
out the Bolt Variable card (90 s) and the one of `tests/test_coordinator_helpers.py` that lays
out an energie.be and a Frank card (77 s).

The recorder tests that write many statistics are sized on a Raspberry Pi 4 at load 11:
`tests/recorder/test_meter_tail_reads.py`, two of whose tests record a year and a half of
hourly statistics (556 s and 278 s there, 97 s and 59 s on the x86 runner at load 6), has
1200 s; `tests/recorder/test_meter_read_memo.py` (60 s) has 180 s;
`tests/recorder/test_daily_read_end.py`, `tests/recorder/test_meter_outage.py`,
`tests/recorder/test_imported_history.py` and
`tests/recorder/test_meter_reset_walk.py` (up to 39 s) have 120 s. They time out with
pytest-timeout's thread method, which ends the process: a test stopped while a worker thread
waits on the recorder would otherwise hang in its teardown.

The integration is a Home Assistant custom component, so the suite depends on
`pytest-homeassistant-custom-component`, or on a current release Home Assistant's own
`pytest-homeassistant` (they supply the `hass` fixture, and `MockConfigEntry` through
`tests/harness.py`; see [test.yml](#testyml---tests))
and, for time-pinned tests, `pytest-freezer` (the `freezer` fixture). `tests/conftest.py`
inserts the repo root onto `sys.path` (`tests/conftest.py`) so
`custom_components.be_electricity_prices` imports without an installed package, and an autouse
fixture enables custom-component loading for every test that requests `hass`
(`tests/conftest.py`).

### Layout: one module per provider plus cross-cutting modules

There is roughly one test module per extractor, plus a set of modules covering the shared
machinery.

| Test module | Covers |
| --- | --- |
| `tests/test_aspiravi.py` | Aspiravi Energy extractor |
| `tests/test_belvus.py` | Belvus extractor |
| `tests/test_bolt.py` | Bolt extractor (`providers/bolt.py`) |
| `tests/test_bolt_sheets.py` | Bolt's cards of January 2027, printed on sheets, one per region (`_bolt_sheets.py`): their figures, the refusal of another region's card and of a card that does not add up or prints a price, a levy or a network figure the reader does not take, the leg each settlement bills, and the certificates billed once whenever the contract was signed, the card each region reads as the listing moves, and Plenty Online read beside the Online card of its own day |
| `tests/test_walloon_network_2027.py` | Eneco's and EnergyVision's Walloon cards of January 2027 billed the CWaPE's grid for ORES and AIEG once read, on the card's table until then, and not in Flanders |
| `tests/test_bolt_network.py` | Bolt's Walloon and Brussels cards from 2027 on naming the year before's network table (`network_year`, `_bolt_overlays.py`): the areas billed the regulator's sheet of the year once read, home and professional, the card's table until then and for a month of 2026, no sheet read in Flanders, and a home on another supplier quoted the same |
| `tests/test_bolt_quarter.py` | `scripts/bolt_quarter.py`, the indices of a quarter no Bolt card prints: the third quarter of 2026 reproducing the October card's table from the published workbooks and day-ahead, a source that fails or is short, which card asks for it, and an installation taking the settled row, on Synergrid's curves by quarter-hour (`tests/fixtures/bolt_quarter_curves_2026_q3.json`) |
| `tests/test_button.py` | The Refresh tariff card button (`button.py`): a press within a quarter of an hour of the last full tick is refused and says when it can fetch again, one after it fetches |
| `tests/test_cociter.py` | Cociter extractor |
| `tests/test_custom.py` | Expert custom-formula supplier: its config flow, snapshot build and pricing |
| `tests/test_custom_monthly_meters.py` | The custom monthly-average mode's formula per meter and its Belpex RLP index, on TotalEnergies' group-purchase card |
| `tests/test_dats24.py` | DATS 24 extractor |
| `tests/test_dats24_transferred.py` | DATS 24's withdrawn product for the households EnergyVision took over: setup and its refused signing months, a kept entry, the signing card, the network after the last card |
| `tests/test_dots.py` | Dots Energy extractor |
| `tests/test_early_card.py` | A card put up before its month (`snapshot_store._not_begun`): the running month's own card from the supplier's archive stands in, else the card held until midnight, else the early card; ISO titles read, a held card of a month not begun keeps nothing back |
| `tests/test_held_card.py` | With the card archive switched off, the card an entry held as its month ended, filed as that month's (`_SnapshotMixin._file_ended_card`, `file_held_card`): which month, what is never filed, a correction, a restart, and the answers that take its place |
| `tests/test_ebem.py` | EBEM extractor |
| `tests/test_ebem_2027.py` | EBEM's cards from January 2027: each product with its feed-in card, the green costs taken out of the formulas, the cards refused, their names on the listing, December 2026 left unsettled |
| `tests/test_energy_rate.py` | The energy_rate action (`energy_rate.py`): each register's price per month on its own card or the card in hand, a dynamic or month-indexed time-of-use month weighted on the load profile per register, each year on its own curve, the last closed month's spot or index for the hours and months still to come, which a broken card of that month does not fail, `provisional` and `stand_in_card` (the running month's until its card is out, not a price locked at signing), the months it refuses or cannot price, and a profile read without loading it into the entry |
| `tests/test_ecofix.py` | Ecofix extractor |
| `tests/test_ecopower.py` | Ecopower extractor |
| `tests/test_elegant.py` | Elegant extractor |
| `tests/test_elegant_2027.py` | Elegant's files of January 2027 (`providers/_elegant_2027.py`): the consumption card and the feed-in card in one PDF, the archive's copy crediting on the other index, a closed month settled on the index each leg names, and a card that reads otherwise refused |
| `tests/test_eneco.py` | Eneco extractor |
| `tests/test_eneco_2027.py` | Eneco's cards from January 2027: one per region with its feed-in card, the green cost in the price, and the months settled on Eneco's index document |
| `tests/test_energiebe.py` | energie.be extractor |
| `tests/test_energy_fund.py` | The non-residential energy fund read from vlaanderen.be (`energy_fund.py`) for a Flemish connection nobody is domiciled at: the parser and its checks, a crafted page read in time linear in its length, the domicile gate and its resolution per delivery year, the store round trip and the daily read with its backoff |
| `tests/test_energyknights.py` | Energy Knights extractor |
| `tests/test_energyknights_2027.py` | Energy Knights' cards from January 2027: the formulas held to their prices and components, the green costs taken out, Essentia on the plain mean, the feed-in card of the same days, the cards refused |
| `tests/test_energyvision.py` | EnergyVision extractor |
| `tests/test_energyvision_2027.py` | EnergyVision's cards of January 2027 (`providers/_energyvision_2027.py`): each product with the feed-in card beside it, the green cost taken out of the printed price and paid once on either side of January, the shared table page, and a card that changed, or does not say that cost is included, refused |
| `tests/test_energyvision_index.py` | EnergyVision's document index (`providers/_energyvision_index.py`) on the listing, its script and the documents after its snapshot as read on 18 December 2026: walked from where it stopped, held for an hour and the script for a day, paths held to the site's files; the later version in force on a day, for today's card, the probe, a closed month and the signing day (`fetch_on_day`); December's second GS1800V version running to the end of December with no welcome discount; an index counting only once a walk ran to its end, a fetch failing rather than take the first version, a 403 or 429 asked again, a failure past the last document failing the walk, failed ids kept across a cut-off walk, a document off the site no card, the daily re-walk from the snapshot, the card name read off the file alone in a bounded path, only listed products looked up, and a replay reading the row's own cards |
| `tests/test_energyvision_goedkope_stroom.py` | The withdrawn Goedkope stroom off its last card: the tranche, formula and feed-in it prints, the units against the published index, the tier fold, every month read off that card and the 2026 network off Fluvius's sheet |
| `tests/test_engie.py` | Engie extractor |
| `tests/test_live_check_refusals.py` | A site behind the cards that answers the live check 403 gets an extractor row of its own, where a timeout or a server error passes (`_check_refusals`, `scripts/live_check.py`) |
| `tests/test_excise_law.py` | The federal excise read from article 419 on Justel (`excise_law.py`), the household schedule read from its archived copy, started after the transition its law fixed and billed on a card standing in for one of its months, their store round trip, `resolve_federal_excise` billing the law, and a crafted page read in time linear in its length |
| `tests/test_brugel.py` | Brugel's published Sibelga power term (`brugel.py`) and the card it completes, and a custom Brussels entry's network read off the same sheet, on the real 2026 and 2027 sheets, each asked under its own file name |
| `tests/test_fluvius.py` | The VREG network ceiling and capacity floor read off Fluvius's yearly tariff sheet (`fluvius.py`), on two real workbooks, the analog meter's kWh surcharge and a custom entry's network rates read off the entry's own area sheet, the year before standing in for a sheet not read, and the restart that has to put the ceiling back on a stored card, from the entry's store while Fluvius does not answer, and each sheet parsed off the event loop |
| `tests/test_cwape.py` | The CWaPE's approved Walloon grids (`cwape.py`): each operator's 2026 grid against the CWaPE's own summary, REW's off its PDF, the transport grid, the grid valid on a month and the year before standing in, RESA's 2027 sheet whose period ends in January, its 2028 grid off the PDF where the workbook gives none, and the listing, the reads and the backoff on the real files and listing of 5 November 2026, a sheet listed many times read once, and a listing past its cap refused before it is parsed |
| `tests/test_analog_replaced.py` | An analog meter Fluvius replaced during the year (`CONF_ANALOG_REPLACED`): the day asked at setup and once on an entry that never answered it, a blank answer kept so it is not asked again, and when Edit settings unticks the box or picks a meter or contract only a digital meter carries, a switch to a dynamic contract included, refused in the future, shown again to change while the day held falls in this year or the last, with the box removing it since the date field cannot be emptied, left blank for a box ticked by mistake, dropped when it is ticked again, a day given on the smart meter counting on a social entry, the digital meter's mean leaving out the months before it; the days before it billed as analog on the per-day and the hourly walk, a month split per day, the backfill meeting the live figure, a quoted card, a restart and a recorded switch; Engie Basic Online in Antwerpen replaced on 1 July bills 1158,70 EUR rather than 1176,66 |
| `tests/test_capacity_meters.py` | The Flemish capacity charge per meter (`bills_capacity`, `fees.py`): none of its own on an exclusive-night circuit, analog or digital, whose quarter-hours or flat amount Fluvius bills with the main meter's, so no peak tracked, no capacity sensors or peak reset in the options menu, and no capacity step in the flow; on an analog meter (`analog_meter`, `snapshot_resolve.py`) the minimum peak's charge, the area's analog kWh rate and no ceiling, read on the tick with the year before standing in, asked on the meter step and kept for an earlier contract |
| `tests/test_creg_ev.py` | The CREG home charging reimbursement rate and the sensor that carries it |
| `tests/test_synergrid_rlp.py` | Synergrid RLP profile fetch and parse (the binary workbook to 2026, the XML one from 2027, and the year's link on the download page) and the RLP-weighted month mean |
| `tests/test_synergrid_spp.py` | Synergrid SPP profile fetch and parse and the SPP-weighted custom injection |
| `tests/test_workbook_zip.py` | The workbook zips Synergrid, Fluvius and the CWaPE publish, read only through a budget of what their members really inflate to (`WorkbookZip`, `synergrid.py`), and the shape the Synergrid sheets, binary and XML, are held to while they are read |
| `tests/test_vat_rates.py` | The VAT rate of the month billed (`vat_rates.py`) and where it reaches a card |
| `tests/test_vat_table.py` | The archive's VAT table: the consensus `scripts/archive_cards.py` writes from the cards and `vat_rates.py` reading it |
| `tests/test_law_archive.py` | The archive's law table: what `scripts/archive_cards.py` writes from the law, `law_archive.py` reading it, and the months `excise_law.py` bills on it |
| `tests/test_network_archive.py` | The archive's network table (`network_archive.py`): each DSO's month read whole or not at all, kept until a table replaces it, read by a custom entry taking its network from a sheet and kept in its store |
| `tests/test_new_year_network.py` | A card billed in a year other than its own (`network_year.py`): its months of the new year on Fluvius's, Brugel's and the CWaPE's sheet of that year once read and on the card's table until then, the year before's sheet not counting, a card of the new year or with no date left alone, the social tariff keeping the CREG's network in each region, the coordinator's stamp, the sheet read for a later or an earlier year, a walk's month of the card's own year on its table, its fees included, a month of an earlier year on that year's sheet, a custom entry's included, the hours of 1 January in the table of 31 December and a restart around that midnight, and a candidate still on a card of the year before quoted on the new year's sheet on the one-off page and in the ranking |
| `tests/test_withdrawn_network.py` | A withdrawn product's network past its last card's year (`past_last_card`, `snapshot_resolve.py`): the Fluvius, Brugel and CWaPE sheets on real withdrawn cards, the year before standing in, the walk's months (`_proxy_for_month`), the sheet read and the store, a sheet read after the card was resolved and what the card archive kept of it, the backfill's hold for a sheet not read, the hold and the resolver agreeing on every withdrawn product's year, and no other region's sheet |
| `tests/test_card_vat.py` | The VAT basis each card records: the rate it states, or the one its parser grossed a formula by |
| `tests/test_frank.py` | Frank Energie extractor |
| `tests/test_frank_variable.py` | Frank Energie's variable tiers, on their real cards |
| `tests/test_frank_2027.py` | Frank Energie's January 2027 cards: the green costs in the formula billed once, the index's new name, a file named without its year |
| `tests/test_luminus.py` | Luminus extractor |
| `tests/test_luminus_sheets.py` | Luminus and its social card on the January 2027 layout, the feed-in on a sheet of its own (`_luminus_sheets.py`): every figure of six cards, and a sheet not filled in refused |
| `tests/test_mega.py` | Mega extractor |
| `tests/test_mega_feed_in.py` | The feed-in cards Mega files apart since January 2027 |
| `tests/test_octaplus.py` | OCTA+ extractor |
| `tests/test_octaplus_2027.py` | OCTA+ cards since January 2027: the green cost taken out of the price, formulas on the plain monthly mean, one excise column, the network off the regulator's sheet, no feed-in price, and the formula signed for in 2026 kept |
| `tests/test_signed_fee.py` | A yearly fee typed on a variable, time-of-use or Tarif Impact contract (issue #224): it replaces the card's fee and nothing else, 0 included, from the contract's first month on; never one left with another contract's per-kWh figures, billed or offered; without VAT for a business that deducts it; not asked on the social tariff or a custom entry |
| `tests/test_typed_welcome_discount.py` | A welcome discount typed on the signing-rate step (issue #234): it takes the place of the card's own on the entry's contract alone, the feed-in bonus kept, 0 included, whatever withholds the card's; asked with a contract start date only, checked, kept, cleared and left with the contract a switch ends |
| `tests/test_signing_card.py` | The signing card read by the day signed (`signing_card.py`): the day typed with the box ticked, else the start of supply in the card's month, on the entry's own contract and a closed month; read once, a month with one card answering None, a failed read falling back and holding the backfill, the automatic one for twelve hours of failures in a row at most, unless the day's card is held, nothing read under `cached_only`, setup's first tick reading no day while the background fill and the next tick price it, an entry naming neither day taking today's path, a closed first year walked again once the day's card arrives, and the `signing_cards` store rows, saved and restored by the coordinator |
| `tests/test_social.py` | Social tariff extractor: the CREG quarterly card, the protected customer's excise, the feed-in on Engie's and Luminus's social cards and the index a closed month or quarter of it settles on |
| `tests/test_totalenergies.py` | TotalEnergies extractor |
| `tests/test_totalenergies_smart.py` | TotalEnergies' myComfort Smart and Smart Fixe (issue #220): the three bands and their formulas on the December 2026 cards of every region, the hours, the network left alone, the settlement, a fixed contract's own bands |
| `tests/test_totalenergies_pro.py` | TotalEnergies' professional cards |
| `tests/test_trevion.py` | Trevion extractor |
| `tests/test_wasewind.py` | Wase Wind extractor |
| `tests/test_pricing.py` | `pricing.compute_breakdown` and its helpers (energy, network, taxes, TOU/offpeak, holidays, impact bands, meter fixed fee) |
| `tests/test_coordinator_runtime.py` | `BePricesCoordinator` force-refresh, stale-snapshot Repairs issue, shared caches |
| `tests/test_coordinator_helpers.py` | Coordinator helper functions in isolation |
| `tests/test_included.py` | Every rate and formula base loses a cost the prices include |
| `tests/test_init.py` | Entry setup: the current-year-cost unique_id migration and the time listeners `async_setup_entry` registers, the daily ranking's wait for a tick of its day (`_priced_since`) among them |
| `tests/test_setup_meter_reads.py` | What setup reads from the recorder (issue #107) |
| `tests/test_service_access.py` | Who may call the actions: the refresh and the statistics backfill are for administrators and automations |
| `tests/test_cancelled_refresh.py` | A refresh whose caller is cancelled goes on to its end, the next one waits for it, and one whose entry is reloaded, removed or stopped ends with it (`_async_refresh`, `coordinator.py`) |
| `tests/test_fetch_pacing.py` | A plain user's `update_entity` within a quarter of an hour of the last tick asks neither the supplier's probe nor ENTSO-E, the hourly tick still does, a failed tick is not read as recovered by a held refresh, an entry set up on a card it cannot read is held too, and a forced refresh, a reprice and the midnight rebuild right after the month's close still tick (`MIN_FETCH_INTERVAL`) |
| `tests/test_snapshot_codec.py` | The snapshot codec against rows other versions wrote or will write, and an archive row refused when a figure is not one of its unit |
| `tests/test_month_card_eviction.py` | A month row's first fetch against an eviction of its supplier, contract and region (`month_card`, `evict_shared_caches`) |
| `tests/test_snapshot_areas.py` | A month's card short of the entry's network area, completed from the nearest card of its calendar year that prints it (`_with_nearest_area`, per supplier on the policy) |
| `tests/test_month_indexed_registry.py` | The registry's `month_indexed_energy` flag against what the parsers read |
| `tests/test_supplier_switch.py` | A recorded supplier switch: the earlier contracts, their days and cost (`contract_periods.py`), the options step and the backfill split |
| `tests/test_projected_volume.py` | Rolling-year and projected calendar-year consumption and injection |
| `tests/test_year_end_cost.py` | The year's bill as it will stand on 31 December (`year_end_cost.py`, `year_ahead.py`) |
| `tests/test_config_flow_energy_defaults.py` | Config-flow wizard defaults |
| `tests/test_options_flow.py` | Options-flow reconfiguration |
| `tests/test_config_flow_unique_id.py` | The uniqueness key a new config entry claims |
| `tests/test_gt_flow.py` | Where the setup flow lands for every offered contract, and the unreachable ENTSO-E key choice |
| `tests/test_day_hours.py` | The Flemish day hours option (issue #131): the 06:00 to 21:00 schedule, the bill on both legs and the meter step that asks it |
| `tests/test_compare_direct_debit.py` | Direct debit on the comparison pages |
| `tests/test_green_option.py` | The green electricity option of the cards that price one: the readers, the setup step and its resolution |
| `tests/test_minimum_fee.py` | The standing charge a contract left early still owes: the clause on a card of each supplier that has one, the share left by its term, whom it was left for and when it was signed, and the last bill holding it |
| `tests/test_loyalty.py` | The loyalty discount of Luminus's Comfy cards: the reader on both wordings, who is owed it, its share by the day and over the year ahead, the notice asking how the household pays, and the projection and comparison page taking it off |
| `tests/test_compare_own_contract.py` | Quoting the household's own contract on the comparison page |
| `tests/test_compare_picked_regime.py` | The own contract under a solar regime picked on the comparison page: priced on the page's day-ahead like the one quoted beside it, the contracts before a switch included, and the notes leaving its sensor out |
| `tests/test_compare_profiles.py` | The Synergrid curves a compared card's own index is weighted by: the entry's own, else the installation's, the nightly ranking's fetch, the `NO PROFILE` tag on a row priced without one, the `~` mark on a provisional price, the one line said instead of a tag when there is no day-ahead source, each caveat once on the one-off quote |
| `tests/test_compare_unread.py` | The comparison pages when the recorder does not answer for a meter: the step that asks again with the answers kept, the stored ranking left as it was, and a home without a recorder still quoted on the default |
| `tests/test_compare_year.py` | The year to date of the comparison pages: what a month of another contract takes to be billed on its own card and index, the days the page reads for it, the reason given where one is missing |
| `tests/test_daily_compare.py` | The opt-in daily supplier ranking and the sensor it feeds |
| `tests/test_bill_cost.py` | The bill_cost action (`bill_cost.py`): a closed run of days as one window of the year's walk, a compensation net settled across 1 January, each hour on its own year's profile, the days it refuses, and `covered` false when a day or hour went unpriced or an exported hour uncredited, a month is on a stand-in card (the running month while the card in hand is last month's, not a withdrawn product's months after its last card, nor a custom entry's, nor one whose card names no month) or listed in `months_not_read` (its green energy cost look-back passed a card not read, which `tests/test_luminus.py` drives on real Luminus cards), a month's network sheet could not be read just now (`network_months_not_read`), the card the contract was signed on could not be read just now (`signing_month_not_read`), a month is priced on its own card since the contract's terms are not known (`months_on_own_card`), a year was weighted on another year's profile curve (`profiles_not_read`), a recorder read failed, or a meter has no reading for a day of the window (`meters_silent`), by the day and by the hour |
| `tests/test_bill_parts.py` | The parts the running bill names (energy, green contribution, network and taxes, fees, feed-in credit) add up to it, on real cards, by the day and by the hour, on a card priced without VAT too |
| `tests/test_bill_check.py` | An Eneco bill's unit prices held to the entry's own (`bill_check.py`), the sensor, its Repairs card and the picker |
| `tests/test_sensor_helpers.py` | Sensor value/attribute helpers |
| `tests/test_binary_sensor.py` | The `tomorrow_prices_available` binary sensor |
| `tests/test_bi_hourly_sensors.py` | The static peak and off-peak price sensors (pull request #98) |
| `tests/test_reminder_sensor.py` | The contract end date renewal reminder sensor |
| `tests/test_peak_reset.py` | The Flemish monthly peak reset: offered in the options flow only where a peak is billed, reached by administrators only, cleared once confirmed, and the old button's registry row removed at setup |
| `tests/test_peak_export.py` | The monthly peaks file of Mijn Fluvius: the reporter's own sample read, each departure from its layout refused, and the options steps through Home Assistant's upload, which replace a month measured and keep one Fluvius has no peak for |
| `tests/test_peak_statistics.py` | Past monthly peaks off a DSMR meter's statistics: each month's last hour, the month before's carried-over maximum and unmeasured months left out, offered only on the dsmr monthly peak entity, and banked once confirmed without replacing a measured month |
| `tests/test_api.py` | Day-ahead clients: ENTSO-E, energy-charts, SMARD and the fallback chain (`api.py`) |
| `tests/test_keyless_spots.py` | The keyless setting: no-key fetches, the backfill, and every branch that asks `spots_available` |
| `tests/test_backfill.py` | Recorder cost-statistics backfill |
| `tests/test_previous_cards.py` | The card of the month an earlier contract of the year ended in, kept by the entry (`period_cards.py`): the days stay on it over the month's end, a restart, an older card shown again and a site or an archive that does not answer; a peak, a meter or a card put right still reaches them; the month's settled card goes before it, and the one shown now where a later card settles the price; the backfill, a what-if and the welcome credit follow it; another entry on the contract reads and asks for what it would without; which card is the month's, by Belgium's calendar; a damaged store |
| `tests/test_price_history.py` | The daily price history check: the twelve months watched and the present terms' first whole month (the card's month, or the day signed on), the legs watched (a solar-weighted feed-in and a day-ahead mean included), a month settled only once every leg is, one still open two weeks on written once and again once settled, a mean on the day-ahead counting only once its month's prices are in, a feed-in counting only on the injection regime, the figures alone counting (a fee edit moves nothing, the feed-in's register mark does), a month written once settled and again only if revised, never back to the provisional rate, never on today's card or before the watch or the terms, a month not written whole tried again, one the recorder holds nothing of at either end left alone, nothing without a card, a recorder or a series, no check while the automatic backfill has days to write, an unload midway, a month on two meters, once a day from the running month, and the store across a restart, an edit and a garbled day; `tests/test_setup_meter_reads.py` holds the real setup to leaving the check to the refresh after it |
| `tests/test_price_history_curves.py` | The months a backfill wrote without their Synergrid curve, on real Bolt, Eneco and Energy Knights cards: written right once by the daily check when the curve is in, by setup's backfill as by a service call and over a restart, none before; a month already on its curve never written without it (the curve in the store, lost, or last year's held); only whole months on the present terms, none after an edit, none where no curve prices the entry; stored before the rows |
| `tests/test_backfill_pending.py` | An automatic backfill cut short between its two legs (a reload, a restart or an error in the cost walk) writes the running cost at the next setup, beside a service call too, and one that completed leaves the next setup nothing to do; a signing day that never reads holds the history of a new entry back for half a day, and a service call for as long as it fails |
| `tests/test_diagnostics.py` | Diagnostics dump |
| `tests/test_markdown_text.py` | Text from a supplier's server reaches the Repairs cards, the fix flow, the compare page and the ranking escaped (`escape_markdown`, `markdown_text.py`): every ASCII punctuation character backslash-escaped, so no link or image forms |
| `tests/test_meter_log_names.py` | Every log line about a meter, warning or debug, names the setting holding it (`meter_setting`, `meter_settings`, `energy_meters.py`), never the household's own entity id, which diagnostics redact |
| `tests/test_meter_outages.py` | A meter outage's energy shared out over its days, never across a sum the recorder started over or a first row dropped for what it carried (by the hour, wherever the hour right before the window is missing), a carrying meter read from before its window, and a restart read off last year landing on the day read ahead (`meter_outages.py`, `_daily_kwh`, `_read_deltas`, `_recorder_deltas`) |
| `tests/test_icons.py` | `icons.json` names only real entities and services, and gives every entity without a device class an icon |
| `tests/test_repairs.py` | The stale-card Repairs fix flow (`repairs.py`) |
| `tests/test_discover.py` | Every supplier's `discover()` against a frozen listing snippet |
| `tests/test_archive_errors.py` | Every provider's archive lookup (`fetch_for_month`) raises on a transient failure |
| `tests/test_window_service.py` | The window search behind the `cheapest_window` and `most_expensive_window` services |
| `tests/test_pdf_helpers.py` | Shared PDF fetching and text extraction (`providers/_pdf.py`, `providers/_pdf_payload.py`, `providers/_pdf_render.py`) |
| `tests/test_fixture_text_cache.py` | A fixture text reaches the disk before it takes the card's name in the cache (`fixture_text`, `tests/__init__.py`) |
| `tests/test_running_month.py` | A comparison's candidates priced on the running month's or quarter's index as the own contract is: the same card on both sides costs the same year, a month short of a day or with no source leaves the printed rate, so does a key typed on the page beside an own card on its printed rate, an hourly feed-in stays hourly, one fetch per period, the one-off quote alike |
| `tests/test_redirect_hops.py` | Every redirect hop is checked before it is asked (`checked_request`, `providers/_pdf.py`), over a local TLS server and a stand-in LAN device that records every connection, and Dots's card redirect is followed on its own site and never off it; the scripts' own requests (the live check's Mega professional HEAD, the endpoint probe, the card archive's kept card download) are held to it too, and read their bodies under the integration's caps (`read_capped`), the probe a page or an API answer under the text one |
| `tests/test_markup.py` | The tags taken out of a fetched page (`providers/_markup.py`): every real page the suite holds reads as through the plain pattern, and a page of stray brackets costs its length |
| `tests/test_parse.py` | The shared card readers of `providers/_parse.py` on crafted card text: the Brussels OSP table, the ORES sub-area rows and the degressive excise rows cost the length of the text, and `LINE_BREAK` reads what `\s*\n\s*` reads |
| `tests/test_link_site.py` | A card link read off Cociter's, Aspiravi's or Trevion's page is followed only on that page's own site, and one read off Ecopower's pages, Eneco's listing, energie.be's APIs or Frank's Sanity answer only on that supplier's card host (`on_page_site`, `on_hosts`, `providers/_links.py`) |
| `tests/test_message_cut.py` | A failure's message is cut where last_error keeps it: the shared fetch's, a failed tick's and ENTSO-E's, the `entsoe_auth_failed` Repairs card included, and half a surrogate pair in one can still be sent to the frontend |
| `tests/test_module_size.py` | Every module of the integration stays under a thousand lines |
| `tests/test_manifest.py` | The Home Assistant floor `hacs.json` declares, and the README and `docs/architecture.md` repeat, is the release `requirements-dev.txt` pins for the suite |
| `tests/test_card_without_feed_in.py` | A card that gives no feed-in price is refused rather than read with none, on Bolt's, Ecopower's, Eneco's and Engie's cards |
| `tests/test_green_cost_2027.py` | A contract signed in 2026 pays the green cost the running card prints, one signed in January 2027 the one in its own price, on Frank's, EBEM's and Energy Knights' cards |
| `tests/test_live_card_short_of_an_area.py` | A live card missing the table of a network area is refused rather than served short, and the error carries it for the archive |
| `tests/test_live_check_harness.py` | The live check (`scripts/live_check.py`): its failure containment, the expectations it holds cards to, and the workflow's retry loop |
| `tests/test_live_check_consensus.py` | The live check's comparisons of one supplier's archived cards with another's: the VREG ceiling read off a text holding half a surrogate pair, and a card naming another year's network left out of the network figures while one still printing last year's fails |
| `tests/test_live_check_bolt.py` | The live check's Bolt rows with January 2027's Online cards linked beside December's others (`_check_bolt`): Plenty Online read beside the Online card of its own day, each region's own Online card read though none is linked, the regions Bolt files no Plenty Online card for reported as known until February's is due, and a misread card or a missing one of another product still filed |
| `tests/test_archive_cards.py` | `scripts/archive_cards.py`, the daily writer behind the card archive |
| `tests/test_card_finder.py` | `scripts/card_finder.py`, the live check's search for a card that moved, replayed on November 2026's moves |
| `tests/test_month_jump.py` | `scripts/month_jump.py` and the live check's `_check_month_jumps`: Mega's May 2025 PV forfait misread found from the archive's own rows, the factor, sign and minimum-change rules, the figures left out, the newest row held to the month before only, structural figures and allowances that lapse, a row that is no card skipped |
| `tests/test_month_registers.py` | Bolt's variable cards billed on each month's own register indices (issue #223): the third quarter of 2026 reproducing the card's table, each month's own indices against the household's invoices, both 2026 clock changes, a closed and the running month rebuilt, a thin month, a keyless entry and Luminus ComfyFlex left as they are, a signing cohort and the feed-in formula it signed, the live feed-in following the running month, a comparison quote and the per-bucket memo (`month_registers.py`), on real profile rows and day-ahead (`tests/fixtures/bolt_register_months_2026.json`) |
| `tests/test_moved.py` | `providers/_moved.py`, the registry reading a moved card where its supplier lists it, on the same moves, a search that fails leaving the usual answer, and a listing of thousands of names compared on its first hundred |
| `tests/test_card_not_listed.py` | A product its supplier's listing no longer links: a card missing beside the others, a page not read where it links none |
| `tests/test_card_texts.py` | `scripts/card_texts.py`, the card archive's texts as a render cache |
| `tests/test_file_ci_issue.py` | `scripts/file_ci_issue.sh`: one issue per problem, one comment per cooldown |
| `tests/test_gate_pytest.py` | `scripts/gate_pytest.sh` installs the floor again when the manifest, `requirements-dev.txt` or the interpreter moves |
| `tests/test_autorelease.py` | The release job of `autorelease.yml` against a scratch origin and a fake `gh`, and every workflow's token permissions |
| `tests/test_doc_ref_check.py` | The doc reference checker (`scripts/doc_ref_check.py`) on a docs tree of its own |
| `tests/test_flow_decimal.py` | Typed figures read with a decimal comma or point (`flow_decimal.py`): a blank one dropped, anything else or a figure past its field's bounds refused, a stored one shown without an exponent |

Shared helpers live in `tests/__init__.py`:

- `make_snapshot(...)` builds a `SupplierSnapshot` with sensible defaults (a canonical Wallonia
  fixed-rate snapshot under ORES) so a pricing or coordinator test can override just the one field
  it cares about (`tests/__init__.py`).
- `fixture_text(name, *, layout=False, aligned=False)` reads a fixture PDF and runs it through the
  real extractor, `extract_pdf_text` (pypdf) by default, `extract_pdf_text_layout` (pdfplumber)
  when `layout=True` for the column-positional cards (Bolt, DATS 24, Ecopower, TotalEnergies), or
  `extract_pdf_text_aligned` with OCTA+'s word joining when `aligned=True`, which Dots's cards are
  read with too (`tests/__init__.py`).
  Reading the cards is most of what the suite spends, so the text is kept on disk across runs
  under `tmp/fixture_text/`, one directory per extractor: the directory is named by a digest of
  what the card archive stamps a stored text with (`card_texts.readers_line`): the render code in
  `providers/_pdf_render.py`, the decode bound in `providers/_pdf_bound.py`,
  `providers/_pdf_bound_pdfminer.py` and `providers/_pdf_bound_pypdf.py` and the pypdf and
  pdfplumber versions, and each file by the PDF's own
  digest and the mode, so a changed card, extractor or reader is read afresh rather than served
  stale. Each file is written aside, synced and renamed into place, so a crash mid-run never
  leaves an empty text under a card's name. `BE_FIXTURE_TEXT_CACHE` moves it; `scripts/gate.sh` points its throwaway worktree at the
  main checkout's, and `test.yml` keeps it between runs with `actions/cache`. Within a process it
  is also `lru_cache`d, so a fixture rewritten mid-session keeps its old text until
  `fixture_text.cache_clear()` or a restart; the copy on disk needs nothing, being keyed on the
  new bytes.

### The fixture-driven pattern

Extractor tests do not hit the network. Each supplier's real published card is captured once and
committed under `tests/fixtures/`:

- `tests/fixtures/*.pdf` are frozen copies of real tariff-card PDFs (for example
  `eneco_fix.pdf`, `bolt_variable.pdf`, `cociter_var_2604.pdf`, `frank_dynamic_slim_may.pdf`).
  Multiple dated fixtures per supplier capture format changes and historical-bug reproductions
  (for example the several `ecopower_burgerstroom_*` cards and `cociter_var_2512.pdf` versus
  `cociter_var_2604.pdf`).
- `tests/fixtures/discover/*.html` are frozen snippets of each supplier's listing page, one per
  supplier (`bolt.html`, `mega.html`, `octaplus.html`, and so on), used by `tests/test_discover.py`.
  A supplier that advertises its cards on more than one page gets one snippet per page:
  EnergyVision has `energyvision.html` for its own listing, `energyvision_tariefkaarten.js`
  for the catalogue of the script that listing draws its cards with (written for the tests
  in the script's shape, not a copy of it), and `brusol_gs1800v.html` / `brusol_grs.html`
  for the Brussels products, which are published on another site entirely.

A provider test feeds the fixture text through the same parse path the coordinator uses and
asserts the resulting `SupplierSnapshot` (energy rates, per-DSO overlays, taxes, injection,
publication label). This is why the tests are deterministic and fast while the extractor logic is
still exercised end-to-end against genuine supplier output.

`tests/test_discover.py` drives each supplier's `discover()` against its saved listing snippet
through a minimal `aiohttp.ClientResponse` stand-in, `_FakeResponse` (`tests/test_discover.py`),
and asserts the discovered product set matches the registry exactly. A regex regression that drops
a product, or a fixture refresh that grows the catalogue, fails fast.

### Europe/Brussels timezone pin

`tests/conftest.py` has an autouse fixture `_force_brussels_timezone` that pins every test to
`Europe/Brussels` (`tests/conftest.py`). This is load-bearing, not cosmetic. The
`pytest-homeassistant-custom-component` `hass` fixture defaults to `US/Pacific`; for a
Belgian-electricity integration that default hides DST transitions, off-peak window boundaries,
and per-month archive bugs that would surface in production. The fixture has two branches:

- If the test requests `hass`, it sets the timezone on the running Home Assistant instance via
  `hass.config.async_set_time_zone("Europe/Brussels")` on the loop `hass` owns
  (`tests/conftest.py`).
- Otherwise it swaps `homeassistant.util.dt`'s default timezone for the duration of the test and
  restores it afterwards (`tests/conftest.py`).

The fixture stays synchronous on purpose: pytest-asyncio auto mode would otherwise wrap an async
autouse fixture in a second `asyncio.Runner` that cannot run while the `hass` loop is already up.
The comment at `tests/conftest.py` documents this constraint. When you write time-sensitive
tests (offpeak windows, YTD backfill boundaries, monthly archive keys), assume Brussels local
time and do not reintroduce a US default.

### `tests/recorder/`: tests that need a real recorder database

Both autouse fixtures above resolve `hass`, and `recorder_mock` cannot run under them: its
`recorder_db_url` dependency asserts `hass_fixture_setup` is still empty, i.e. the database must
be built *before* `hass` exists. `tests/recorder/conftest.py` therefore overrides both by name,
as no-ops, for that directory only.

Do **not** instead make the parent fixtures resolve lazily via `getfixturevalue`. That was tried:
it changes fixture setup order so `hass` is no longer in `request.fixturenames` when the timezone
pin runs, which silently unpinned Brussels and broke six slot/DST tests. Keeping the override
local leaves the rest of the suite byte-identical.

Almost every backfill test mocks the recorder (`tests/test_backfill.py` patches
`recorder.get_instance`), which is right when the assertion is about *what we write*. Use
`tests/recorder/` only when the assertion is about *how HA compiles what we wrote* — currently
just the backfill→live `sum` seam, which is invisible to a mock, the automatic backfill's probe
finding the running cost it imported (`tests/recorder/test_backfill_probe.py`), what its clear
option leaves of a series (`tests/recorder/test_backfill_clear.py`), and how a meter
outage compiles (`tests/recorder/test_meter_outage.py`: a short one lands on the first day back,
a window beginning in it reads the day before it, a purged one starts the sum over, and a
totals sensor that was away does not displace the registers wired beside it), and
how a history imported by hand reads (`tests/recorder/test_imported_history.py`: the first
row of a delta import sits below zero, a register imported as the sum is not billed, by the
day, by the hour or read weeks apart, while a meter compiled from its reading keeps its first
day and one counting from zero loses it, readings weeks apart are shared out, from the first
one a read finds too, a gap the window begins in is dropped whichever side of zero the sums
are on, and a gap or a restart is logged only inside the window, and last
year's days in a gap that a January reading closes count for the year-end cost and the
projected volumes, but not on an hourly walk, nor a gap they begin in).

### mypy test-stub convention

Production code is type-checked with `mypy --strict`, but tests and helper scripts are checked
non-strict (see the workflows below). Several entity and coordinator tests substitute a
`types.SimpleNamespace` for the real coordinator or config entry when only a couple of attributes
are read (for example `entry.runtime_data = SimpleNamespace(data=...)` in
`tests/test_diagnostics.py`). That stub does not match the production signature, so the call
site is annotated with `# type: ignore[arg-type]` to keep the non-strict mypy pass clean, as in
`tests/test_capacity_meters.py` and `tests/test_ecopower.py`. The convention is to suppress at the
call site with `# type: ignore[arg-type]`, never to relax the production function signature to
accept the stub. `pyproject.toml` sets `explicit_package_bases = true` (`pyproject.toml`) so
mypy treats `custom_components/be_electricity_prices` and `tests/` as separate package roots
(neither carries a root `__init__.py`), matching how pytest collects them, and
`python_version = "3.13"`, the Python `test.yml` checks on, so a mypy run on a 3.14 interpreter
(the gate's venv) does not take 3.14's standard library for granted; it also silences
missing stubs for `pypdf`, `pdfplumber`, `pyxlsb`, `pytest_homeassistant_custom_component` and
`pytest_homeassistant` (`pyproject.toml`).

## scripts/doc_ref_check.py

The docs name files and the symbols inside them. They used to pin a line number as well, and a
line number is wrong the moment anything above it moves, which is most commits: 2630 of them
had to be re-derived on any branch that touched code, the sweep that did it went wrong more
than once in a single day, and a stale pin is worse than no pin because it sends a reader to a
line that now says something else. The numbers are gone. A file path and a symbol name are what
a reader greps for, and neither moves when a function grows.

Two tests keep them out, since this script never sees a pin at all: it reads a file name only
when a backtick closes right after it. `test_no_doc_pins_a_line_number` reads every doc and the
README, and `test_no_comment_in_the_code_pins_a_line_number` the code, the scripts and the
tests, for a pin after a file name in each spelling the docs have used: a colon and the number,
after the closing backtick too, a GitHub `#L` anchor, the word line or lines and the number, or
the number in backticks of its own after a comma (`tests/test_doc_ref_check.py`). The docs are
read whole, so a pin wrapped onto the next line is caught; a colon and a space is not, since
that is how prose introduces a list. In the code a pin to a workflow or a doc is refused in
comments only, because the checker's own tests quote its report, which names a doc's line the
same way.

What is left is what a RENAME breaks, which is the only way these can still rot:

| Check | Fails CI | Why |
| --- | --- | --- |
| a file a doc names does not exist | yes | the name is provably wrong: it was renamed or removed and the prose did not follow |
| a `file.md#anchor` names no heading | yes | same, for the pins into README the glossary carries |
| a markdown link names a `.md` file, or an anchor in one, that is not there | yes | the docs cross-link without backticks, so a renamed doc used to break every link into it while the check stayed green; resolved relative to the linking doc first, as a browser reads it |
| a private name in backticks, `_name` or `module._name`, that nothing in the tree defines | yes | a leading underscore is never a prose word, so a miss is a rename; read in every doc and the README, and a test helper, attribute, stored key or module name counts as defined, since the docs describe the tests too |
| any other symbol named beside a file that this tree does not define | no | printed for a human; most are prose words, Home Assistant's own names and service ids, and no rule separates those from a rename |

The last is deliberately not gated. Gating a count of it would put the docs back to needing an
edit whenever they grow, which is the thing this replaced.

An anchor is matched against its heading slugged the way GitHub slugs it: lowercased, punctuation
dropped, then each space a hyphen without collapsing the runs, and a repeated heading suffixed
`-1`, `-2`. Collapsing the runs passed a link from the EBEM doc into `docs/pricing-model.md`
that GitHub could not follow (`test_a_heading_is_slugged_the_way_github_slugs_it`).

A symbol written with its module, `module.symbol`, is checked where the last row cannot be:
`test_a_module_named_beside_a_symbol_still_binds_it` (`tests/test_doc_ref_check.py`) reads the
comments and strings of every Python file and every doc, and fails when the module named does not
bind the symbol and another module does. The 0.27.5 and August splits moved symbols out of their
modules and left 27 of these behind, fifteen of them sending the reader to `base` for the VAT
resolver. A method of the coordinator is exempt, since `coordinator.<method>` names the object and
its coordinator_* mixins define the method.

It runs in the `test` job (`.github/workflows/test.yml`), before the suite, needs no network or
fixtures, and reports in seconds, since it parses each file once however many lines name it
(`test_each_file_is_read_once`). `NOT_OURS` lists the names that are not files of this
repository and never will be: what a workflow writes into the cards repository or as a job
artefact, the framework doc's `providers/foo.py` placeholder, and Home Assistant's own
`sensor/recorder.py`. A doc naming one of those is correct, and resolving it is not the point.

## scripts/live_check.py

The test suite proves the extractors parse the frozen fixtures. It cannot prove that a supplier
has not silently reworked its live card. `scripts/live_check.py` closes that gap: it walks every
registered `(supplier, contract, region)` tuple, fetches the supplier's real publication over the
network, parses it, and asserts the resulting snapshot is structurally sane (energy populated,
expected DSO keys present, taxes populated, rates inside loose plausibility bounds). It prints a
markdown report to stdout and encodes the outcome in its exit code. It is run daily by
`.github/workflows/live_check.yml` (`scripts/live_check.py`).

The script deliberately does not import Home Assistant. `_load_providers()`
(`scripts/live_check.py`) synthesises a `be_pkg.providers` package and loads each provider
module by file path, so it can import `providers/*.py` and `providers/base.py` without pulling HA
into scope. It binds the rate classes (`FixedRates`, `VariableRates`, `DynamicRates`,
`TimeOfUseRates`, `ImpactRates`, `SpotMonthlyRates`) for the `isinstance`-based energy
validation (`scripts/live_check.py`), taking them from the one `providers/_rates.py` module that
`base` and every provider import, so class identity matches. The VREG ceiling reader comes from
`providers/_parse.py` the same way. `test_the_loader_binds_what_the_providers_use` runs the real
loader, because a module split that moves one of these names otherwise surfaces only as a
nightly run dying before its first card. It also holds every package module the loader pulled in
to the workflow's pull-request paths, so a pull request touching one runs the check on real cards.

### Structure and main functions

```
main()                       scripts/live_check.py  asyncio.run(_run()); rc=8 on harness crash
  _run()                     scripts/live_check.py  load providers, gather checks, render, exit code
    _load_providers()        scripts/live_check.py    file-path import of every provider (no HA)
    _attributed_check(...)   scripts/live_check.py   per-supplier wait_for + trace attribution
      _check_eneco ...       scripts/live_check.py   one _check_<supplier> per registered extractor
      _check_frank                                       (cociter, dats24, ebem, ecofix, ecopower,
      _check_bolt                                         engie, luminus, mega, totalenergies,
      ...                                                 bolt, octaplus, frank, energiebe,
                                                          energyvision, energyknights,
                                                          trevion, aspiravi, social,
                                                          elegant, dots, belvus,
                                                          wasewind)
    _check_catalogs(...)     scripts/live_check.py   run each discover(), flag new and vanished product ids
    _check_card_freshness()  scripts/live_check.py   resolved card == newest advertised
    _fetch_with_retry(...)   scripts/live_check.py   transient-only retry with backoff
    _validate_snapshot(...)  scripts/live_check.py  energy + injection shape gates
    _drift_warnings(...)     scripts/live_check.py  latency / byte budget checks
    _render_report(...)      scripts/live_check.py  markdown pass/fail report
```

### Rendering only what changed

With the cards repository checked out beside it (`--texts DIR`, `scripts/live_check.py`),
the harness installs the archive's texts as the readers' render cache (`scripts/card_texts.py`,
the same `StoredTexts` the archiver builds on): a card whose bytes the archive walked an hour
earlier and still holds is downloaded, timed, counted and parsed as before, but its text comes
from the archive instead of a pdfplumber pass. Only a card that changed since is rendered. The
report ends with how many cards were served that way and how many rendered, and the retry loop's
seven attempts on a bad morning no longer cost seven full renders. A fork's pull request has no
stored text to read and renders everything, which is the behaviour before the cache existed.

A render the cache does run, and the archiver's OCR reading, happen in a daemon thread of their
own (`in_daemon_thread`, `scripts/card_texts.py`), not under `asyncio.to_thread`. The per-card
timeout abandons a render that never returns but cannot stop its thread, and the default
executor's workers are waited for when the event loop closes and again at exit, so one hung
render held the job until the workflow's own timeout killed it with nothing filed. A daemon thread
holds neither. The tests wait for such a thread to wind down (`_render_threads_wound_down`,
`tests/conftest.py`) before Home Assistant's check for threads a test left behind.

### Card freshness

`_check_card_freshness` (`scripts/live_check.py`) asks a question no other check here asks:
not "did the fetch work" but "is this the card the supplier is currently advertising". A superseded
card downloads, parses and validates exactly like a current one, so a stale URL reads as a green
run -- Bolt billed June's variable formula for ten weeks behind a passing board, and Ecopower served
January's tax block for eleven days after renaming its dynamic card to `YYYYMMDD`, then the August
card from 30 November 2026, when the November card was relinked under its first and last day
(`20261101-1231`), a shape the loose patterns did not allow either.

The mechanism is a deliberate asymmetry: `_expect_newest_card` (`scripts/live_check.py`) scans
the same listing page the extractor does, but with a **looser** pattern. When a supplier changes the
filename shape, the extractor's strict pattern stops seeing the new file and keeps resolving the old
one; the loose pattern still sees it, and the mismatch fails the run.

Frank's rows measure each tier against the newest month any of its cards names, so a tier whose
next card goes up later than its siblings' read as broken: on 30 October 2026 the November cards
of five tiers were up and VT still had October's. A Frank tier on the running month's card
passes for that reason, and is held to the newest advertised card once the month has turned, which
is when a resolver blind to a renamed card serves last month's. The variable tiers get the same
rows, scanned on the word "Variabel" with gas's "Gas Variabel" files left out.

### The federal tax block

`_check_federal_tax_consensus` (`scripts/live_check.py`) asks the freshness question about a
figure rather than a file. The federal excise and the federal energy contribution are set by law,
so for one month and one region every residential card in the country carries the same pair. A
supplier whose generator renders the tax block from a template and does not update it therefore
prints last quarter's figures while parsing perfectly: healthy fetch, healthy parse, wrong money,
and nothing else here would see it.

It reads the card archive the run already clones rather than the network, so it costs nothing and
compares what installations are actually served; a fork's run has no archive and the check is
skipped. The calendar names the month compared (`_consensus_month`): the running Brussels month
once more than half the suppliers holding a row for the month before hold one for it, else the
month before, which most of them are still on. Not the newest month present: a card is filed
under the month its label names and a label ahead of the calendar is allowed, so one supplier
publishing October's card on the 28th would otherwise move the comparison to a month with a
single row and silence every disagreement of the month everyone is still on. Nor the month
holding the most rows, which the check compared until December 2026: withdrawn products' last
rows, Ecopower publishing in arrears and the backfill of TotalEnergies' kept cards made it October
2026 from 7 December on, ahead of a full January too, so no December card was held to the fleet or
the law, nor would a January one have been, and the allowances lapsing with the tariff year would
never have lapsed. Professional cards are measured separately, because a degressive excise
legitimately blends far below the residential rate: every `_pro_` contract in the September 2026 archive
carries 0,01421 against the residential 0,04876. A tie is not reported: with two suppliers
disagreeing there is no consensus, and guessing which is right files issues against the correct card.
The majority is the pair printed in full by the most suppliers, and a card printing it rounded
half up agrees with it and counts towards it (`_rounded_block`), to four decimals in EUR at least,
since a step of the excise moves it by 0,2 c/kWh or more: Bolt and Elegant print December 2026's
4,4732 c/kWh as 4,473 and TotalEnergies as 4,47 (issue #196). Only towards it, since stale pairs
round one another too: Aspiravi's and Belvus's pre-August blocks are Ecofix's rounded, and
pooled they could outnumber the cards that are right.

Measured on that archive when the check was added, fourteen residential suppliers agreed exactly
and three did not: Ecofix and TotalEnergies in every region they sell, Cociter in Wallonia, each
still printing the separate energy contribution the others had folded into the excise on
1 August 2026. It is the supplier's card that is wrong, so the check reports rather than corrects.

Every card agreeing is not enough, since the integration bills the law's excise and strikes the
contribution out from August 2026 whatever the cards print. `_check_excise_law` reads article
419 from Justel first, as `excise_law.py` does, and holds it: `_federal: the excise law on Justel
unreadable` fails when the page no longer reads or gives no household or protected rate for the
running month, and `_federal: the excise law's earlier wording on Justel unreadable` when the
archived wording or the law that ended it does not, a network failure passing for both. With
the law held, the pair two suppliers or more print for the month is measured against what is
billed, the law's excise at the month's VAT rate and no contribution (`_federal: the tax block
of YYYY-MM disagrees with the law`): a fleet agreeing with itself and not with the law means the
law was misread, or changed and was not followed, or the contribution came back.

### The VAT rate

Two checks guard the rate the cards state (`TaxOverlay.card_vat_rate`). `_expect_vat_stated`
asserts, card by card, that a residential card of a supplier that states its rate
(`_STATES_VAT`: every one except Bolt, energie.be, Belvus, OCTA+, DATS 24, the social tariff and, since January 2027, EnergyVision but for Goedkope Groene Stroom and its charging point product) came back with it: a reworded
sentence would otherwise gross the formula on the assumed residential rate in silence, which
only a rate change would show. A gap already looked at is allowed until it expires
(`_KNOWN_VAT_GAPS`: TotalEnergies' September 2026 Brussels cards, whose text layer lost the
digit), and reported in a section of its own and counted in the headline like every other
allowance. The markers and the report's sections are one table, `_EXPECTED_SECTIONS`: this one
was honoured by `_record` and left out of the report, so its rows sat under no heading and in no
count (`test_every_expected_marker_is_counted_and_listed`). `_check_vat_consensus` asks the archive the federal check's question of the rate: the
month the calendar names, picked as for the federal check, the supplier as the voter, the
majority as the answer and a tie unreported, a supplier stating another rate filed under the tax kind. A month
they disagree on is also the month the archive's `vat.json` leaves out, so installations keep
the last one that agreed. `_check_vat_table` holds that table from the checkout before the
VREG ceiling, federal and network checks run, so a figure on a card stating no rate is
grossed at the month's rate there as the integration grosses it (`_residential_vat`, 6%
without a checkout); a table that does not read is a tax row, `_federal: the archive's VAT
table unreadable`.

### Network figures

`_check_network_consensus` (`scripts/live_check.py`) asks the same question of the regulated
network rows. Distribution (every band, Impact included), transport, metering, capacity,
prosumer and the Brussels power term above 13 kVA are set per DSO, so for one month and one DSO
every card carries the same figure once put on one VAT basis: a residential card stores it
including VAT, at the rate it states or else the month's in the archive's `vat.json`, and a
professional card the regulator's ex-VAT figure. Figures within 1% of each
other count as one (the round trip moves the last digit; the smallest real disagreement in the
September 2026 archive is 2%), the supplier is the voter, a tie is not reported, and the month is
the one the calendar names, picked as for the federal check. A zero votes like any other figure,
so a reader that falls back to zero for a column it could not read is outvoted, while Flemish
transport, zero on every card, agrees with itself. The social tariff's rows are left
out of this, the federal and the VREG ceiling consensus (`_OFF_MARKET_SUPPLIERS`): they carry the
protected customer's excise and the CREG's flat network component in place of each operator's
tariffs, which are right and agree with no market card. So are the rows of a card naming another
year's network than its month's (`SupplierSnapshot.network_year`), out of this check alone:
Belvus's of January to April, which in 2026 printed 2025's table and are billed off Fluvius's
sheet, all but the prosumer rate, which the sheet does not give, and Bolt's Walloon and Brussels ones
from January 2027 on, which began with 2026's rows for every area but ORES, OCTA+'s, and Eneco's and
EnergyVision's Walloon ones, which began with replaced rows for AIEG, and ORES on Eneco's (#256). Nothing on such a card
says which table it prints, so it is not held to the year it names either.

Unlike a tax block, a network figure is billed as printed, so a disagreeing card bills its
households the card's figure. That is what nothing reported before the check existed: Bolt's
professional card prints the Pic rate in the Medium column for ORES, RESA, REW and AIESH, which
bills every Medium hour of an Impact entry at Pic.

`_check_archive_row_months` (`scripts/live_check.py`) asks the archive whether every row it
caught live holds a card of its own month. The walk files a live card under the month its
title names (`_card_month`, `scripts/archive_cards.py`) and the integration bills a closed
month on that row, so a live row naming another month was written over: the replay of 3
November 2026 put November's cards into four October rows (issue #156), which only the
federal check above happened to catch, comparing October rows that day. Each such row fails
under the extractor kind. A row mirrored from a supplier's archive answers for the month asked
whatever its title says (Ecopower's dynamic card stays in force across months), and a title
naming no month (the social tariff's "Q4 2026") says nothing, so neither is held to it, nor
is a card with no end date naming an earlier month, the shape of a copy the archive files
under a month the card was seen in force in (`copied_row`).

Three figures differ from the fleet by the card's structure and are left out of the vote
(`_NETWORK_STRUCTURAL`): Bolt's
Brussels metering term (the Brugel power term is added by the resolver), and the single rate and
the terme fixe on Cociter's trihoraire card (never billed, the contract forces the Impact mode,
which charges no fixed term and which the card prints as 0,00 from October 2026). The disagreements
already looked at go in `_KNOWN_NETWORK_FIGURES`, keyed on the exact figure and expiring on
2027-01-01, when the DSOs publish next year's tariffs: Bolt's professional ORES and AIEG rows
(January's set) and its Medium column, Bolt's residential ORES Medium rate, EBEM Dynamic's
Antwerpen distribution rate and Mega's Halle-Vilvoorde prosumer tariff. The rows go to
`network_report.md` and file their own issue.

`_check_month_jumps` (`scripts/live_check.py`) holds each card to its own contract's card of the
month before, read from the same archive. A misread seldom lands near the figure it stands for:
energie.be's December 2026 Dynamisch card read 7,78 for its WKK levy where it prints 0,39 (#188),
and Mega's May to August 2025 cards read the next row's 90,75 for a PV forfait of 7, both parsing
and passing every bound. Each contract and region is judged on its newest row against the row of
the month before, when the newest is of the running month, the one before (a card published in
arrears or late) or the next; an older newest row is a withdrawn product's. `scripts/month_jump.py`
compares every number the two rows hold: a figure jumped when it changed by at least 0,01 in its
own unit and changed sign or moved by more than three times, a figure going to or from zero
included. Left out are the figures that follow an index or a campaign month by month (the printed
feed-in estimates, the index a month settled at, the welcome credits), the two federal levies,
which the federal checks hold to the law, the figures `_NETWORK_STRUCTURAL` names, another region's
green cost than the row's own, and the green cost where either card has it inside its energy price
(`renewables_in_energy`), as Bolt's, Eneco's and Mega's Flemish cards do since January 2027. A row that
does not read as a card is skipped, as the network check skips it. Over the 36 pairs of
consecutive months the archive held in December 2026 that compare any card, read at schema 98, that
leaves nothing in 19 months and at most 7 figures in a month, each counted once per supplier, which
an issue lists as one row per contract and region: 34 rows in November 2026, 17 in October, 13 or
fewer in any other month. A jump
already read on both cards goes in `_KNOWN_JUMPS`, keyed on both figures and expiring once the
card is no longer the newest compared. The rows go to `jump_report.md` and file their own issue.

`_check_network_sheets` (`scripts/live_check.py`) holds the sheets a custom entry can take its
whole network from to the same cards: every Fluvius area's sheet, Brugel's, and each Walloon
operator's CWaPE grid with the transport grid, read for this year through the integration's own
readers (`read_area_terms`, `read_network_terms`, `read_listing` and `read_network`), which
raise on a network error where the integration logs. A sheet that no longer reads files one row
per regulator, `_network: <regulator> <year> network sheet unreadable`, naming each DSO left
short: such an entry then bills what the card archive kept of the month, else an earlier sheet it
holds, else the figures typed into it, with a log line for the only sign. A
fetch that failed the way a later one recovers from passes, except Brugel's, whose reader answers
any refusal or server error with no sheet; a 403 from the others is reported by `_check_refusals`
below. A sheet that reads is compared field
by field, in the overlay field the resolver bills each figure in (`overlay_fields`, which
`_resolve_fluvius_network`, `_resolve_brugel_network` and `_resolve_cwape_network` bill
through), with what the cards of the month the network check compares print for the DSO, ex VAT
and within the same 1%, where at least two suppliers print it and outnumber any other figure: a
column read as another stays in bounds, and only the cards show it. Only a month of the sheets'
year is compared, so in the first days of January, while most suppliers are still on their
December cards, nothing is. On 6 November 2026 all fourteen read and agreed with the October
cards. Those rows file under their own title when they are the only failures.

`_check_refusals` (`scripts/live_check.py`) files a site behind the cards that turns the check
away. The Fluvius sheets, the law on Justel, the CWaPE grids and the published hours pass on a
403, since a later read may be let in, so a site that refused for good stayed green on every run.
Each such site gets one extractor row, `_source/<host>: lets the check read it`, which the loop
retries over the hour and files only when the site refused in every attempt: one that timed out in
between files on another day. Like the day-ahead sources' rows below, it files under the extractor
title and fails a pull request while it lasts.

### The keyless day-ahead fallback

`_check_spot_fallback` (`scripts/live_check.py`) asks whether energy-charts and SMARD still serve
the Belgian day-ahead, one row each through `_check_keyless_source`. They are the sources that have
to work on the day ENTSO-E does not, so leaving one unexercised until then is how it rots unnoticed -- the same reasoning as the freshness gate above,
applied to a source rather than a card.

It checks shape, not values: a full local day of hourly slots and every price inside the publishable
band. The 23/24/25 tolerance is deliberate -- a DST boundary day is a real Belgian day, not a fault.

`_check_spot_scale` checks their scale, which the band cannot: every source is read as EUR/MWh,
and prices a tenth or a thousandth of themselves still lie inside it. The cards print the index
their energy settled at for a closed month, which the archive keeps as the energy leg's
`index_realised`, so the newest closed month with such rows (the month just closed, or the one
before it in the first days of a month) is averaged from energy-charts, or SMARD where energy-charts
fails or covers under 90% of its hours, and each value has to lie within a factor 2 of that plain
mean. A row the archive job worked out from the day-ahead itself (`_worked_out`) is left out. The
archive's 1637 values of January 2024 to October 2026 lay between 0,79 and 1,30 of it,
forward-indexed and RLP-weighted ones included; the feed-in legs are left out, their SPP-weighted
index falling to 0,25 of the plain mean in May 2025. Every card off says the prices are on another
scale, one alone that its card was misread. On 15 November 2026 the 80 October rows passed, and
failed all together with the prices divided by ten. It came out of gas issue #15, where Engie's
index page read in c€/kWh priced every Engie gas index a tenth of itself and passed every check.
ENTSO-E itself is not fetched here (no key); `_parse_energy_charts` also refuses an answer naming
another unit than EUR/MWh (`docs/data-sources.md`).

It exercises **our** `EnergyChartsClient` and `SmardClient`, not the endpoints alone, so an upstream
that changes shape under the parser fails here rather than silently at a user's next ENTSO-E outage.
Those clients are reached through the same synthetic `be_pkg` loader every other integration module uses
(`_load("be_pkg.api", ...)`): a plain `import custom_components...` raises `ModuleNotFoundError` in
this script, and the first version of this check did exactly that and never ran. Because it was also
folded into the freshness `try` at the time, the crash was filed as `_freshness: probe crashed`,
naming a check that had in fact completed -- so it now has its own `try` and reports under its own
label. Loading `api.py` is why the workflow installs `defusedxml`, which that module imports at
import time.

Its rows are extractor rows, as a card fetch's are, so an outage is retried and only one that lasts
the whole retry loop is filed, under the extractor issue. They were catalog rows at first: never
retried, and filed on the first failure as "new supplier products detected". A phase of the run
that crashes, this one or the catalog, federal or freshness phase, is an extractor row for the same
reason, and because a crash is a bug here that a pull request should fail on.

The window is anchored on `ZoneInfo("Europe/Brussels")` explicitly rather than through
`dt_util.start_of_local_day()`. Run standalone, this script has no Home Assistant instance and
`dt_util`'s default time zone is **UTC** until `main()` sets it, so asking it for local midnight
slices 22 hours out of the middle of two Belgian days, which is exactly what the check reported
the first time it ran. Every other date-sensitive spot in this script pins Brussels the same way,
for the same reason.

The providers do not pin it: they read the running month through `dt_util.now()`, which in Home
Assistant is the user's zone. So `main()` here and in `scripts/archive_cards.py` first calls
`brussels_clock()`, which sets that default to Brussels.
Left at UTC, from 22:00 or 23:00 UTC on a month's last day a month already closed in Brussels
would still count as running, and a card short of an area for it would be left absent.

### Which suppliers are covered, and which deliberately are not

The gate covers the **eight supplier-families that pick a card from a set of several advertised
ones** -- Bolt, Cociter (variable + trihoraire + dynamic), EBEM, Ecopower (definitive + dynamic),
Eneco, EnergyVision on Brusol's pages and Frank (one row per product code, and for EnergyVision
per Brussels card), and Mega. That shape is the one that can silently resolve an older card,
because the older card is still there and still parses. EnergyVision's own cards have been found
by name since 30 October 2026, as its listing's script finds them, so no page advertises a set to
measure them against and they get no row.
The row count is deliberately not written down here: it is one row per advertised card and it
moves whenever a supplier adds a product or a region, which is not worth a doc edit to restate.

Engie, Luminus, OCTA+ and TotalEnergies get no freshness ROW, because each constructs one URL per
contract from static constants or a parameter-only API query: there is no candidate set to choose
wrongly from, so a wrong resolution 404s loudly and the extractor phase reports it. They are
covered instead by the card-period check below, which asks a different question.

### Asking the card itself (`_expect_card_period`)

The rows above ask whether a *newer* card exists somewhere. That question has no answer when the
supplier overwrites one fixed URL in place - and the failure it hides is real: a supplier that
simply stopped updating that file would serve a year-old card behind a green board forever.

So `_expect_card_period` asks the card instead, from the snapshot `_validate_snapshot` already
holds, at no extra fetch. Two assertions: `valid_until` must not have passed, and the publication
label must not name a month earlier than this one. A label *newer* than the current month passes -
publishing early is not staleness - and it runs for **every** supplier, not just those four, since
the mechanism is the same everywhere.

Measured across all 251 contract-regions before it was enabled: 202 of the 206 non-exempt ones
already carried a current-month label, and the four that did not were the Bolt bug this whole gate
was built for. So this check would have caught the original defect directly.

Where some lag is legitimate, `_PERIOD_MAX_LAG_MONTHS` records **how much**, and that is a ceiling
rather than a skip. Ecopower's *definitive* card publishes in arrears, landing at the end of the
month it covers, so through August the newest definitive card is July's: exactly one month, every
month, measured against a live page that carries `202604..202607` contiguously. Two months behind
is therefore not arrears - it is Ecopower having stopped - and still fails. A plain exemption would
have hidden that forever, which is the difference between "this supplier is allowed to be a month
behind" and "stop checking this supplier".

The entry is keyed on the **contract**, not the supplier, so exempting Ecopower wholesale is never
on the table: that would re-hide the bug fixed in 0.12.5.

The dynamic card is not held to the calendar at all, though, and a ceiling is the wrong instrument
for it. It is republished only when a rate changes, not monthly: the page carries four of them in
twenty months and the extractor says the same (*"Dynamic cards don't rotate monthly"*), so the same
card was the billing one for nine, three and seven consecutive months. Any ceiling honest enough to
cover that would be the skip the tests forbid. `_PERIOD_NO_ROTATION` names it instead, and its
freshness is asserted **against the listing**: `_expect_newest_listed_card` re-reads the page with a
pattern written independently of the extractor's and fails when the page carries a card newer than
the one resolved. That is strictly stronger than the calendar was against the failure it exists for.
0.12.5 was exactly that shape - the filename gained a day component, the extractor's six-digit
pattern stopped matching it, and the resolver fell back to a January card that downloaded and parsed
clean - and the listing check catches it while the calendar check only caught it by accident of
timing.

That allowance rests on a publishing convention rather than a date the supplier declares, so
nothing can expire it the way `deprecated_until` does. It carries `_PERIOD_LAG_REVIEW_BY` instead,
enforced by a **test** rather than at runtime: a runtime expiry would start failing on perfectly
normal arrears, which is a false alarm by construction. When that date passes, CI fails with an
instruction to re-verify how the supplier publishes and then move the date. Same convention as the
re-verify note in `providers/bolt.py`.

The expiry half of the check carries the same grace window as the lag half. Without it, on the 1st
of every month every card written to run to the end of the previous month failed `card has not
expired` before its supplier had published the new one, which is a monthly false alarm rather than a
signal (seven rows on 2026-09-01: Cociter, EnergyVision, Mega pro). The allowance is scoped to a card
that lapsed at the **end of last month**, so one that expired earlier keeps failing and cannot hide
behind the first five days.

A supplier on its way out is handled differently, and not by name. `_DEPRECATED_UNTIL` is bound
from each `EXTRACTOR.deprecated_until` at load, so the withdrawal date is declared once, on the
supplier, and this check reads it:

- **up to that date** the supplier is still selling and an older card proves nothing, so the check
  records no row at all;
- **after it** the supplier has left the market. Its final card stays up and stays stale forever,
  which is real and worth showing, but no change to this repository can fix it - so the row fails
  and is marked `expected`, which keeps it in the report without setting the extractor bit or
  refiling an issue every night. Exactly the treatment an unreadable card already gets.

That allowance used to cover the staleness question only, and everything else still filed. DATS 24
left residential on 2026-08-31 and its August card 404ed the next morning, which opened an
extractor-broken issue naming a supplier that no longer sells electricity (issue #78). `_record`
(`scripts/live_check.py`) now applies the marker to **any** failing check whose supplier is past
its date, so the rule lives in one place rather than at each of the six fetch call sites. It keys on
the supplier segment of the label, so a check with no supplier prefix is untouched, and the day of
the date itself still fails normally, since the supplier is trading until the end of it.
A product its supplier stopped selling is marked the same way, keyed on the contract segment of the
label against `_WITHDRAWN_CONTRACTS`, bound from each `Contract.withdrawn`. Its date is the first
day the product was no longer sold, so the allowance starts on it rather than the day after: OCTA+
went on serving the August cards of Fixed, Flux, Eco Fixed and Eco Flux after replacing them.
DATS 24 is marked this way since issue #169: its one product is withdrawn from 2026-08-01, the
month after its last card, and no supplier carries `deprecated_until` any more. It has no listing
left either, so it has no `discover()` and no `_CATALOG_BASELINES` entry.

The report separates the two kinds of expected failure, because they need different explanations: a
page-image card can come back, a supplier that has left cannot. Folding a withdrawal under
"unreadable cards" would send the reader looking for a text layer that was never the problem. A
withdrawn product shares the supplier's marker but has a section of its own
(`_withdrawn_product`): its supplier is still trading, its entries raise `contract_withdrawn`
rather than the supplier-deprecated card, and it has no successor to name.

The point of deriving it is that the allowance ends when the withdrawal does. A supplier name
kept in a hand-written exemption list would go on suppressing the check long after the reason for it expired,
and nobody would notice.

A card its supplier published broken gets a marker of its own, `KnownCardDefect`, from
`_KNOWN_CARD_DEFECTS`: the URL serves another document, the card leaves out a figure or a
formula, or it prints a price its own formula does not give at the index it names (the
Variabel card energie.be's contracts API named on 17 December 2026, issue #211, replaced by
one that agrees with itself by the 19th), or it is for another region while the supplier has
none for this one (Bolt's Plenty Online cards of January 2027, for Flanders alone: their rows in
Wallonia and Brussels fail as `fetch`, a missing card, not as `parse`), or it leaves a dash for a fee
(the connection fee on Luminus's Walloon social card of the first quarter of 2027). Each
entry is keyed on the exact check label and failure detail, so another failure on the same card
still files, and expires on the day the supplier's next card is due, when a card still broken is
news again. It lapses with the month the card the check read is for
(`_held_month`), not the run's day: a card is still served, and accepted as fresh, in the first
five days of the month after it, and lapsing on 1 December filed November's known defects
(`test_a_known_card_defect_lapses_with_the_month_of_its_card`). A fetch that failed read no card
and is held to the month before for those same days. Added for issue #114, where three October 2026 TotalEnergies URLs
served the Dutch card, the Brussels injection card and a card with no green energy contribution.
The first went once the parser read Dutch cards, the other two once a French card that does not
parse fell back to its Dutch edition. Mega's Flemish professional Smart Flex card printed no
price formula in either language the same month, and again in November, where the Wallonia
and Brussels cards do; it still parses, so its entries bill the rates it prints. The December
card is the same, and its entry now runs to 1 January 2027. The five October 2026 TotalEnergies
cards whose Dutch edition disagreed with the French one (issues #115 and #117) were allowed the
same way: three Dutch addresses served another document, one printed its formula with a stray
comma and one its fee ex-VAT. TotalEnergies corrected the three addresses on 5 and 6 October.
The French myComfort cards in Wallonia (issue #124, a title in a form field and swapped
distribution rows, then issue #140, figures in fonts that carry no Unicode map) and in
Brussels (issue #139, the same fonts beside a Dutch edition with the stray comma) were
allowed too, the Walloon one priced on its Dutch edition and the Brussels one on the card it
replaced.
TotalEnergies' November cards, uploaded on 2 November, read right but for two, and the other
entries were removed. The French myEssential card in Flanders still leaves its green
contribution blank, so its Dutch edition, standing in since 1 October, is billed. The Dutch
Électricité Fixe card in Wallonia (issue #129) still leaves out the notice that its day/night
rate does not apply under Tarif Impact, which its French edition and every other Walloon card
print, so the French card is billed. In November the French myDynamic address in Brussels
served myDrive's November 2026 card (issue #153), while the Dutch edition, myDynamic's, was
billed. The December cards of 1 December (issue #187) fixed the myDynamic address, and that
entry was removed. The other two defects were still there, and so was the blank first excise
tranche on the Dutch proEssential card in Flanders, first seen in November, where the French
card prints 1,11 and is billed; those three entries now run to 1 January 2027. Two Dutch fixed
cards print the variable cards' six months for a contract left early where the French ones say the
first year (issue #232), and are allowed until the same day. The report gives these rows their own
section.

An unreadable label is reported but does not fail: unknown is not evidence of staleness. The label
parser is unicode-aware on purpose - a character class that forgets the `u` in `août` silently
fails to read 104 of the 236 live labels, and since an unreadable label is skipped, the check would
have covered almost nothing while looking green.

Mega's *professional* contracts get a **different** check, `_check_mega_professional`, because
they have no advertised set: Mega links none of the B2B cards but the SME pair, so there is no
"newest advertised" to compare against. The CDN answers for itself instead - a published month
returns `application/pdf`, an unpublished one a `text/html` stub under the same 200 - so the check
is one HEAD per (contract, region), downloading nothing. The HEAD goes through the integration's
`checked_request`, so a redirect is followed only where the extractors would follow one, and a
refused one leaves the row unjudged like a HEAD that failed. The SME pair is filed in two
editions, one of them linked: `_check_mega_sme_edition` fails once that is not the one a closed
month is read on, which goes by a date (`mega._pro_pdf_urls`).

What makes it worth checking is that `fetch` silently rolls back one month when the current card is
missing. On the professional contracts that are variable or dynamic, last month's card carries
last month's index: the prices are *wrong*, not merely old, and nothing else in the run would say
so.

Early in a month that rollback is correct behaviour rather than a defect, so the check only fails
past `_PRO_PUBLICATION_GRACE_DAYS`. Mega does not publish ahead - next month's URL is a stub today,
measured - so failing without that grace would file an issue every single month. Within the grace
the row passes and records how many cards are not yet up, which is the honest report: the fallback
is in use, and that is fine for now. A withdrawn edition is left out from its withdrawal date, since
its last card is its last: the pro Off-peak Fixed, whose November 2026 card never came out.

### The stamps do not sort

Every one of the eight formats fails a naive `max()`, each at a different boundary, so each has its
own key (`scripts/live_check.py` onwards): Mega's `MMYYYY` is month-major (`122026` outranks
`012027`), Eneco's issue is volume-major (an April re-issue `022604` outranks May's first issue
`012605`), EBEM's `MM-YYYY` sorts lexically wrong (`12-2025` over `08-2026`) and may be a Dutch
month *name*, Frank names its cards with a month word (`December 2026` over `April 2027`), and
EnergyVision's `MMYY` is month-major like Mega's. Left naive, most of these would call a fresh
January card stale every year end.

A stamp that does not fit the expected shape scores `_UNREADABLE_STAMP`, **above** every real one,
so an unknown ADVERTISED shape becomes the newest and fails the comparison. That sentinel must not
be reused for the SERVED side: there it would read as "newer than anything advertised" and pass. A
served URL the gate's own pattern cannot read fails the row instead.

### What an unreadable page means differs per supplier

It depends on how that supplier's resolver fails, and it is read out of the resolver, never assumed.
All of them -- Bolt, Cociter, EBEM, Ecopower, Eneco, EnergyVision, Frank, Mega -- **raise** when the
page will not load or carries no card, so their own extractor row already reports the breakage and
this gate records a pass rather than duplicating it. A page that did not load is a pass left
**unjudged** (`_record_unjudged`), as are Ecopower's listing in `_expect_newest_listed_card`, a Mega
professional card's HEAD and Frank's CMS: the retry loop then keeps a failure it holds on that
row instead of reading the pass as the card fixed (below). The report counts them in its
headline and lists them with their detail under "Not judged this attempt", which the issue
keeps: in "All checks" alone they read as plain passes, and nothing said why an attempt retried
or why a label filed shows passing in the last report. A resolver that fell back to a constant or an
older card instead would leave every other check green, so for it an unreadable *or* reshaped
listing would have to be a **failure**, the only signal that would report it; no resolver does
today, so `_freshness_row` has no such mode.
Bolt's variable resolver used to fall back to a fixed version, `_13`, which by October 2026
was September's card, still served and still parsing; it raises since. A transient blip still files
nothing, because the workflow only opens an issue for a check that fails every retry.

That rule governs whether an issue is filed; it now governs what the issue *shows* as well. The body
carries the **last** attempt's report, which on a slow runner also lists checks that failed only that
once, so a one-off supplier timeout used to sit in the failures table beside the real regression and
read as part of it. The table is filtered to the persistent set, and a footer states how many rows
were dropped so nothing disappears silently. The pass/fail counts in the report heading stay raw, and
the run log still holds every attempt.

Matching is case-**insensitive**. Every provider module compiles its card patterns with
`re.IGNORECASE`, so a case-sensitive gate is stricter than the extractor it audits in that one
dimension and goes blind exactly where the extractor still sees.

The gate catches only the exceptions a provider raises for a failed fetch. Anything else -- a
renamed symbol, a changed signature -- propagates and is recorded as a failure, because swallowing
those made the gate report green in exactly the case where it had stopped working.

Each `_check_<supplier>` derives its contract list from the runtime registry (for example
`for cid in (c.id for c in eneco.EXTRACTOR.contracts)`, `scripts/live_check.py`) so adding a
product to `EXTRACTOR.contracts` gets it validated here without editing the harness. Every check
asserts the publication label is non-empty, the expected DSO keys for the region are present
(`_FLUVIUS_KEYS`, `_WALLONIA_DSO_KEYS`, or `sibelga` for Brussels), the relevant taxes are
positive, and then calls `_validate_snapshot`.

The federal energy contribution is the exception to "taxes are positive". It is bounds-checked by
`_expect_energy_contribution` (`scripts/live_check.py`) instead, which accepts
`[0, 0.01]` EUR/kWh. A `> 0` gate on four suppliers used to enforce it, but the levy was abolished
on 2026-08-01: EBEM's August card failed CI three times over for reporting the zero it actually
prints (issue #49). The upper bound is what the gate was really protecting against — a unit slip
that reads the value 100x too large — and that part still holds.

`_validate_snapshot` (`scripts/live_check.py`) is the funnel every supplier check goes through.
Besides `_expect_card_period` and `_expect_energy_contribution`, described above, and
`_expect_welcome_credit` and `_validate_dsos`, whose bounds are listed under `_validate_energy`, it
runs these gates:

- `_expect_month_indexed_registry` holds the parsed energy's `month_indexed` against the
  registry's `Contract.month_indexed_energy`. The flow offers the optional ENTSO-E key from
  the registry flag before any card is fetched and the coordinator re-prices from the parsed
  one, so a card that gains or loses its monthly formula changes what the key buys, and this
  is where that shows; a contract the harness does not know is left alone.

- `_expect_quarter_hourly_registry` holds a contract carrying `quarter_hourly_option` to a card
  the entry's answer can actually move, which is two shapes. A `DynamicRates` leg must still be
  on the hourly grid (Frank Energie): a card that started printing the quarter-hourly index in a
  shape the parser accepted would leave a ticked box flipping a leg already there and an unticked
  one claiming a grid the supplier no longer sells. A `VariableRates` leg must still carry
  `formula_factor` (Bolt): losing those coefficients silently disables the box, and the entry
  keeps billing the printed monthly rate.

- `_expect_direct_debit_registry` holds a card that prices a direct-debit payer (a welcome credit
  conditional on it, a direct-debit supplement or a standing-charge discount) to a contract whose
  registry entry carries `direct_debit_discount`. The flow asks the question from that flag before
  any card is fetched, so an unflagged card that prices it is the direction that costs money: the
  stored answer can only be no, and the household has no box to tick to be credited. The reverse
  is common and not asserted, since a product that printed the supplement in some months prints
  nothing in others.

- `_expect_loyalty_discounts` holds the registry's `loyalty_discount` to the card both ways, since
  every card of Luminus's four Comfy products has stated its discounts since December 2023: an
  unflagged card stating one is never asked about, and a flagged one stating none has lost its
  clause. Each is to be 1 to 25 % after one to five years. January 2027's Walloon Comfy cards
  print none, which `_KNOWN_CARD_DEFECTS` allows until February's.

- `_validate_energy` (`scripts/live_check.py`) dispatches on the energy dataclass type and
  bounds-checks the rate(s). Fixed/variable/TOU/Impact rates must sit in a loose plausibility band
  (`_PRINTED_RATE_BOUNDS`, `[0.05, 1.00]` EUR/kWh, its ceiling raised from 0,50 once November
  2026's 232,8 EUR/MWh put Engie's Empty House at 0,5648); dynamic contracts
  check `factor` in `[0.5, 3.0]` and `base` in `[-0.10, 0.10]` (illustrative); TOU and Impact
  additionally assert band ordering (peak >= transition >= offpeak; pic >= medium >= eco). Every
  populated figure is bounded, not one per shape: the bi-hourly and exclusive-night registers
  (`_expect_registers`), every month-indexed coefficient pair a variable, TOU or Impact card
  carries, which must also come whole (`_expect_coefficient_pair`), the Impact bands and price
  ceilings, every per-kWh network rate, the transport rate, the prosumer tariff, the VREG ceiling
  and the Sibelga power term on each DSO overlay (`_validate_dsos`, which also fails a row whose
  exclusive-night distribution rate exceeds its single one, the trace of two swapped columns that
  both sit in range), the per-slot feed-in formula
  and the printed pair or triplet (`_validate_injection`), the welcome credit's five amounts,
  its share and its wait (`_expect_welcome_credit`, bounded at BOTH ends because the slip this
  repository actually had was a figure a thousand times too small that every ceiling accepted,
  with zero exempt since a card granting nothing does not always say so with a null, plus a cap
  that may not sit under the amount it caps), and a ceiling on the federal excise and
  the regional levies (`_expect_region_basics`, which expects the regional levy at zero on a card
  whose energy row carries it, `renewables_in_energy`), with each region's green levy held, for
  every supplier from `_expect_regional_levies`, to the ceiling the archive's rows are
  (`REGIONAL_LEVY_CEILINGS`, `snapshot_figures.py`: 0,05 EUR/kWh in Flanders and Brussels,
  0,06 in Wallonia), since a levy above zero passed energie.be's December 2026 dynamic card
  with its feed-in figure read as the WKK levy, 0,0817 EUR/kWh (issue #188). The bands are sized on the unit slip they catch,
  measured over the September 2026 archive, never on tariff economics: a figure read in c/kWh
  lands ten times above a ceiling, one read in EUR/MWh a hundred below a floor, while every real
  card sits well inside. The federal energy contribution is bounded for every supplier from
  `_validate_snapshot` rather than by the three checks that used to ask for it. An
  unrecognised energy class is a failure. Spot-monthly cards are bounded on the same axis as
  dynamic ones, and on each per-meter pair the card populates: every bi-hourly or
  night-circuit coefficient carries its own bounds, the bi-hourly pair has to be complete or
  absent (pricing routes onto the bands only when both halves are set, so half a pair silently
  sends both back to the mono formula), and the peak coefficient must not sit BELOW the
  off-peak one, which is the row swap the bounds alone cannot see. That last one is deliberately
  not strict: this supplier's predecessor printed one formula in all four registers for
  nineteen consecutive months, so a flattened card is normal publishing and must not gate CI.
  Only Energy Knights Essentia prints those pairs today; energie.be Variabel and the custom
  supplier publish one formula for every meter and are unaffected.
- `_expect_regional_levies` (`scripts/live_check.py`) judges the levies nothing else read, by the
  region the card was fetched for, which `_validate_snapshot` takes as a required keyword so a new
  check cannot skip it. The Flemish energy fund must be zero or within five times of the 10,07 EUR a
  month every card that prints it states, and only on a Flemish card; on a Flemish card of a
  contract the registry knows it must be printed exactly where the contract owes it, a
  professional one or the non-domiciled Engie Empty House, since every reader returns 0 when its
  pattern misses and a zero allowed everywhere let a dropped fund through; the Walloon connection fee
  zero or within five times of 0,00075 EUR/kWh, and a Walloon card must carry it or set
  `region_connection_fee_unavailable`, which is allowed nowhere else and only with no fee;
  `published_vat_rate` is stamped by the resolver alone, so an extractor must leave it at zero.

- `_validate_injection` (`scripts/live_check.py`) gates that the feed-in credit parsed and
  kept the right shape. This exists because the coordinator drops the credit entirely when
  `injection` is None, so a relabelled injection row silently zeroes a solar user's credit and
  used to pass CI green (issues #31, F53). The `shape` argument pins expectations: `"none"`
  (region pays no feed-in, injection must be absent), `"monthly"` (`current` set, `factor`/`base`
  None), `"spot"` (`factor`/`base` set), `"spp"` (a formula indexed on the solar-weighted monthly
  mean: `current`, `factor`/`base` AND `spp_indexed` all set, with the coefficients bounds-checked),
  `"month"` (the same on the plain arithmetic monthly mean, flagged `month_indexed`),
  `"forward"` (the same on a forward price the card names for its own month, flagged
  `forward_indexed`, which only Engie Easy Variable has: the printed figure is the month's
  credit and the pair re-prices only a signing cohort),
  `"bihourly"` (a static current / peak / offpeak credit flagged `bi_hourly`, Trevion Vast),
  `"triplet"` (a per-slot peak/transition/offpeak feed-in tariff with its three month coefficient
  pairs and `month_indexed`, which only Empower Flextime has),
  or `"present"` (`factor`/`base` set). Per-contract
  expectations live in `_INJECTION_SHAPE`, and in `_INJECTION_SHAPE_FROM_YEAR` for a contract
  whose feed-in changes shape with the card's year (Wase Wind Vast-dynamisch and Vast-variabel,
  fixed on the 2026 cards and a formula on the 2027 ones, and Energy Knights Essentia, on the
  solar-weighted mean and then on the plain one, and OCTA+, whose cards print no feed-in price
  since January 2027), read off the card's `valid_until`;
  the DATS 24 check passes
  `injection_shape` explicitly because its Wallonia card pays no feed-in while its Flanders card
  carries the BE_spotSPP formula.

  `"monthly"` and its two indexed siblings pull in opposite directions, so which one a card gets
  is a statement about the contract, not a formality. `"monthly"` says the card's printed figure
  IS the rate and no coefficient may ever reach the pricing engine. `"spp"` / `"month"` say the
  printed figure is last month's estimate and the coefficients are what settles the bill, so
  losing them is the mis-credit. Five cards moved from the first to the second over this batch
  (DATS 24 Groen Variabel, EBEM Variabel / B@sic+, Eneco Power Fix / Flex), and the two
  EnergyVision fixed cards followed.

  The shape assertion runs whatever else the card prints. It used to hang off the `else` of the
  indicative's range check, so on the several dynamic cards that publish BOTH a formula and an
  indicative it was only tested while the indicative happened to be absent: a redesign that dropped
  the formula and kept the indicative passed green while the credit silently went flat. TOU and
  Impact cards are derived as `"monthly"` rather than `"present"` for the same reason - a time-of-use
  ENERGY leg does not make the feed-in credit per-slot, and asserting a `factor`/`base` they never
  carry would have been noise rather than a gate.

- `_expect_feed_in_fixed_for_term` (`scripts/live_check.py`) holds `InjectionRates.fixed_for_term`
  to the cards that fix their printed feed-in price for the term: every Mega and Engie fixed card
  (by the registry kind), Trevion Groene Energie Vast and EnergyVision's fixed-injection card. The
  flag is read off a sentence or, on Engie's cards, the "Prix fixes électricité" heading, and is
  what makes a signing cohort keep its own card's feed-in price, so a
  redesign that drops the sentence unlocks every such cohort silently, and the flag on any other
  card would lock a credit the contract lets move.

### Per-supplier byte and wallclock budgets, and drift issues

An aiohttp `TraceConfig` (`scripts/live_check.py`) tags every request with the supplier
currently being checked (via a `ContextVar` set by the `_attributed()` context manager,
`scripts/live_check.py`) and accumulates per-supplier fetch count, fetch time, body bytes, and
failed-attempt count / duration into `METRICS`. These metrics
surface silent slowdowns and PDF-size jumps, both leading indicators that a supplier reworked its
publication, and are appended to the daily report by `_render_metrics`
(`scripts/live_check.py`).

Reading a row correctly needs three facts about which hook feeds which column:

- **Fetches / Fetch time** come from `on_request_end`, which fires once per request that reached
  its response headers, **before** the body is read. So the latency figure is time-to-headers.
  The fetch helpers follow a redirect themselves, one request per hop (`checked_request`,
  `_pdf.py`), so a 302-to-CDN fetch counts as two, and its time is the sum of both. Requests open
  at once count once (`_cover`): the figure is how long the supplier was waited for.
- **Bytes received** are summed by `_counting_reads` (`scripts/live_check.py`), which wraps
  `read_capped` in the providers' `_pdf` and counts each body it returns, rather than read from
  `Content-Length`, because that header is None on chunked responses and would silently count as
  zero. A trace hook cannot do it: `read_capped` streams the body off `resp.content`, and aiohttp
  fires `on_response_chunk_received` only from `ClientResponse.read()`. The count is
  all-or-nothing: a fetch with a counted request but `-` bytes got its headers and then stalled
  mid-body.
- **Failed (n / s)** comes from `_on_request_exception` (`scripts/live_check.py`), which is the
  only hook a request that never produced a response fires. Failures are kept out of the success
  columns deliberately, so the latency budgets below stay calibrated on successful fetches; before
  this counter existed a supplier whose every attempt timed out reported 0 fetches and 0 s and read
  as though it had barely been tried. The hook also prints a `warning:` line naming the exception
  and the url of the hop that actually failed -- which the wrapped `ExtractorError` cannot, since
  providers pass the original url to the fetch helper and a redirected fetch therefore reports only
  that first url whichever hop died.

Two safety caps bound runtime. Each supplier check runs under
`asyncio.wait_for(..., timeout=_SUPPLIER_HARD_TIMEOUT_S)` (`scripts/live_check.py`) with a 600s
hard cap (`scripts/live_check.py`, raised from 240s when the professional editions roughly
doubled Engie's and Mega's sequential fetch counts), recorded as an extractor failure rather than
propagating so one hung supplier cannot starve the `gather()`. Every latency budget below must stay
under that cap, or the supplier is killed before it can report the drift the budget exists to catch.
The session-level `aiohttp.ClientTimeout(total=60)` (`scripts/live_check.py`) bounds individual
requests.

`_drift_warnings` (`scripts/live_check.py`) compares each supplier's fetch time and
total bytes against a budget. The global defaults are `LATENCY_WARN_THRESHOLD_S = 90.0` and
`BYTES_WARN_THRESHOLD = 5_000_000` (`scripts/live_check.py`), with per-supplier overrides in
`_BYTES_BUDGET_OVERRIDES` (`scripts/live_check.py`) for the known-large catalogues (Bolt,
Ecofix, Engie, Frank, Mega, OCTA+, TotalEnergies, Luminus since its cards of 29 October
2026 send each card to the archive for its green energy cost, and EnergyVision since its
November 2026 cards, two to three times the size of October's, issue #164) and
`_LATENCY_BUDGET_OVERRIDES` (`scripts/live_check.py`) for the same suppliers but Ecofix and
Frank, which have no latency override (EnergyVision's is for the 200 requests or so its document
index walk adds since December 2026, issue #219),
plus EBEM, Eneco and Energy Knights, which are slow per fetch rather than large. Luminus is slow per fetch too,
which is what its latency override is for. Those four are the recurring ones: each answers a residential line in seconds and a GitHub runner
in minutes, for a byte-identical payload, so the alert reports where the run
executed rather than anything about the cards. Energy Knights joined it on
2026-08-31 (issue #75) purely because it was added after the others and
inherited the 90s default. Until 23 December 2026 the fetch time was the sum of the requests'
durations, which counted the two suppliers whose fetches overlap several times over: Bolt fetches
its cards with `asyncio.gather` (`scripts/live_check.py`), and EnergyVision's index walk asks eight
documents at a time and grew with every card put up, to 319.5 s for a check that took 113
(issue #225). The synthetic `_catalog` bucket is skipped in drift analysis because
it aggregates every supplier's discovery fetch under one name (`scripts/live_check.py`). When a
budget is blown, `live_check.yml` opens or updates a dedicated drift issue (see below). Tuning a
false-firing drift alert means adjusting the override, not the code.

A supplier whose extractor already failed this run is skipped too (`scripts/live_check.py`,
against the set `_failed_suppliers` reads off the check labels, `scripts/live_check.py`). Only a
failure that gates CI counts: an expected one, an allowance or an unreadable card, is never filed,
and counting it switched Mega's and TotalEnergies' budgets off for as long as an allowance on one
of their cards ran. The failure is both the louder signal and the usual cause of the numbers: a supplier that reworks its
cards changes their size, and because bit 0 makes the workflow retry the whole run for an hour,
every other supplier gets several more rolls against its budget with drift judged on whichever
attempt landed last. Issue #55 is the worked example: Ecofix rasterised its August 2026 cards, which
pushed each PDF from ~1.1 MB to ~1.76 MB and blew the byte budget, while six retried attempts gave
Eneco enough rolls to land one 96.4s outlier against the then-90s default. One supplier-side event,
two suppliers named, and it would have refiled every day for as long as Ecofix stayed broken. The
skipped measurement is printed to stderr so a budget can still be tuned from the run log without a
rerun.

### The catalog baseline only counts what the listing shows

`_check_catalogs` diffs each supplier's `discover()` output against
`_CATALOG_BASELINES` (`scripts/live_check.py`), one lambda per supplier deriving the
registered identifier set from the provider module, so the baseline cannot drift away from
the code. The rule is that it must cover exactly what that supplier's discovery surface
enumerates, no more. A supplier with a `discover()` and no entry fails its own row
(`<supplier>/catalog: has a baseline`) rather than reporting every product it found as new,
which is how Aspiravi's one registered product was filed as a new one (issue #110), and
`test_every_supplier_that_discovers_has_a_catalog_baseline` catches the gap before release.

Mega and Bolt advertise only their **residential** cards -- Bolt's `discover` filters on the
`res` segment and Mega's listing links no professional card but the SME pair, which counts as
advertised -- while the other professional editions reuse the residential product name (Mega)
or slug (Bolt). Counting those professional contracts let a B2B card vouch for a product that
had left the residential listing: Mega
dropped Zen Fixed from the listing at the start of August 2026 and put it back that month, and
the diff stayed quiet through both because `mega_pro_zen_fixed` carried the name the whole
time. Engie is deliberately not filtered: its surface is the public sitemap, which does not
split by segment. TotalEnergies' professional products have file names of their own
(`PROCOMFORT`, `PRODRIVE`, ...), so its `discover` reads the professional listing beside the
residential one and the baseline holds both.

`test_catalog_baseline_ignores_editions_the_listing_never_shows`
(`tests/test_live_check_harness.py`) pins the rule against stub contracts rather than the
registry, because every product Mega sells to businesses without linking its card it also sells
residentially today -- the two baselines are identical until the day they are not.

A `discover()` that comes back empty fails its row (`<supplier>/catalog: discover() returned no
ids`), since a supplier that still trades always has a catalog. A `discover()` whose listing fails
to load or no longer matches usually returns an empty set rather than raising, so this row is often
the only sign that a supplier's new products have gone unseen. It used to pass with
a warning on stderr, and Luminus's sitemap turning into an index kept its products unseen for at
least the first three weeks of September 2026. A withdrawn supplier's empty discovery is marked
expected and files nothing (`test_a_discovery_that_sees_nothing_fails`). An empty answer is asked
again after the card fetch's backoff (`_discover`), up to three times: the workflow does not
retry the catalog bit, so one listing timeout on the run's last attempt filed "discovery failed"
while the extractor rows fetching the same listing retried and passed
(`test_a_discovery_that_comes_back_on_a_second_ask_passes`). EnergyVision's products are listed on
two sites, its own and Brusol's, so its `discover()` returns the empty set when any of those pages
cannot be read: with energyvision.be turning the runner away and Brusol's pages answering, the
nine products of the one were filed as gone (issue #230,
`test_energyvision_discover_finds_nothing_with_a_page_missing`). Ecopower's, over the pages of
its two products, does the same, and so does Wase Wind's, over the running year's page and the
next year's, where only a 404 is taken for a page not up yet.

The diff runs both ways. A registered product the listing no longer names fails
`<supplier>/catalog: no products gone from supplier`, because that is what a withdrawal looks
like from here: OCTA+ replaced Fixed, Flux, Eco Fixed and Eco Flux with its October 2026 cards
and left their files up, serving the August cards with a clean parse, so every other check stayed
green. A product the registry already marks withdrawn (`Contract.withdrawn`) is left out of the
OCTA+, Mega, Eneco and Frank baselines, so it is not reported gone every night and its slug
coming back reads as new. Frank's list has been its terms page's links since 5 November 2026:
the 60 newest uploads it read before still held VT's October card after the tier's withdrawal,
so VT read as sold. The page links the variable tiers under the same words ("Actuele
Tariefkaart Stroom Variabel HV"), read as their own products.
Suppliers in `_CATALOG_PARTIAL` skip this half: Engie's sitemap names no page for Basic Online,
Direct Online or Empty House while all three cards are current
(`test_a_product_the_listing_no_longer_names_is_reported`). And a product whose card is found
without the listing is not reported gone (`_CATALOG_OFF_LISTING`): Mega builds a professional
card's name, and asks for a residential product with a `last_card` under that name. Mega's
listing left out Zen Fixed, Dynamic and the SME pair on 1 November 2026 while their cards were
published, and the row reported all four. Such a name stays registered, so the
listing showing it again is not new either
(`test_a_product_found_without_the_listing_is_not_reported_gone`). Ecofix's page never linked
the Be Motion and Be Flexy pairs, whose cards its portal serves.

### Exit codes and the two report side-channels

`_run()` (`scripts/live_check.py`) splits checks into `extractor`, `catalog`, `tax`,
`network`, `edition` and `jump` kinds. The extractor report (with the metrics block) is printed to stdout, which the
workflow captures. The catalog diff is written to `catalog_report.md`, the tax rows to
`tax_report.md`, the network rows to `network_report.md`, the French-against-Dutch card rows to
`edition_report.md`, the figures that jumped to `jump_report.md` and the drift
warnings to `drift_report.md` at the repo root (`scripts/live_check.py`), each a side-channel the
workflow reads to file a separate issue so the failure modes never conflate in one thread. Beside
the drift report goes `drift_fingerprint.txt`, one `<supplier> latency` or `<supplier> bytes`
line per blown budget with no measurement in it, and beside the other five go
`catalog_failures.txt`, `tax_failures.txt`, `network_failures.txt`, `edition_failures.txt` and
`jump_failures.txt`, their failing labels; those six files are what the issues are fingerprinted on.

The exit code is bit-encoded (`scripts/live_check.py`):

| Bit | Value | Meaning | Retried by workflow? |
| --- | --- | --- | --- |
| 0 | 1 | extractor **regression** (fetch or parse, the spot fallback included) or a phase of the run that crashed, excluding unreadable cards; also a row left unjudged because its page did not read, with nothing failing | yes |
| 1 | 2 | catalog signal: a new product appeared at a supplier or its discovery failed, a supplier's federal tax block or network figure disagrees with the month's consensus, a card's French and Dutch editions disagree, or a card's figure jumped from its month before. One bit for five kinds of news, because none is a regression in what this repository bills that the run can tell apart (a jump may be a misread, but only a person reading both cards knows) and none should fail a pull request; `catalog_report.md`, `tax_report.md`, `network_report.md`, `edition_report.md` and `jump_report.md` carry one kind each, and the workflow files whichever has failures under its own title | no |
| 2 | 4 | drift alert (latency or byte budget blown) | no |
| - | 8 | harness crash: a top-level Python exception in the script, or, set by the workflow's loop itself, any exit above 7 and any odd exit with no `extractor_failures.txt` written (a module-level ImportError exits 1, an OOM kill 137, a runner SIGTERM 143) | no |

`rc=8` is deliberately outside the 1/2/4 bit space (`scripts/live_check.py`) so the workflow
does not open a "supplier extractor broken" issue for what is actually a bug in the harness.

A label or a detail can quote a card, and pypdf reads a font map naming half a surrogate pair as
just that, which strict UTF-8 refuses: printing the report or writing a file the workflow reads
raised, the run exited 8 and nothing was filed while the card was served. Both write it as an
escape (`escape_stdout`, shared with the archive, and `_hand_over` for the files): the issue job
posts the labels and hashes the files, so they stay UTF-8 and the same bytes on every attempt
(`test_main_reports_a_failure_quoting_half_a_surrogate_pair`).

All four parts of bit 1 run their step and then look at their own report: each begins with a
`grep -q '^## Failures'` on it and exits quietly when its half is clean. Without that guard a
run whose fifteen discovery rows all passed still opened an issue titled "new supplier products
detected", carrying six rows about a stale tax block (issue #101).

### Unreadable cards do not gate bit 0

A supplier that publishes its tariff card as page images fails every check against it, forever,
and no change to this repository can fix it. Counting that as a regression meant one such supplier
set bit 0 on every run, drove the workflow's retry loop to exhaustion, and refiled a fresh issue
each time the previous one was closed (issues #53, #56 and #58 all carried the same six Ecofix
rows). It also handed every other supplier seven rolls of the dice at a transient timeout, which
is where the collateral rows in those issues came from.

`_record` (`scripts/live_check.py`) marks such a check `expected`, and `_extractor_regressions`
(`scripts/live_check.py`) is the single definition of what gates CI. The classification reads
the exception type the fetch sites already write into the detail string
(`CardNotReadableError`, raised by `providers/_pdf_render.py`), so it follows the card actually
published rather than a hardcoded supplier list: a supplier that goes back to publishing text
starts gating again by itself, with no edit here. The rows still appear in the report, under their
own heading and counted separately in the headline, so a green run never hides them.

With `--texts` a card whose bytes the archive holds is served the archive's text, and for a card
published as page images that is the text the archive walk read by OCR. Its rows parse and pass,
which is right as far as it goes: an installation is priced from that same reading, through the
archive, once its own reader has raised `CardNotReadableError`. But the report then never said
the card has no text layer, and the rows flipped to unreadable on the day its bytes changed. So
`_render_noting_ocr` notes each card served an OCR text, and `_record_read_by_ocr` gives it an
unreadable row of its own, `<supplier>: <file> has a text layer`, beside the rows that passed
(`test_a_card_served_its_ocr_text_is_reported_unreadable`).

### Telling a slow supplier from a blocked runner

`scripts/probe_endpoint.py` and the `Endpoint probe` workflow exist for one
question the live-check report cannot answer: a fetch that times out in CI and
succeeds from a workstation is a **different fault** from one that is simply
slow, and both arrive as `TimeoutError`. Mega has already done the first kind to
this repository, serving a residential connection normally while timing out from
Actions runners for weeks.

The probe reports DNS, connect (TCP + TLS), time-to-first-byte and total, per
attempt, using the integration's own `User-Agent`, its check of every redirect hop
(`checked_request`, a refused hop being a failed attempt) and the same 30 s ceiling
`fetch_pdf_text_layout` applies — so what it measures is what the extractor
would experience. Run it locally and dispatch the workflow, then compare:

| both vantage points | reading |
| --- | --- |
| similar, near the ceiling | the supplier is slow; the timeout is the number to argue about |
| fast locally, slow or failing from CI | the runner's egress is being treated differently, and no timeout value fixes it |

Two details that make the numbers mean something. The connector sets
`force_close`, so every attempt pays the full handshake rather than reusing a
warm connection and hiding the cost this is here to time. And the trace hook is
attached to the **session**: a `TraceConfig` built per request and attached to
nothing is never called, which reports every connect as `None`.

It never gates. A supplier being slow today is not a reason to fail a workflow
someone ran to find out whether it is.

### The transient-only retry helper

`_fetch_with_retry(factory, *, attempts=3)` (`scripts/live_check.py`) calls `factory()`, and on
a transient network failure retries with a short backoff (`_RETRY_BACKOFF_S = (1.0, 3.0)`). A
failure is "transient" only if it is a bare `TimeoutError` or an `ExtractorError` whose message the
shared `providers/_pdf.is_transient_fetch_error` predicate classifies as transient (a wrapped
"network error fetching", a "storage error fetching" from an object store refusing the read, or an
HTTP 5xx/408/429/403). A 404/410 (card renamed or withdrawn) or any parse error propagates
immediately so a real regression is not masked by retries. A fresh awaitable
is built via `factory()` per attempt (awaitables are single-use), which is why callers pass
`functools.partial(...)` rather than a pre-created coroutine. The transient predicate is imported
from `providers/_pdf.py` (`scripts/live_check.py`) so the harness and the coordinator classify
errors identically and cannot drift apart, with one exception: a message naming aiohttp's
`SSLCertVerificationError` is never transient here. The fetch helpers wrap a certificate the
client cannot verify as a network error, but a host that changed its chain stays unverifiable until
a release ships what verifies it (api.atrias.be's did for the gas integration on 10 November
2026), so a row that would pass a network error as not fetched fails on it instead.

This retry helper is CI-only. Do not port it into the coordinator (`coordinator_snapshot.py`): it has its own
retry/backoff behaviour, and duplicating this logic there would create two divergent policies.

### Coverage-gap caveat

The live check only flags what it asserts. A nullable field that no gate covers can pass green even
when it is wrong. This is exactly the class of bug `_validate_injection` was added to catch (a
relabelled injection row that zeroed a solar credit passed CI for all but two suppliers before the
shape gate existed, issues #31/F53). When you add a field to a snapshot, add a gate for it here;
green does not mean covered.

### Where a moved card went (`scripts/card_finder.py`)

Last of all, the live check asks the card finder about every failing row that
says a card is missing or late: a `fetch` row, `card is recent enough` or `card
has not expired`, on a `<supplier>/<contract>/<region>` label, for a supplier the
finder covers and a row not already expected to fail (`card_finder.annotate`).
The finder reads the pages the supplier itself lists its cards on, keeps the
addresses that name the product, downloads up to four and appends to the row's
detail which of them names the running month and where each came from. It only
reports: no row changes between failing and passing. The integration reads a
moved card by itself only for Elegant, Engie and Luminus, and only the
product's own card for the month; anything else it finds waits for a person to
adopt the address in the extractor. The issue's fingerprint is the failing
labels, so the note does not refile it.

A card that moved stood on the supplier's own list before any extractor read
it, every time in November 2026, and a sitemap is no such list (it names
product families, which is how Engie Empty House was read as unpublished for two
days). For Elegant, Engie and Luminus the candidates are the integration's own
(`providers/_moved.py`, see [provider-framework.md](provider-framework.md)),
which it reads a moved card from by itself when the card is the product's own
for the month; EnergyVision's are the finder's alone. The finder reports every
candidate, marked ones included:

| Supplier | Where it looks | November 2026 |
| --- | --- | --- |
| Elegant | the listing's `/Current/<product>_Residential.pdf` links, percent-encoded since January 2027, matched on the product's key with spaces and `&` taken out | the renamed `Flex Electricity` files |
| Engie | the residential prices pages, French and Dutch, which name every document code; the same product under any term, else a sibling of its family | Empty House's `_36_` code for `_00_` |
| EnergyVision | the files its `tariefkaart-2` page (or Brusol's signup page) links on that page's own site (`on_page_site`, `providers/_links.py`), then where its listing's script looks (`_archive_card_urls`) | the month's upload folder, the page's link being dead |
| Luminus | the price-list archive's product id for the month and for the month before, each asked for the month's card | the old id's early copy, titled November and carrying October's prices (#147), reported as coming from October's id |

That last case is why it only reports: a card naming the month is not
necessarily the month's card. The tests replay each case on the real page and
card of that month (`tests/test_card_finder.py`), and the search is a command of
its own too: `python scripts/card_finder.py <supplier> <contract> <region>
[YYYY-MM]` prints each candidate, where it came from and whether it names the
month, and exits 0 when one does.

## scripts/archive_cards.py

The live check asks whether today's card still parses. `scripts/archive_cards.py` keeps the
answer: it walks the same registry, fetches every (supplier, contract, region) card through
`extractor.fetch` exactly as the coordinator does, and writes the parsed snapshot to
`<out>/cards/<supplier>/<contract>/<region>/<YYYY-MM>.json` (`scripts/archive_cards.py`). The
dict is `_snapshot_to_dict`, the same codec the integration's own Store uses for a month row,
round-tripped through Home Assistant's JSON encoder so the file holds exactly the types
`_snapshot_from_dict` reads back, plus `_seen_on`, `_sources` and, on a row settled on indices no card
printed, `_worked_out`. The run happens daily against
the `be_price_cards` repository (see `archive_cards.yml` below) and the month cache reads the result first for
any closed month, before the supplier's own archive (`snapshot_months._archived_card_from_github`,
see [coordinator.md](coordinator.md)).

One card `fetch` refuses is kept all the same: a live card whose network table lacks one of its
region's areas. The integration refuses it as its live card, since an entry on the missing area
would have no network figures (`require_every_area`, `providers/_parse.py`), but it is still the
card of its month, and for Ecofix and Dots Energy, which keep no archive of their own, the only
copy there will be. The error carries the card (`ShortNetworkTableError`, `providers/base.py`) and the archive
files it (`_published`, `scripts/archive_cards.py`). The integration bills a closed month on it,
taking the missing area from the nearest card of the same year that prints it
(`_with_nearest_area`, `snapshot_areas.py`), and passes it over where it would stand in for an
entry's own card (`_stand_in`, `snapshot_stand_ins.py`).

Three design points:

- **A card is filed under the month its label names**, read by `label_month`
  (`scripts/live_check.py`), the same function the freshness gate uses. Filing by
  capture date would put Ecopower's definitive card, which lands at the end of the month it
  covers, under the wrong month, and a supplier publishing ahead would overwrite the running
  month with next month's card. Only a label the function cannot read files under the day's
  month. A Bolt card with no end date whose label names an earlier month is filed under the
  day's month as well (`_seen_in_force`, `_COPIED_SUPPLIERS`): its variable card titled June
  2026 was current through July, which would otherwise hold no row. Ecopower's card has no end
  date either, but it lands after its month with that month's realised index, so a copy of it
  would bill the month after as settled. Not
  for a product withdrawn by then, not over a row whose card names that month, nor while
  `unparsed.json` or the run names another card for it that did not read (`_another_card`), and
  a copy goes when such a card turns up (`_drop_seen_in_force`). A card naming the month replaces
  a copy, settled or not, the backfill asks a supplier's own archive over a copy that awaits no
  settlement in place, and the checks comparing a month's cards leave copies out (`copied_row`,
  `card_rows`, `scripts/live_check.py`). A copy is known by its shape, as in the gas archive: a
  live card with no end date filed under a later month than its label names.
- **What each parse read is kept too.** The run shares one text memo
  (`memoise_text_fetches`) so a listing page or a shared card is fetched and parsed once, and a
  small recording dict (`_RecordingMemo`, `scripts/archive_cards.py`) notes which memo
  entries each fetch touched. Those texts are stored content-addressed under
  `texts/<YYYY-MM>/<sha256>.txt` and listed in the card's `_sources`, so a stored month can be
  re-read against a later parser or checked by hand. Bytes are not kept: a month of PDFs is
  tens of megabytes. The texts are written and read back with `surrogatepass`: pypdf reads a
  glyph whose font map names half a surrogate pair as just that, which strict UTF-8 refuses,
  and one such card stopped the whole walk. The live check's ceiling check reads them the same
  way (`read_text`, `scripts/card_texts.py`). A row is read as UTF-8 by every installation, so a
  row quoting one is not written and its card fails alone (`_stored`), the row held before
  left whole; a failure quoting one is printed and listed as an escape.
- **A quiet day writes nothing.** A month file is rewritten only when the parse differs from
  what is on disk, ignoring the two timestamps (`_write_card`, `scripts/archive_cards.py`),
  so the archive gains a commit only when a card changed. Months older than `--keep-months`
  (36) are removed on every run (`_prune`, `scripts/archive_cards.py`), except a product's
  newest row, which a withdrawn product's households are still billed on, and so is every text no
  row and no `unparsed.json` entry names (`_drop_unnamed_texts`): the day's copy of a listing
  page that carries a nonce, the text a rewritten row no longer reads, or the texts of a row
  pruned. Texts never go by the month they were stored in: a card published ahead of its month
  is stored the month before (EBEM's October 2026 rows read texts kept under September), and
  pruning those directories on the rows' cutoff took texts a kept row still named, so the row
  could not be replayed. Nothing reaches a text except through a row or the pages a misread card
  was found on, and on 22 September 2026 such copies were 84 of the store's 1732 texts, 10,2 MB
  of 29,3.

The cards themselves are kept too, and the same mechanism is what keeps the daily walk cheap.
The readers in `providers/_pdf.py` expose one seam, `render_through` (`_pdf.py`): inside that
block a downloaded card's validated bytes go to a hook instead of straight to the renderer. The
archiver installs `_Cards.render` (`scripts/archive_cards.py`) there. It hashes the bytes, and
for a (variant, digest) pair some stored row already names it serves that row's text from the
branch instead of rendering, so a card that has not changed since it was last stored costs one
download and no pdfplumber pass; on a Raspberry Pi the render is the 20 minutes of the walk, the
downloads are seconds. Bytes the archive has not recorded yet are written to
`--pdfs DIR/electricity-<YYYY-MM>/<sha256>.pdf`, the month being the one the row that read it is
for (so a mirrored March card is filed under March, and bytes no row names, a card whose parse
failed, under the month of the run), and the row's `_sources` entry names its PDF by that digest
alone. A card that never passed through a reader is seen there too: OCTA+'s archive hands the
card over base64 inside a JSON answer and renders it through `render_pdf`, the same seam, so the
cache records the call and the archiver adds the card to the row's sources with its text and
digest (`_sources_of`). The 112 OCTA+ months mirrored before that seam existed had no kept card
and no link; the replay that followed the change kept them. The workflow uploads the directory as release assets of the separate cards
repository (see `archive_cards.yml` below) and records where each one landed in
`<out>/pdfs.json`, the manifest the next run seeds `_Cards` from and the one place that maps a
digest to a release path: a digest the manifest does not list is written again until an upload
succeeds, so a day without the token loses nothing for good. `_prune` drops manifest entries
older than the retention alongside the rows, except one a kept row or a card on the unparsed
sheet still names: an unchanged card is uploaded once, under the month it was first captured in,
and every later month's row names that copy (`test_prune_keeps_a_pdf_a_kept_row_still_names`).

A parser fix reaches the stored months on its own. After the live walk the script compares a
digest of the parser sources (`providers/*.py`, `const.py`, the codec in `snapshot_codec.py`,
the bounds `_write_card` holds a row to in `snapshot_figures.py`, and every module the providers
import from the package, directly or not: `excise_law.py`, whose typed protected excise the social
tariff bakes into its rows, `fluvius.py` and `synergrid.py`, which read Wase Wind's network off
Fluvius's sheets, and `law_archive.py`, `archive_table.py` and `vat_rates.py` beneath them,
`test_the_parser_digest_covers_every_module_a_provider_imports`; plus the installed `pypdf` and
`pdfplumber` versions with a digest of the render code in
`providers/_pdf_render.py` and the decode bound in `providers/_pdf_bound.py`,
`providers/_pdf_bound_pdfminer.py` and `providers/_pdf_bound_pypdf.py`, and the OCR engine's
version, with the git commit it was installed from and
beside the `pypdfium2`, `numpy` and `pdfplumber` it reads a card through, since a reader release lays a card out
differently and a stored text is served to every replay and to the live check for as long as the
card's bytes stand; `_parser_digest`, `scripts/archive_cards.py`) with the one stamped in the
archive's `parser.txt`; when they differ it replays every stored row (`_replay_row`,
`scripts/archive_cards.py`): the texts the row's `_sources` name are seeded into the memo,
then, behind them and never over them, the texts the FOLLOWING month's row names. A month that
settles on the next month's card (EBEM's index, Trevion's two) reads a text its own row never
did, and without it the settlement reaches the offline session, is refused as a network error and
comes back provisional, which the replay reports as no longer settling: 16 EBEM rows and 9
Trevion ones. Behind, because the memo is keyed by URL and several suppliers publish every month
at one unchanging address: seeded first, the follower replayed Ecofix's six August 2026 rows as
September cards, label, validity and price alike. Never over them holds for an own text left out
to be read afresh after a reader upgrade too: no follower or sibling text is seeded at an address
the row's own cards were read at, whatever the reader variant. Filling that gap, the re-render of
9 October 2026 replayed 72 September rows of TotalEnergies, Engie, Luminus and energie.be on
October's card, and a parser that reads a card with another variant asks a key the row never held,
which the follower's text at the same address would answer the same way; the kept copy answers it. Between the two come the texts the supplier's
other rows of the same region and month name (`_sibling_sources`), for a card priced on another
product's card: Bolt Plenty Online reads the Online card for its formula, its rows captured before
it did named only their own, and all six were unreplayable. A sibling read its card in the row's
own month, so it goes ahead of the follower where both hold one address. Last come the texts the
following month's rows of the other regions name, for Mega's professional Smart Flex of Flanders,
which settles on the index the next Walloon card states. A card whose supplier
has moved its address since is seeded under the new address as well (`_URL_MOVES`), since the
row names the old one and the replayed parse asks for the new: Energy Knights put every card
under `par` in October 2026, which left all 72 of its rows unreplayable although each held its
card's text, and under `offtake` that December. A follower or sibling card the row's own listing
links under another address with the same file name is seeded under that address too (`_relisted`): Cociter files a card under the
folder of the month it uploaded it, so the listing the August 2026 row read links September's card
under `uploads/2026/09/` while the September row holds the later upload under `uploads/`, and the
two months it hit never settled. A row names only what its parse read, so a provider's own cache
of a card it read before would leave that card out. Before every fetch of the walk, the backfill
and the retry and before every replayed row (`_forget_earlier_reads`), two such caches are
forgotten. Frank's subscription of the card a waiver names (`frank._NAMED_FEES`): every run that
replayed the rows rewrote Frank's JN cards of November 2026 with two sources of their four, and
the next walk put the four back (`test_a_replay_names_the_card_a_waiver_takes_its_fee_off`). And
Fluvius's area sheets with the listing they are found from (`fluvius._area`, `fluvius._listing`),
which Wase Wind's network is read off: only the first Wase Wind card of a run named the listing
and the eight area pages, a replay after the walk named none, and Vol dynamisch's row of November
2026 went from eleven sources to two and back on alternate runs. The rows named the pages and not
the workbooks they link, so a replay with nothing read before it could not read the network at
all. Inside the memo a workbook is kept too, base64 under its address (`fluvius._fetch_workbook`),
so each card reads the sheets again with no download, its row names the eight workbooks among its
texts, and its replay reads its own sheets offline
(`test_every_card_of_a_run_names_the_network_sheets_it_read`,
`test_a_replay_reads_the_network_sheets_its_row_kept`). The clock is
pinned with freezegun to the row's
`_seen_on` at noon Brussels (ticking, so the
loop's timers and the render threads keep working; some extractors choose a card by today's
date), and the row is re-run through `fetch`, or `fetch_for_month` for a backfilled row, with a
`_ReplaySession` (`scripts/archive_cards.py`) in place of aiohttp. That session reaches no
supplier: the only request it honours is for a kept PDF, which a parser that now reads a card
with another PDF reader asks for, served from the `--pdfs` directory or downloaded from the
cards releases (`--pdf-base-url`), with a download kept on disk for the sibling rows that read
the same card; a HEAD answers 200 for a kept card and 404 for anything else, so an extractor
that probes candidate URLs before choosing one (Eneco's archive walks issue numbers) lands on the
card the row was parsed from. The cards the follower and sibling rows read count as kept for this
(`related`), HEAD and download alike: Eneco's archive path probes the next month's card before it
reads it, and with a 404 for it the 24 Power Fix rows whose feed-in it settles stayed at the
schema they were mirrored under, billing the printed credit. A HEAD for an earlier
version of a card the row read (`_earlier_version`) answers 200 too, since the sites keep them
all: a Drupal upload (`<name>_<n>.pdf` below the `_<m>` it holds), which EnergyVision's archive
path walks up from `_0` until one is missing, so that a row that read `_4` was sent to the
plain name it does not hold and six rows stayed at the schema they were read under, and a Mega
card of an earlier day of the month, since its archive path starts from the one of the 1st; a GET for that card's file under another folder answers the 404 the
site did, since EnergyVision's Brusol files each card under the month it uploaded it and the month
before delivery is asked first, or under the name of another upload of it (`_card_name`), since
EnergyVision corrects a card by uploading it again as `_0` and the plain name is asked in the
folders that do not hold it, and so does a GET for the card's file under its other spelling
(`_respelled`), since Mega's professional fixed cards turned "-Fixed.pdf" into "-Fix.pdf" in
October 2026 and the walk asks the old spelling first; anything else is refused as a network error, and the row is
reported as not replayable and left as it was, as is a row whose text file is gone or whose
archive path no longer settles it. The run reports rows `reparsed`, whose parse came out
differently, apart from rows `restamped`, rewritten only to stamp the running schema, which every
schema bump does to every replayable row. Both rows are read back through the codec before they
are compared (`_read_back`), so a bump that adds a field, written at its default into every row
that lacked the key, restamps them too: the v71 bump, which added `fixed_for_term`, counted 1427
rows reparsed, and read back through the codec 1418 of the 1689 rows its run rewrote had changed
by the stamp and that key alone. A kept card download is retried the way a live fetch
is (`_fetch_with_retry`, `scripts/live_check.py`), since a re-render downloads every kept card and
one blip among them repeated the whole re-render the next day. The download follows a redirect
only where the extractors would (`checked_request`): a release asset redirects to GitHub's
storage, and a refused redirect fails like a 404, neither retried nor holding the stamp. The
body is read under the cap the walk stored it under (`read_capped`, 64 MiB), and a larger one
fails the same way. One
that still does not download for a reason unrelated to the card (a network error, a 5xx, a 429, a 408 or a 403) leaves
`parser.txt` as it was, so the next run replays the rows again: stamping over them had them
never looked at again until an unrelated parser
edit, while the integration reads a closed month from here first. A row whose parse came out differently is rewritten,
keeping its capture day; `_cached_at` moves. A live row whose replay reads another month's card
is not: the walk files a live card under the month it names (`_card_month`), so that card is
one the row never held, asked at an address it never named by a resolver fixed since the
capture day and answered from the next month's row. Elegant's renamed files and EnergyVision's
upload folders put November's cards into four October rows that way on 3 November 2026 (issue
#156); such a row is reported as not replayable and keeps its own card, as `_retry_unparsed`
never files a card over another month's row. A live row read after its month, off
a card the supplier still served in the first days of the next, is tried once more with the clock on
its month's last day: on its capture day Mega's reader asks for the new month's card first, which the
session cannot say was not out yet, and 16 of 145 December rows read again on 3 January could not be
replayed (`test_a_card_read_after_its_month_replays_as_of_its_month`). A live row that still does
not replay is asked of the supplier's archive for its month, and replayed on that where the card
is of the row's month and the parse read everything the row was read on: EBEM's page of 31 December 2026 linked January's card beside
December's under a name that day's parser did not know, and the next one took January's for the
December row (`test_the_replay_asks_a_row_s_own_month_when_it_reads_the_next_card`). A copy of a card seen in force after its month
replays under its month while the card read names the month its row names. A row kept that way stays at the schema an older
parser wrote it under, and installations go on reading it; the walk's log alone said so, and the
21 rows the replay of 7 December 2026 could not read went unnoticed. `--unreplayable FILE` lists
every row the replay could not read again, each with the reason, a card of `unparsed.json` it
still cannot read included, and the `ocr` job files them under
`archive-cards-unreplayable`, fingerprinted on the rows, so the same rows again within the week add nothing and a row fixed or
newly listed is posted at once (`test_the_rows_the_replay_could_not_read_are_filed`). The body
lists whole lines up to 60,000 bytes and counts the rest, since a replay that reads no row lists
thousands and GitHub refuses a body over 65,536 characters
(`test_the_rows_the_replay_could_not_read_fit_one_issue`). Nothing closes the issue: once the
rows replay, nothing more is posted, and it is closed by hand like the other archive issues.
A row mirrored from a supplier's archive is not held to it: Ecopower's dynamic card stays in
force across months, so its rows name the month it was published. The replay is a regex pass
per row, no download
and no render, so it is minutes for the whole branch, and a day without a code change replays
nothing. `--reparse` forces it; `--rerender` also leaves the PDF texts out of the seed, so every
card is fetched back from its kept copy and rendered afresh, at the cost of downloading every
kept card. A pdfplumber or pypdf upgrade, or a fix to the render code, takes that path by
itself, card by card: each PDF source names the readers and render code that made its text
(`"readers"`), a stored text is served again only to the same, in the walk, the replay and the
live check alike (`StoredTexts`, `scripts/card_texts.py`), and the replay renders afresh every
card whose text others made. The workflow gives the run that will render them, the first after
the upgrade, the six-hour budget a dispatched re-render gets (`rerender_due`, `Size the walk's
budget`); a row that replay could not replay keeps its old texts without holding later runs on it.
A re-render past that budget handed nothing over and moved no stamp, so the next day started it
again on the same budget, never to finish: the 5 November 2026 one took 3 h 08 for about 4070
rows, and the archive held 5300 on 2 December. The walk step passes `--replay-deadline`, 20
minutes short of its own limit, and the replay stops before its next row once it is past
(`_replay_all`): the rows it reached are written with the texts they rendered, the run logs a
warning, "replay stopped at its deadline: N of M rows replayed", which shows on the run's
summary, `parser.txt` is left as it was, so a re-render's next run gets the long budget again,
and the run ends normally and hands everything over. The rows go in the order of their capture
day and path, and `replay.json` in the archive folder keeps the parser digest, whether every
card was rendered (`--rerender`) and the last row gone through. The next replay under the same
parser and mode resumes after that row (`_read_progress`), and says so in the log, whatever
changed: a parser fix alone
leaves every text current, so carrying the renders over gave it nothing and it stopped at the
same row every day (`test_a_parser_only_replay_stopped_at_its_deadline_resumes`). A re-render
gets the texts too: a row past the mark whose card a done row read is served it
(`test_a_replay_stopped_at_its_deadline_carries_on_the_next_day`). A progress file that is
missing, unreadable or left by another parser or mode means starting over, as does a stop after
a kept card failed to download, since that row would otherwise be passed over: the warning then
says the next replay starts from the first row, and the download failure is logged too
(`test_a_stop_that_missed_a_download_starts_over`). A replay that completes removes the file,
and so does a run that replays nothing. A row the walk wrote since the stop is written by the current parser
anyway. The 20 minutes are for what follows the replay in the script, the law and the
regulators' sheets, about ten seconds on 2 December 2026, and one sheet failing its three
attempts. A dispatched `--reparse` or `--rerender` that stopped while `parser.txt` was current
resumes only if dispatched again before the next scheduled run, which replays nothing and so
removes its mark: a mark kept past it cut a later full `--reparse` short
(`test_a_run_that_replays_nothing_drops_the_mark`). A source the OCR engine
read names the engine instead (`"ocr"`), and an engine move alone reads again only those cards,
serving every other card its stored text within the usual budget: the engine is installed from
a pinned commit of its main branch, its version stamped with that commit, so moving the pin moves
its version, and only a page-image card can come out differently. Moving the `pypdfium2` or
`numpy` pin beside it, or the `pdfplumber` one, counts as the engine moving. The live
check installs no engine and serves the archive's readings as they are. A row is rewritten only
when what a source was or what it parsed to changed: the path of the text it was read from is
not compared, because a listing page with a nonce or a render that is not byte-stable would
otherwise rewrite the row every day for nothing. A fresh archive only stamps the digest: it holds nothing older
than the parser that wrote it.

Every run also rewrites the listing for people at the archive root, in a fixed order so a day
that changed nothing rewrites it to the same bytes. `_write_coverage`
(`scripts/archive_cards.py`) writes one sheet per supplier under `coverage/`, a table with a
row per contract and region and a column per month the archive holds, and `coverage.md`, the index
naming the sheets; a sheet whose supplier has no rows left is removed. Each cell links what the month was parsed from and what
came out of it: `pdf` is the card in the cards repository's releases, once the manifest says
where it landed (until then the bare word), and of the several a row can name (the next month's,
which it settled on, a feed-in sheet) the one its `source_url` gives, `page` the text of the page a page-parsed row read,
in the archive, and `json` the row itself; a month copied from the supplier's archive carries
`(mirror)`. That is the answer to "is my month covered, where is the card, and what did we read
off it". A card that downloaded and would not parse gets a cell too, `pdf` and `(not parsed)`
with no `json`: some months a supplier publishes its card as page images that no reader can
read, and those bytes are uploaded like any other card, so something has to say which card they
are. Every contract and region that read the card names it, though the walk downloads a shared one
once (`_cards_read`). A region refused a card as another's alone (`OtherRegionCardError`,
`providers/base.py`: Bolt's Plenty Online cards of January 2027, for Flanders) names nothing: it has no
card this month, like a product its supplier lists none for, so its line says `failed` each day and
its month holds the copy filed before, else is blank. The message does not tell the two apart: Plenty
Online whose Online card is gone fails as a missing card too, and its own card did go unread. A
card whose row the walk or the backfill refused to write (`_stored`), a figure out of its
unit's bounds being a misread, is named too (`_name_misread`). The walk's is named with the
pages it was found on, whose stored texts `_retry_unparsed` reads it from beside the kept card, so
a parser fix that reads the card from the same pages makes it a row though the supplier serves
neither any more. The backfill's is marked `"via": "archive"`, like a card `_name_refused` names
below: the backfill asks the supplier's archive for it again while the month has no row, so it
becomes a row only while that archive still serves it, and only while the month lies within the
daily run's `--backfill 12` (a withdrawn product's signing cards further, `_backfill_depth`); an
older month only a dispatched backfill asking that far reaches.
`_write_unparsed` keeps that list in `unparsed.json`, by the row the card would have become,
merged with what earlier runs saw so a run over one supplier does not forget the others, and an
entry whose month has a row is dropped, so a month that starts parsing leaves by itself, as is one
whose cards a row the walk filed for the same contract and region already reads: a card filed
under the month it names rather than the one it was captured in. A row the backfill settled does
not count, since Trevion settles a month off the index alone on the next card, whose own month may
still fail to parse. A past month's card that its reader downloaded and answered None for, which
a reader does so the month cache does not ask again every hour, is named too (`_name_refused`):
under the month asked, filed in that month's release, and only where no row names its bytes, since
a fetch may read another month's card on its way to None. Belvus's cards up to August 2026 were
kept so, under the month of the run with nothing naming them. Such an entry is marked `"via":
"archive"` and `_retry_unparsed` skips it, as the backfill asks the supplier's archive for that
month again while it has no row.
`_write_vat` writes `vat.json` from the rows too: per card month, the VAT rate the rows' cards
state (`taxes.card_vat_rate`), `residential` from the residential contracts and `standard` from
the professional ones. A month gets a `rate` only when at least three suppliers state one and
none states another; a disagreement is written as `disputed` and a lone rate as `too_few`, and
an installation reads neither (`vat_rates.py` keeps the last month that agreed).
`_write_law` writes `law.json` after the walk has read the law (article 419 fetched the way a
card is, `_fetch_card`, so a network failure is tried again after a pause, then read with
`excise_law.parse`; a read that failed all the same costs the run nothing): per month from
`excise_law.FIRST_MONTH`, October
2022, up to the current one, the `standard` and `protected` excise `excise_law.py` bills. A month
it still gives is written again, rate by rate, and one it no longer gives keeps what was written,
which `law_archive.py` reads for a month the law an installation holds does not give. Under
`energy_fund` it keeps, per year, the non-residential energy fund `energy_fund.read_rates` read
off vlaanderen.be in the same run, a year the page gives again written again and one it no
longer gives kept, which `energy_fund.py` reads for a year the page an installation read does
not give.
`_write_network` writes `network.json` after the walk has read the regulators' sheets
(`_network_months`): every Fluvius area's sheet, Brugel's, and each Walloon operator's CWaPE grid
with the transport grid, for last year and this one, read with the integration's readers
(`read_area_terms`, `read_network_terms`, `read_listing`, `read_grids`, `read_transports`) and
fetched the way a card is (`_fetch_card`). Per month up to the current one and per DSO key, it
holds the overlay fields the integration bills (`overlay_fields`), excluding VAT, off the sheet
of the month's own year, a CWaPE grid from 2026 only. A Walloon DSO's month is written only
when both its grid and the transport grid read, never half of it. A DSO's month read again is
written again, one no longer read keeps what was written, and a month past the rows' retention
goes with them; a sheet that failed costs the run nothing. `network_archive.py` reads it for the
fields an installation's own reading of the month's year leaves unset, ahead of an earlier
year's sheet standing in, and refuses an entry missing a field an overlay needs.
`_write_listings` writes the sheets and the VAT table and removes the `pdfs.md` index earlier versions wrote, since the sheets link every file now.
The workflow rewrites them once more after the uploads (`--index-only`, no fetch) so the
day's new files are linked the day they are uploaded, writes the two READMEs itself (`Write the
two READMEs`: the root one names the namespaces, the `electricity/` one the layout) and pushes
the lot with the day's rows (`Commit and push what changed`), so a person on that repository's
releases page is one click from the names; each release's notes point there, and a search of
that repository for a file's digest finds its sheet.

A card whose reader refuses it -- a supplier publishing page images, which Ecofix has done
since August 2026 -- is handed to `ocr_price_cards` (`_ocr_text`, `scripts/archive_cards.py`)
before it is given up on. That engine knows the fonts those cards are set in glyph by glyph and
refuses a mark it cannot place; the reading is taken from `trusted_text`, which drops any line
carrying a refused mark, and is held to the floor the card's text layer was held to (its
supplier's own `MIN_TEXT_CHARS` where it sets one, else `_MIN_TEXT_LAYER_CHARS`, carried on the
`CardNotReadableError`),
so a mostly-refused page is no row rather than a row of silent misses. The row it produces
marks the SOURCE it read that way, as `"ocr"` on the `_sources` entry beside the pdf digest it
describes, the engine and library versions that read it; every other PDF source names the text
readers and render code instead (`"readers"`). An installation
asks the sources (`_row_read_by_ocr`, `snapshot_months.py`) to know whether to tell its user the
figures came from a reading.

The mark belongs to the document, not to the row, because a row can read two and only one of them
need be the unreadable one: **137 of the archive's 1.686 rows read two cards**, and a row-level
mark makes the readable one look unreadable for as long as it is read beside the other. It also
has to outlive the run that discovers it. The reader is what finds a card has no text layer, and a
card whose bytes have not changed is served its stored text without the reader running, so
`StoredTexts` reads the mark back off the rows to keep it.

The row used to carry a derived copy as `"_ocr"` as well. Nothing kept it in step with the
sources, and it was **never once written**: not one of the 1.686 rows had it, the Ecofix months
read off page images included, so the Repairs card it drives had never appeared for anybody.
It is gone rather than migrated, because nothing was ever reading a value that never existed.
Rows captured before the mark worked were set by measurement; a supplier that starts rasterizing
now is marked on its first walk.
The engine is installed by this workflow alone, which runs 3.13 for everything else and 3.14 for
it: no installation ever decodes a card, it reads the row.

A card the engine cannot read, or whose reading fails the parse, is also named for an issue of
its own, since the live check has no reading of such a card and only notes it. The walk writes
those failures to the file `--ocr-failures` names (`_ocr_failure`, `scripts/archive_cards.py`),
and the `ocr` job files them under the `archive-cards-ocr` label, fingerprinted on the cards so
the same card failing again within the week adds nothing. That list, the glyphs the walk finds
its library lacks and the rows the replay could not read again come from a job that runs
third-party code on what the suppliers serve, so each is posted in a code block no line of it
can close: its CRs go and every line starts with `- `
(`test_the_walk_s_lists_stay_in_their_code_block`).

A card that even it cannot read is named in `unparsed.json`, by the row it would have become,
with the url it was downloaded from beside each digest. That url is the half that matters later:
an extractor asks for a card by url and cannot be told to want a digest, so it is what lets
`_retry_unparsed` hand the kept bytes back. The retry runs on the same trigger the row replay
does, a changed `parser.txt`, and for the same reason -- such a card cannot be fetched again,
since a supplier serving one url overwrites it the next month, so the kept bytes are the only
copy there will ever be and the reader is the one thing that can change the answer. The day a
reader learns to read them they become rows and their entries disappear. The clock is pinned to
the middle of the month the card was captured in, the way a row's replay is pinned to its
capture day, so a parse that reads "valid until" against today does not decide a card from two
months ago is expired. A month that already has a row is not retried: `unparsed.json` keeps no
entry for such a month, so the row was filed by the same run's walk from a later card that parsed,
and on 1 October 2026 TotalEnergies' morning template would otherwise have gone over it. An entry
is keyed on the month its card was captured in, which is all a card nobody could read can say, and
a supplier still serving last month's card on the 1st is captured in the new month; once read, the
card is filed under the month it names, the way the walk files it (`_card_month`), and not over a
row that month already has.

`--backfill N` runs a second walk after the live one: every supplier that keeps an archive of its
own is asked, through the same `fetch_for_month` the integration uses, for each of the N closed
months before the current one that the archive does not hold yet, at most `--keep-months` of
them since a month past the retention would be stored only to be pruned and its PDFs uploaded
only to be deleted, and each answer is stored under
the month asked for with `_via` set to `archive` (a live capture carries `live`). A month the
supplier answers None for is left absent, as is a card still flagged provisional (Eneco's
estimate before the next card prints the settled index), so a later backfill fills it once it has
settled, and a month already on disk is not asked again, with one exception. A month held as
caught live on a card indexed on its own month (`_settles_after_its_month`, `snapshot_months.py`:
an energy leg flagged `month_indexed` or `quarter_indexed`, a `SpotMonthlyRates` leg, or an
injection credit on a month mean) holds the estimate that card printed while the month ran, from the month before's
index, and the supplier settles the month on the card after it. At a supplier flagged
`settles_on_next_card` such a row is asked for until `fetch_for_month` answers settled, then replaced by that answer under `archive`
(`_awaits_settlement`, counted as `settled` in the summary); while the answer is still
provisional or None the live row stays. The live walk never writes a card back over a closed
month already filed under `archive`, which keeps a supplier still serving last month's card on
the 1st from undoing the settlement. A supplier with `settle_month` (Luminus, TotalEnergies, Bolt, Elegant, the social tariff) is the exception
to the replacement: every row of its, live or archive, is settled in place (`_settle_held`), the
row keeping its sources, capture day and every field but the re-priced month-indexed rates. The
backfill runs before the replay of the same run, so while `parser.txt` is stale such a row is
first replayed alone under the current parser (`_reparsed`) and settled on that parse, or left
for a later run if it does not replay, the run printing why
(`test_a_held_row_that_no_longer_replays_is_left_unsettled`): settled on what the older parser read and written at the
current schema, it kept that parser's figures for good whenever the replay stopped at its
deadline before reaching it, since the integration takes a settled row at the current schema as
final (`test_a_row_settled_in_place_is_settled_on_the_current_parse`). A
settle that moved one leg and left the month provisional (TotalEnergies' feed-in card lagging its
tariff card) is written all the same and asked again daily; its other leg settles only while the
next card is still the live one. A replay of such a row puts the stored index back on the
re-parsed card (`settled_as`), and so does a replay of an Elegant row, settled on an index
series it does not ask again (`settling_as`); the row keeps the sources it settled on, the series
or, before December 2026, the next card, though the replay does not read them, since dropped
they left the archive no copy of what the month settled at
(`test_an_elegant_month_settled_before_replays_without_the_series`). Such a row stays `live`, so the live walk also leaves a closed
month alone once any leg of its row is settled (`_settled_row`), should the supplier's address
serve that month's card again.
A month a supplier settling in place has no archive for (`month_fetcher` answers None) is walked
for its held row alone: nothing is backfilled or offered again, and a row settles only while the
next card is the live one, so only last month's row is asked; an older one never will settle, and
asking it again every run is for nothing. TotalEnergies' archive covers each product from the first
card it kept and the parser reads (`archive_covers`), so its older rows settle on the copies of the next cards. A row the supplier hands
back as it was (Luminus on a next card naming another month) is left alone and counted
`unchanged`, not `settled`.

Bolt's cards of January 2027 print no table of the quarter's indices, so nothing on them settles
October to December 2026. The same pass works the indices out from the day-ahead and Synergrid's
profiles (`_WorkedOut`, `scripts/bolt_quarter.py`,
[providers/bolt.md](providers/bolt.md#a-quarter-no-card-prints)), once a run and only for a row
whose product already shows a card of the next quarter without a table. The row says
`_worked_out`, which every installation ignores. A download that failed or is short prints one line
and leaves the rows for the next run; it is no failure of Bolt's. Such a row is asked for as long as
the next quarter runs, so a card that does print the table settles it over and drops the key, and a
replay keeps both the figures and the key.

September 2026 was the first month the archive held live
for every supplier, and Eneco, EBEM, Mega and Trevion were billed on those rows until this. The branch thus mirrors the supplier
archives: insurance against a supplier dropping its own, and a cheap read for
any month a supplier's own path cannot serve. A withdrawn product whose households bill on the
card they signed is asked further back, to the first card it prices a signing on, within the
retention (`Contract.signing_cards`, `_backfill_depth`): DATS 24's from April 2023, November 2023 on
in a November 2026 run, its households' only copy once the Colruyt CDN empties. A run asking no backfill,
`--backfill 0`, asks no month for it either. The daily schedule runs with `--backfill 12`,
so a newly added supplier gets its last year mirrored on the first run after it lands, a year
being as far back as a promotion's signing month matters; the workflow's manual dispatch takes the
number as an input, 12 by default. A month on disk is never asked again, so once the year is
filled only the months the suppliers do not serve are: 808 of them on 2026-09-29, which took the
day's run from 3 minutes to 18.

Per card, transient failures are retried three times with the live check's own classification
(`is_transient_fetch_error` plus a bare `TimeoutError`) and a permanent one is recorded and
skipped, so one supplier never stops the walk. The custom supplier has no card and a supplier
past its `deprecated_until` has left the market, so neither is asked (`_targets`,
`scripts/archive_cards.py`). The social tariff is asked like any supplier, though the runners
cannot read the law its excise comes from: its rows carry `protected_excise_unread` for the
months the law decides, and the integration fills the rate when it reads them. The script exits 0 when at least one card was stored or
confirmed unchanged and 1 when none was, which is a runner-wide problem rather than a
supplier's; it files no issues, the live check already does that.

`tests/test_archive_cards.py` drives it with a stub extractor and a canned page: filing by
label, the shared-page attribution, the no-op repeat run, the digest-keyed render skip and PDF
retention, the replay on a parser change (and only then), the rows a replay must leave alone, a
reader that changed variant getting its kept PDF back, the retry split, the skip rules, the
backfill's absent and provisional months, the settlement of a month held live, a Bolt quarter worked
out where its next card prints no indices, the retention and the exit code.

## GitHub workflows

Six workflows live under `.github/workflows/`.

Every action they use is pinned to a commit, with the release or the branch it was taken from in
a comment beside it, and so is the OCR engine the card archive installs from git, with the
`numpy` and `pypdfium2` it reads with: a tag or a branch is whatever its repository makes it
next, and these run beside the cards token and on the cards installations bill on
(`test_every_action_and_git_install_names_a_commit`, `tests/test_autorelease.py`). To move one,
look up the commit the new tag names (`gh api repos/OWNER/REPO/commits/TAG --jq .sha`) and
change the hash and its comment together. The pins stop at the action: `hacs/action` runs the
`ghcr.io/hacs/action:main` image and hassfest the untagged `ghcr.io/home-assistant/hassfest`,
which their repositories move, so both jobs keep a read-only token.

### test.yml - Tests

Runs on push to `main`, on every pull request, daily, and on manual dispatch
(`.github/workflows/test.yml`). It pins Python 3.13 and installs the toolchain from
`requirements-dev.txt`, where every version is pinned: `homeassistant==2026.2.3`,
`pytest-homeassistant-custom-component==0.13.316`, `ruff==0.16.0`, `pytest-freezer==0.4.9`, so an
upstream HA-core, test-shim or linter release cannot silently turn the suite red on `main`. The
live check and the endpoint probe take their versions from that same file with pip's `-c`, so a
version is written down once. The integration's own requirements (`pypdf`, `pdfplumber`,
`defusedxml`, `pyxlsb`) are not in it, since an installation does not pin them either. Home
Assistant installs a requirement only when no installed release meets the manifest, with `uv pip
install --upgrade <requirement> --constraint package_constraints.txt`, so a fresh install reads
its cards with the newest release the manifest allows and an older one keeps what it had, down to
the floor (`pypdf>=6.21.2`, the gas integration's too). `scripts/install_requirements.sh` installs them the same way,
`newest` as the manifest writes them under the constraints of the Home Assistant installed,
`floor` at each `>=`, and the suite runs on both as two jobs; the live check, the endpoint probe
and the card archive read with the newest. Both ends matter: the readers' bounds wrap pypdf's
internals by name, and its plain text moves. pypdf 6.20.0 changed how plain text breaks its lines
(headings and their hours run together on Luminus's Wallonia cards) while every workflow was still
on 6.18.0, and only a suite run on the new release showed it; 7 sets a space between those
headings and their hours and prints Cociter's `HOURL Y` and `BEL PEX` whole; 7.2 keeps the pieces
drawn on one line together where 7.1 put each on a line of its own, which broke every Mega card
while CI still read with a pinned 6.21.4. 7.3.1 makes the text of a string's codes through a new
method, which the bound's character count missed until it was wrapped too. The lint rule set is itself pinned in `pyproject.toml` (`[tool.ruff.lint] select`: pycodestyle, pyflakes, isort, pyupgrade
for Python 3.13, bugbear, simplify and ruff's own rules, the set the gas integration lints for,
with line length left to the formatter and the ambiguous-Unicode rules off because the parsers
match the dash and space variants the cards print), so a ruff upgrade cannot expand what is
linted for; `[tool.ruff.format] exclude` keeps the formatter off Markdown. The steps are:

| Step | Command | Notes |
| --- | --- | --- |
| Lint | `ruff check .` then `ruff format --check .` | `.github/workflows/test.yml` |
| Type check (production) | `mypy --strict custom_components/be_electricity_prices` | strict; production code must be strict-clean (`.github/workflows/test.yml`) |
| Type check (tests + scripts) | `mypy custom_components/ tests/ scripts/` | non-strict; covers `live_check.py` so a regression surfaces on PR rather than in the next daily scheduled run (`.github/workflows/test.yml`) |
| Restore the fixture text | `actions/cache` on `tmp/fixture_text` | what `fixture_text` read on an earlier run; see above (`.github/workflows/test.yml`) |
| Tests | `pytest tests/ -q -n auto --dist loadfile` | `.github/workflows/test.yml` |

`concurrency` cancels a stale push/PR run when a new commit lands (`.github/workflows/test.yml`).
The non-strict pass over `tests/` and `scripts/` is why the `# type: ignore[arg-type]` convention
described above exists.

Both jobs run on the Home Assistant release `hacs.json` names, 2026.2.3, whose constraints hold
Pillow at 12 and so pdfplumber at 0.11.9. A third, `test-current-ha`, runs the suite on a current
release (`HA_VERSION` in the workflow, 2026.11.3) on the newest requirements, as a new installation
of it gets them: pdfplumber 0.11.11 and Pillow 13. Home Assistant publishes its test harness,
`pytest-homeassistant`, with each release under the same version, while
`pytest-homeassistant-custom-component`, which the other two use, stops at 2026.10, so the tests
take the harness's helpers from `tests/harness.py`, which imports them from whichever is installed.
Its `open_repair` starts the fix flow of a Repairs card, which releases do in different ways.
That job runs no type check: 2026.11 types its schemas with probatio, which the integration is not
written against yet.

The three jobs of `test.yml` install the harness under their Home Assistant's own package
constraints file, fetched from core at that release's tag, as an installation resolves it. A plain
`pip install` takes whatever the harness's loose requirements allow: habluetooth 10, released on
20 December 2026, has no `habluetooth.util.recover_adapter` for the harness's autouse bluetooth
fixture to patch, and every test of `test-current-ha` errored at setup on 2026.11.3. The other two
jobs had stayed on habluetooth 6.1.0 unconstrained, where the constraints give 5.8.0. The live check,
the card archive and the endpoint probe run no harness, and install Home Assistant under
`requirements-dev.txt` alone.

### validate.yml - Validate

Runs on push to `main`, on pull requests, on a daily `cron: "17 6 * * *"`, and on manual dispatch
(`.github/workflows/validate.yml`). Two independent jobs:

- `hacs` runs `hacs/action`, pinned to a commit of its `main` branch, with
  `category: integration` (HACS repository requirements).
- `hassfest` runs `home-assistant/actions/hassfest`, pinned to a commit of its `master` branch
  (Home Assistant's manifest/brands/services validation).

These validate packaging and manifest conformance, not runtime behaviour.

### live_check.yml - Live extractor check

Runs on the daily `cron: "17 6 * * *"` (06:17 UTC, after suppliers' overnight publication), on
manual dispatch, and on pull requests that touch `providers/**`, the package modules it loads
beside them or the providers import (`const.py`, `api.py`, `archive_table.py`, `brugel.py`,
`cwape.py`, `day_night.py`, `excise_law.py`, `fluvius.py`, `law_archive.py`, `pricing.py`,
`snapshot_figures.py`, `synergrid.py`, `vat_rates.py`, a list
`test_the_loader_binds_what_the_providers_use` holds to what `_load_providers` loads),
`scripts/live_check.py`, `scripts/card_finder.py`, `scripts/card_texts.py` and `scripts/month_jump.py` (which it imports),
what picks the readers and the Home Assistant it reads with (`requirements-dev.txt`, the
manifest and `scripts/install_requirements.sh`), or the workflow itself
(`.github/workflows/live_check.yml`). It runs as two jobs. `check` runs the extractors and the
card readers, third-party code, on what the suppliers serve, with a read-only `github.token` and
`persist-credentials: false`. `file` holds the `issues: write` token, runs no Python and files the
extractor, drift, catalog, tax, network, card-edition and figure-jump issues from the reports `check` hands
over as an artifact, downloaded under `tmp/report` so nothing in it lands on the issue script
(`test_the_issues_are_filed_by_a_job_that_runs_no_check`). A process the check leaves behind ends
with its runner and never shares one with the token that writes issues.

The odd minute is deliberate. GitHub documents the start of every hour as a high-load slot for the
`schedule` event and says queued runs may be dropped when the load is high enough, which is exactly
what happened on 2026-08-27: neither this workflow nor `validate.yml` produced a run from the 06:00
slot, no delayed run and no `startup_failure`, just nothing. A dropped slot is not recovered
automatically, so the day's check has to be dispatched by hand:
`gh workflow run live_check.yml --ref main`.

The minute in the cron is a request, not a start time. Measured over 7 to 14 September 2026 this
check started between 10:55 and 12:59 UTC, four to seven hours after the slot it asks for, and the
card archiver (`cron: "41 5 * * *"`) between 09:34 and 10:58. The 36 minutes between the two crons
therefore decide nothing. Having the archiver go first is worth something, since this check then
takes that day's renders from the archive rather than repeating them, and the queue has kept that
order so far; when it does not, this check renders more cards and runs longer, which is the entire
cost. That is why neither workflow is chained to the other with `workflow_run`: an archive run
GitHub sheds would otherwise take the day's supplier check down with it.

The `check` job installs the pinned HA version (needed because `providers/_pdf.py` imports
`homeassistant.util.dt`), clones `be_price_cards` shallow under `tmp/cards` so the harness can
take its renders from the archive's texts (`Rendering only what changed` above; the clone is
public, so it needs no token and works on a fork's pull request, and a clone that fails just means
everything is rendered), and
runs `scripts/live_check.py` inside a two-tier retry loop
(`.github/workflows/live_check.yml`). The retry exists so an issue is filed only when a supplier
is still broken roughly an hour after first detection, not for a transient CDN blip (issue #30):
seven attempts with delays `10 30 60 120 300 3000` seconds, bounded by a 5400s wall-clock deadline
so the job always hands its reports over before the 120-minute job timeout. Only a bit-0
(extractor) failure is retried; catalog and drift signals are stable and break out immediately.

Breaking out on a green attempt is not enough on its own. On a slow runner every attempt times out
on a *different* random subset of suppliers, so no attempt is ever green and the loop filed
whichever hosts were unlucky on the last one: issue #61 ran six attempts and produced 21 failures,
all `TimeoutError`, all transient, and every card fetched fine off-runner. So the loop also
intersects the per-attempt failures and only a check that failed in **every** attempt is filed.
`scripts/live_check.py` writes each attempt's failing check labels to `extractor_failures.txt`
alongside `report.md`, and the loop folds them with `awk`. When the
intersection empties and no scope is left unjudged it stops retrying (there is nothing persistent
left to confirm), and once it ends with the intersection empty it clears
bit 0 from `rc`, leaving the catalog and drift bits alone. A real regression - a parse error, a
withdrawn card - fails the same checks every attempt and still files.

An attempt that could not judge a check does not count against it. A card that did not fetch never
reaches its assertions, and a supplier that hit its hard timeout or an unexpected error none of
its own, so a plain intersection read the missing label as a pass: one fetch timeout in one of
the seven attempts dropped a real parse regression on that card and ended the run green.
`_unevaluated_scopes` writes what the attempt could not judge to `unevaluated.txt`, as scopes (a
`<prefix>: fetch` covers that prefix, a `<supplier>: hard timeout` or `unexpected error` the
supplier, as `mega: listing fetch` covers Mega, a crashed freshness phase every `<supplier>/freshness`, and a row whose page did not read
its own label, Frank's CMS row every `frank/freshness` row since they all read its answer), and
the loop keeps a label it holds when the attempt failed it again or left its scope unjudged, a
label being in a scope when it is the scope or starts with the scope and `:` or `/`. A row's own
label and nothing wider: its prefix covered the card's other rows, which the same attempt judged,
so a fetch that failed once and passed on every later attempt was filed
(`test_the_retry_loop_keeps_a_failure_an_attempt_could_not_judge`). An expected failure names no
scope: it is never filed, and an unreadable card would leave its scope unjudged on every attempt.
A freshness row whose page did not read passes, so an attempt with nothing else failing ended the
loop green and a stale card failing every other attempt went unfiled. Such an attempt now sets bit 0
with an empty failure list, and the loop does not stop while a scope is still unjudged
(`test_the_retry_loop_waits_for_a_page_that_did_not_read`); a page that never reads files nothing. The loop also carries the
scopes no attempt has judged so far (`unjudged.txt`), and a label failing for the first time joins
the list when its scope is still among them: seeded from attempt 1 alone, a card that did not fetch
there and failed its parse on every later attempt was never filed. The fetch and timeout labels
are held to the same rule, so a card that 404s on every attempt still files, and timeouts that
rotate between hosts still clear. Two trade-offs remain. A genuinely intermittent
regression, say a CDN serving two card layouts round-robin, is suppressed until it becomes
consistent. And a failure judged on one attempt only, its card unfetched on every other, is filed
on that one sighting.

The extractor issue body leads with those persistent failures, because the report under them is the
last attempt's and on a slow runner also lists checks that failed only that once.

The `file` job then branches on the `rc` the check hands it to open or update six distinct issues through
`scripts/file_ci_issue.sh`, which finds the one open issue by its label (never by a title substring,
so a manually opened issue cannot catch these comments) and posts a comment only when the failure
changed or the last post is older than a week. Each body ends in a hidden fingerprint marker: for
the extractor issue it is a hash of `persistent_failures.txt`, for the catalog, tax, network,
edition and jump issues a hash of `catalog_failures.txt`, `tax_failures.txt`,
`network_failures.txt`, `edition_failures.txt` and `jump_failures.txt` (each report also lists every passing row
under its pass count, and a tax row's detail counts the other suppliers, so hashing the report
posted the same open failure again whenever an unrelated row changed), for the drift issue a hash
of `drift_fingerprint.txt` (the report itself carries the measured seconds and bytes, so hashing it
never matched the previous day and a supplier over its budget for weeks got a comment a day), and
the script compares the marker on the issue's latest post with the one it is about to write.
Only the bot's own posts count (gh names it `app/github-actions` as an issue's author and
`github-actions` as a comment's), since anyone can comment and a comment repeating the last
marker kept the same failure quiet for another week; and only the last marker of a post, the one
the script writes, since a report can quote one. A supplier that stays broken therefore gets one issue and one comment a week
rather than one a day, which was the last open piece of the live check's noise problem, while a
failure that changes shape is still posted the same morning. `tests/test_file_ci_issue.py` drives
the script through a fake `gh`.

| rc bits set | Step | Label | Issue title prefix |
| --- | --- | --- | --- |
| bit 0 (rc 1/3/5/7) | Open or update extractor-broken issue | `live-check-extractor` | `[live-check] supplier extractor broken` |
| bit 2 (rc 4/5/6/7) | Open or update drift issue | `live-check-drift` | `[live-check] supplier drift detected` |
| bit 1 (rc 2/3/6/7) | Open or update new-products issue | `live-check-catalog` | `[live-check] new supplier products detected` |
| bit 1 (rc 2/3/6/7) | Open or update new-products issue | `live-check-product-gone` | `[live-check] a registered product left the supplier listing`, when no new product is among the failures and a registered one is gone |
| bit 1 (rc 2/3/6/7) | Open or update new-products issue | `live-check-discovery` | `[live-check] supplier product discovery failed`, when no product is new or gone among the failures |
| bit 1 (rc 2/3/6/7) | Open or update tax-block issue | `live-check-tax` | `[live-check] a supplier's federal tax block disagrees` |
| bit 1 (rc 2/3/6/7) | Open or update tax-block issue | `live-check-tax-fluvius` | `[live-check] the Fluvius tariff sheet can no longer be read`, when the sheet or its analog kWh rate are the only failures |
| bit 1 (rc 2/3/6/7) | Open or update tax-block issue | `live-check-tax-schedule` | `[live-check] an operator's published hours no longer match`, when every failure is a schedule row |
| bit 1 (rc 2/3/6/7) | Open or update tax-block issue | `live-check-tax-reader` | `[live-check] a federal tax source is unreadable or disagrees`, when every failure is one of this repository's `_federal:` reader rows (the law on Justel, the archive's VAT table, the VREG ceiling, the month's tax block against the law) |
| bit 1 (rc 2/3/6/7) | Open or update network-figure issue | `live-check-network` | `[live-check] a supplier's network figure disagrees` |
| bit 1 (rc 2/3/6/7) | Open or update network-figure issue | `live-check-network-sheet` | `[live-check] a regulator's network sheet is unreadable or disagrees`, when every failure is a sheet row |
| bit 1 (rc 2/3/6/7) | Open or update card-editions issue | `live-check-editions` | `[live-check] a supplier's French and Dutch cards disagree` |
| bit 1 (rc 2/3/6/7) | Open or update figure-jumps issue | `live-check-jumps` | `[live-check] a card's figure moved far from its month before` |

A TotalEnergies variable card's "A titre indicatif" block, which a keyless entry bills as
printed, is held to the card's own formula at the index it names, last month's. That
index is one number for the whole range, so each card's figures, solved through its own formula,
must land within `_INDICATIVE_INDEX_SPREAD` (2,5 EUR/MWh) of the median of the other variable
cards titled for the same month (`_expect_indicatives_at_the_range_index`). In October 2026 every
card solved to within 1,7 of the rest, except the Brussels Electricité Variable card of 1 October,
which printed myComfort's block under its own bases and solved about 5 below, until TotalEnergies
reprinted it. It is an extractor row with no allowance: such a card bills wrong until it is
reprinted, so it files (`test_an_indicative_block_off_the_cards_own_formula_fails`). A card still
on last month's title is held only to the cards of that month: on 2 December 2026 myDrive and
Impact still served November's cards, printed at October's index, beside a range printed at
November's (`test_indicatives_are_held_to_cards_of_the_same_month`).

TotalEnergies' cards are also read in Dutch and compared with the French edition
(`_compare_totalenergies_editions`, `scripts/live_check.py`), into `edition_report.md` and its
own issue. The French card is billed and the Dutch one stands in only when the French one does
not parse, so a Dutch card that does not read, or that parses to different billed figures, is a
fallback that would mislead on the day it is needed. Where each edition was fetched from and the
VAT rate it states are left out of the comparison. A French card that does not parse while the
Dutch one does is reported as the Dutch card standing in: the fetch passes on the Dutch card, so
the extractor check stays green, and on 6 October 2026 the French myEssential address in
Brussels started serving a gas card the afternoon its Dutch one was corrected
(`test_a_dutch_edition_standing_in_is_reported`). A French card that did not arrive, or that
fails along with the Dutch one, fails the fetch and is the extractor check's to report, and a
transient failure on the Dutch one reports nothing. The walk
runs under one `memoise_text_fetches`, so the French card the fetch read is not read twice. It
runs daily, and the issue's fingerprint posts only when the set of disagreeing cards changes,
which is once a month in practice, when TotalEnergies republishes. On 3 October 2026 it reported
five: Electricité Variable in Wallonia charges a 100,00 EUR fee in French and 94,34 in Dutch,
and four Dutch addresses serve another product, a gas card or a formula with a comma.

The tax report carries nine kinds of row: a supplier whose federal block disagrees with the
month's consensus (`_check_federal_tax_consensus`), the month's consensus disagreeing with what
the law bills (the same check), the excise law on Justel or its earlier wording no longer
reading (`_check_excise_law`), a card whose VREG network ceiling disagrees
with the one Fluvius's sheet prints for its year (`_check_vreg_ceiling_consensus`), the same for
the VAT rate (`_check_vat_consensus`), the archive's VAT table no longer reading
(`_check_vat_table`), which leaves installations on the table they held, this year's Fluvius
sheet no longer reading
(`_check_fluvius_sheet`), which the integration would otherwise survive silently by billing each
card's own ceiling, an area sheet's analog kWh rate no longer reading
(`_check_fluvius_analog`), which leaves analog meters on the peak-metered rate, and an
operator's published hours no longer matching the ones the
integration bills by (`_check_dso_schedules`). That last one reads Fluvius's day and night page
and ORES's bi-hourly and Impact pages as text, their tags taken out by the integration's own
`strip_tags`, turns each sentence into the hours it covers and holds
them against what `day_night.is_offpeak` and `pricing.dso_impact_band` return on the next
working day; Brussels is not watched, since sibelga.be answers 403.
All are supplier- or maintainer-side rather than a break here, which is why they share a thread
and fail no pull request. The issue is titled after what failed, as the products one is, so the
triager is not sent looking for a card printing a wrong levy. Every title has its own label: the thread is
found by its label and the title is only read when an issue is opened, so two titles sharing one
posted each problem inside the other's open issue (`test_every_issue_title_files_under_its_own_label`).

A disagreement that has been looked at and decided goes in `_KNOWN_TAX_BLOCKS`
(`scripts/live_check.py`) and is then reported in its own section without filing: the
integration bills both federal levies from the law rather than from the card, so no household is
billed those figures, and an issue a day about a card already read is noise that closing only
makes worse, since the filing script looks for an OPEN issue and opens a new one when it finds
none. Two properties keep the allowance from becoming a mute button. It is keyed on the exact
(supplier, excise, contribution) triple, so a card that moves either figure by a digit files
again, which is how Bolt and Trevion were seen correcting themselves between August and
September. And each entry carries an expiry: 2027-01-01, when the excise steps down
and every card in the country has to be reprinted anyway, and a month later for EBEM's,
EnergyVision's and OCTA+'s January cards, which still print the excise of 2026. It lapses on the month of the cards
compared (`_allowed`), not the day of the run: in the first days of January the December cards
are still the ones served, accepted as fresh and compared, and lapsing on the day filed every
known tax block, network figure, ceiling and VAT gap about cards nobody had changed. A live
card is held in its own month, never one before the oldest a fresh card may be for that day
(`_held_month`), so an old label does not keep an allowance alive
(`test_a_tariff_year_allowance_lapses_with_the_month_of_its_cards`). Each disagreeing supplier gets a row
of its own, judged on its own allowance: two suppliers printing the same stale pair used to share
one row named after the first of them, so an allowance granted to Aspiravi would have silenced
any other card printing its July block.

`_KNOWN_VREG_CEILINGS` is the same mechanism for the same reason, and shipped a day later than
the check it quiets: Bolt prints 0,2035480, the 2023 and 2024 ceiling, where the three other suppliers whose cards the
shared reader matches in that month print 0,3472738 (five cards state the figure in all, but
DATS 24 and Ecopower state it as a table column this reader cannot see), and
`resolve_vreg_network_ceiling` bills the sheet's figure regardless, so the card is worth
reporting and not worth failing a run over daily. Keyed on the exact (supplier, ceiling) pair
and expiring on 1 January, when every card is reprinted: Bolt's of January 2027 still print it, so
its entry now runs to 2028. A card printing the sheet's figure to four decimals agrees with it, as
Frank's 0,3599 for 0,35987 does. A MAJORITY disagreeing is never
allowed: that says the sheet is being misread, so it stays a hard failure naming Fluvius's
sheet rather than the cards.

That verdict needs a fleet to be a majority of, so it is held behind a quorum
(`_VREG_CONSENSUS_QUORUM`, two cards PRINTING the sentence, not two agreeing
with the constant: a fleet-wide move leaves nothing in agreement, so a gate on
the agreeing side cannot open in the one case worth reporting). Only four suppliers print the sentence the
shared reader matches and two of them are missing from some months, so without it a month that
captured one stale card and none of the agreeing ones would report that the fleet had moved to
that card, and point the maintainer at Bolt's figure: about 1,7 times too tight, and worth up to
59,43 EUR a year of under-billing if it were adopted. Below the quorum the per-supplier rows
still file, which is the claim the evidence supports. `_check_federal_tax_consensus` guards the
same way, by refusing to rank a top pair only as large as its runner-up.

A figure `_KNOWN_VREG_CEILINGS` allows is left out of that vote and of the quorum's count: it is a
card error somebody has looked at, not a sign that the regulator moved. Counted, Bolt's figure made
one moved card a majority against one agreeing card whenever a third was unread that month, and the
run asked for the constant to be moved instead of naming the card that had changed. A fleet-wide
move still reports without it, three of three.

The extractor issue body keeps only the failures table and the per-supplier metrics block, dropping
the `## All checks` checklist: the full report outgrew GitHub's 65,536-character issue body limit,
which made `gh issue create` fail and file nothing (`.github/workflows/live_check.yml`). Any body
over 62,000 bytes is cut at a line boundary by `scripts/file_ci_issue.sh`, which every issue goes
through, in case a mass failure inflates the failures table itself or a fleet-wide move the tax,
network, editions or figure-jumps one (`test_a_body_over_the_limit_is_cut`). The full report is
always in the run log.

Every table of a report shows a row's detail as one code span (`_code_span`,
`scripts/live_check.py`), because a detail quotes what a supplier serves: a product id off its
listing, a card finder's address off its pages, an error about its card. Posted as it came, a
crafted Mega listing put a mention, a link, a remote image and an issue reference into the
new-products issue, and a CR in it ended the table row; GitHub renders none of those inside a
code span. The detail loses its backticks, which would close the span, and its CRs and LFs,
which would end the row and, in the printed report, start a line the runner reads as a workflow
command, and its pipes keep their escape (`test_a_detail_is_shown_as_one_code_span`). A
row's label is shown the same way, in the tables and in the `## All checks` list the
new-products, tax, network and editions issues post: a label can carry a card's file name, off
the address a supplier's listing gives, or what the card archive holds, which its walk writes,
so a folder named there could have closed the label's span
(`test_a_label_is_shown_as_one_code_span`). The persistent failures the extractor issue leads
with lose their backticks and CRs before each is put in its span
(`test_a_persistent_failure_is_listed_as_one_code_span`), and the filter that drops a failing
row an earlier attempt passed reads the list and the table's labels the same way, a pipe
included (`test_a_persistent_failure_keeps_its_row_whatever_its_label_holds`).

The issues do not rest on those spans. The reports are written by the check job, the one that
runs the readers on what the suppliers serve, and posted by the `file` job, the one that writes
issues: posted as markdown, a report the check job was made to write could mention, link and
embed as the bot. The `file` job posts each of the six inside a fenced code block of its own
making (`scripts/code_block.sh`, tr and awk on the file and no code of the integration). The
report's control characters go first, since a CR ends a line and one dropped later would join two
runs of backticks, and the fence is one backtick longer than the longest run left, so no line of
the report closes it. A body cut at the 62,000 byte cap has its block closed again
before the note that says so. The tables therefore show as plain text in the issues
(`test_a_report_is_posted_in_a_code_block_it_cannot_close`,
`test_a_report_cut_at_the_limit_stays_in_its_code_block`).

On `pull_request` events the `file` job is skipped; instead a final step of `check` fails the PR
check if any bit other than the catalog-only bit is set (`rc & ~2`), since a new-product signal is
informational, not a regression (`.github/workflows/live_check.yml`). A separate step fails the
run on `rc=8` (harness crash) so a top-level traceback shows red on the Actions tab instead of
ending green (`.github/workflows/live_check.yml`). The retry loop maps a harness that died
before writing its failure list onto that code too: an odd exit used to take the extractor
branch with an empty attempt list and end green as "transient", and an even one broke out as
if the sweep were green and landed on an rc no step matched. `tests/test_live_check_harness.py`
runs the step's own shell out of the workflow file with `python` stubbed to prove it.

### endpoint_probe.yml - Endpoint probe

Manual dispatch only (`.github/workflows/endpoint_probe.yml`), with `urls`, `attempts` and
`timeout` inputs; an empty `urls` probes the suppliers that have timed out in recent live runs. It
runs `scripts/probe_endpoint.py` from a runner and prints the runner's egress address beside the
timings, so the same command run on a workstation answers the question the live-check report cannot:
whether a supplier is slow or the runner is being treated differently (see *Telling a slow supplier
from a blocked runner* above for how to read the two against each other). It reads each body
under one of the integration's caps (`read_capped`), picked from its Content-Type: the text cap,
8 MiB, for a text, JSON or XML type, the most the integration reads a page or an API answer under,
and the card cap, 64 MiB, for anything else. A larger one is a failed attempt
(`test_the_endpoint_probe_refuses_a_body_past_the_card_cap`,
`test_the_endpoint_probe_refuses_an_api_answer_past_the_text_cap`), and a card past the text cap is
read (`test_the_endpoint_probe_reads_a_card_past_the_text_cap`).

Nothing gates on it, and it is deliberately not scheduled. It answers a question someone is asking,
and a supplier being slow today is not a reason to fail a workflow.

It installs what importing the package takes (Home Assistant and the PDF readers, the archive job's
list), because the probe reads `USER_AGENT` through the package so it cannot drift from what the
extractors send, and the package's `__init__` imports Home Assistant. With aiohttp alone it died on
import, and with no pipefail behind `| tee` the run still ended green with an empty summary; the
step now runs under `shell: bash`, which sets pipefail
(`test_the_endpoint_probe_installs_what_it_imports`).

### archive_cards.yml - Archive tariff cards

Runs on the daily `cron: "41 5 * * *"` (before the live check, off the hour for the same reason)
and on manual dispatch (`.github/workflows/archive_cards.yml`). The dispatch takes three inputs: `backfill_months`, passed to the script as `--backfill`, and
the two booleans `reparse` and `rerender`, passed as the flags of the same names. The schedule
runs with a 12-month backfill and neither boolean, inside the usual hour. A dispatch asking for
a backfill or a re-render gets a six-hour job timeout instead, since either is far more work than the daily walk: a
backfill is one archived card per supplier, contract, region and month, a re-render downloads
and renders every kept card. `Size the walk's budget` says which, 60 or 360 minutes, and the
store step takes it as its limit and its replay deadline, 20 minutes short of it. The install line adds `freezegun` for the replay's clock.

The run is seven jobs, so the `BE_ELECTRICITY_CARDS` token that writes `be_price_cards` never
shares a runner with third-party code. The integration, its PDF readers and the OCR package run
in `walk` and `index`, and either could leave a git hook, a git config entry or a `GITHUB_ENV`
line behind for any later step on its runner; withholding the token from the walk's own step
alone, as the workflow once did, left it to every step after. Neither job is given the token, in
its env or as a checkout credential (both check out with `persist-credentials: false`). The three
jobs that hold it, `keep`, `push` and `token`, run only gh, git, jq and the issue script
(`scripts/file_ci_issue.sh`), and take nothing from the other jobs but artifacts, plain files and
never a `.git` directory, and the commit id the walk cloned, which the push holds to the shape
of one before git sees it
(`test_a_token_never_shares_a_job_with_third_party_code`):

| Job | Token | Does |
| --- | --- | --- |
| `walk` | no | clones `be_price_cards` shallow and without credentials under `tmp/cards`, runs `scripts/archive_cards.py --out tmp/cards/electricity`, hands the tree and `tmp/pdfs` over, and the commit it cloned as a job output |
| `keep` | yes | uploads the PDFs to the releases and hands the updated `pdfs.json` over |
| `index` | no | rewrites the sheets with that manifest (`--index-only`), writes the two READMEs, hands the lot over |
| `push` | yes | clones the repository at the commit the walk cloned, lays the handed-over files over it and, when the tree changed, commits them there, rebases the commit onto `main` and pushes, the fetch and the push getting the token from gh's credential helper (`gh auth git-credential`), which reads `GH_TOKEN`, so it is on no command line and in no file (`test_the_cards_token_is_on_no_command_line`) |
| `token` | yes | asks GitHub when the token expires and files the expiry warning below, after the push so a failure here cannot hold the day's rows back |

The OCR issues and the failure issue run in two small jobs after these, `ocr` and `report`.
The `ocr` job holds `github.token` alone and takes the walk's list of cards the OCR could not read,
of the glyphs its library lacks (`ocr-price-cards unlearnt`, run in the walk without a token) and
of the rows the replay could not read again (`archive-cards-unreplayable`) as an artifact, so that
token does not share a runner with the readers and the engine either; the same test holds
`github.token` to the rule the cards token follows. The glyph step has thirty minutes of its
own, since it runs before the uploads that hand the walk over: a card the tool never
returned on held the job to its seven hours and lost a walk that had succeeded. Stopped at its
limit it fails like a crash, which `continue-on-error` lets pass, and the walk is handed over
(`test_the_glyph_check_cannot_hold_the_hand_over`).

The `Keep the cards themselves` step (`.github/workflows/archive_cards.yml`) uploads the
PDFs the script wrote under `tmp/pdfs` to releases of `renaudallard/be_price_cards`, a repository
shared with the gas and water integrations in which this integration owns the `electricity-` namespace: one
release per month of cards (`electricity-YYYY-MM`, the month the card is for, whatever day it
was captured or mirrored on) with each file named by its SHA-256. Where every file landed is
recorded in the archive's `pdfs.json` before the commit step runs. GitHub caps a release at a thousand assets,
which the first backfill hit when every month's cards were filed under the month of the run;
a month's own cards are about two hundred, so the cap is now far away, but the step still looks
at every release of the month that exists, uploads into the last one while it has room and opens
`electricity-YYYY-MM-2` should it ever fill; a file already present in any of them is not
uploaded again, only recorded. Only a folder named `electricity-YYYY-MM` and a file named by
its SHA-256 (64 lowercase hex digits and `.pdf`), the names the walk writes, are uploaded;
anything else in the hand-over is skipped with a line in the log. The job holds the cards token
and takes those names from the walk's artifact, and the month's tag used to be pasted into the
jq program that lists a release's files, which can read the environment: a folder named to close
its quote had the token written into `pdfs.json` once its release existed. The tag now reaches
jq as an `--arg` (`test_only_the_cards_the_walk_names_are_uploaded`,
`test_a_card_a_release_of_its_month_holds_is_recorded_not_uploaded`).

The API answers now and then with an error for a release that exists: on 2 December 2026 it
said "release not found" on the gas archive's seventh upload of a month, and the call, made
once, ended the step. The releases are listed once at the start, the listing of a month's
assets and each upload are tried three times, 10 then 20 seconds apart, and a release whose
`create` fails is taken as there when it then answers a `view`. An upload is sent with
`--clobber`, which replaces what a broken attempt left under the name, the same bytes since the
name is their SHA-256, and only assets whose state is `uploaded` count as held. Listing once
replaced a check per release: "release not found" from one cannot be told from a release that
is not there, so a listing that failed read as a month with no release, its cards were all
uploaded again as new, and asking three times for each month's next release, which normally
does not exist, would cost half a minute a month. A listing that fails three times uploads
nothing and fails the step (`test_a_call_the_api_fails_once_is_tried_again`,
`test_a_release_the_create_call_missed_is_taken_as_there`,
`test_a_listing_that_keeps_failing_fails_the_step`). Retention deletes only
`electricity-` releases; the gas and water integrations' are not this job's. Where each file landed is merged into the manifest once per month
directory rather than once per file: a backfill day uploads a thousand files, and rewriting the
whole manifest for each took longer than some of the uploads. An upload that fails stops the
uploads and fails the step, but only once the month's files that did land are in the manifest,
which is handed over all the same, and the `index` and `push` jobs still run whenever the walk
itself succeeded: skipped, they threw the day's rows and texts away with the runner, and a card
a supplier replaces at a fixed URL was lost for good. The next run offers the PDFs that did not
land again (`test_a_failed_upload_still_records_what_landed`): the current month's through the
live walk, which downloads its cards every day, and a past month's by asking the supplier's
archive for that month once more, since nothing else would download its card again. That second
fetch only hands the bytes the held row names to the upload and leaves the row as it is
(`test_a_backfilled_pdf_whose_upload_failed_is_offered_again`); a supplier without a month
archive, or whose archive serves other bytes than the card the row read, cannot give a past
month's PDF back.

The `Warn before the upload token expires` step asks GitHub for the token's expiry (a fine-grained
token reports it in the `github-authentication-token-expiration` response header) and, from two
weeks before it, files an issue under its own `archive-cards-token` label through
`scripts/file_ci_issue.sh`, fingerprinted on the expiry date so it repeats once a week until the
secret is replaced. A token that reports no expiry, or none at all, files nothing; the failure
issue still covers a token that has already expired. They cannot live in the cards repository's tree: one walk downloads about 100 MB of PDFs
(214 distinct files, measured), so the thirteen months kept would be around 1.3 GB in a repository every clone
of `main` also pulls; and a release on this repository would be offered to HACS users as an update.
The step needs a fine-grained personal access token with contents read and write on the cards
repository in the `BE_ELECTRICITY_CARDS` secret. A release needs a commit to tag, so a repository created
empty is given a first commit by the step itself, once, asked for without a token and pushed through
the same credential helper as the `push` job. Without the secret the `keep` job fails at
its first step (`Check the cards token is set`), and the push, which writes with the same secret,
lands nothing either: the run is filed as a failure, and the next run that has the token fetches
that day's cards again, since the archive holds none of them. Releases older than the retention are deleted on the same cutoff the
script uses for the rows, except one `pdfs.json` still lists, which is a card a kept row still
names (`test_a_release_the_manifest_still_lists_is_not_deleted`). A `pdfs.json` holding a value
that is no path fails the step before a release is deleted: read through a pipe, under `bash -e`
without pipefail, it passed as a shorter list and the releases it still named went
(`test_a_manifest_that_does_not_read_deletes_no_release`).

The archive lives in its own repository on purpose: three years of daily commits would bury
`main`'s history, race the maintainer's own pushes, and land in every HACS download. The push
goes through the `BE_ELECTRICITY_CARDS` token to `be_price_cards`, so nothing here is started
by it and this repository's own token stays read-only. Concurrency is queued rather than cancelled
(`cancel-in-progress: false`): a manual run overlapping the schedule would otherwise push the
same day twice and lose the second push as non-fast-forward. That group only queues runs of this
repository, and the gas and water integrations push their own archives to the same `main`,
usually minutes apart, and the maintainer pushes a hand repair now and then, a misread row
dropped for the backfill to read again. The push used to lay the walk's tree over a fresh clone
of `main`, and that tree, built from a clone taken when the walk started, undid whatever had been
pushed since without a word. The walk now hands over the commit it cloned; the push commits the
walk's tree on that commit, so the commit holds what the walk changed and nothing else, and
rebases it onto `main` as it stands. A commit that changed none of the files the walk changed is
kept: the gas and water trees share one path with this one, the root `README.md`, which the
three jobs write with the same text. A commit that changed one of them, a hand repair of a row
the walk wrote again, stops the rebase and the push, which the failure issue reports, rather
than being undone, and the next run starts from it
(`test_a_hand_repair_pushed_while_the_walk_ran_is_not_undone`); the rebase no longer takes
`-X theirs`, which settled such a conflict in the walk's favour. A rejected push fetches,
rebases and tries again, up to five times, rather than losing everything the run wrote
(`test_the_archive_push_survives_the_water_archives_push`). The step runs under `bash -e`, so a
fetch or a push that fails, a network blip, is left to the next attempt rather than ending the
step.

Mega has blocked the GitHub runner address range before (its listing fetch timed out only from
Actions, from 2026-07-06 on). On such a day the script gives the supplier up after three network
failures in a row (`_GIVE_UP_AFTER`, `scripts/archive_cards.py`) and skips the rest of its
cards, live and backfill alike, because every further card would cost the same three timeouts and
two sleeps and sixty of them would run the job into its timeout with nothing committed; a parse
failure does not count. The first run, on 2026-09-11, stored all 61 Mega cards, so the block is
not permanent; either way Mega has its own archive and the month cache rarely needs the
repository's copy for it.

A failed run files an issue (`File the failure as an issue`, `.github/workflows/archive_cards.yml`):
nobody watches the Actions tab, and a walk that stored nothing, a refused push or an expired upload
token (fine-grained tokens live a year at most) would otherwise end the archive quietly. Only the
jobs that file issues, `ocr`, `token` and `report`, are given `issues: write`. The workflow's own
permissions are read only, so the `github.token` the walk's and the index's runners hold beside
third-party code writes nothing (`test_only_the_jobs_that_file_issues_may_write_them`). The same
`scripts/file_ci_issue.sh` the live check uses, label `archive-cards`: one open issue per problem,
the failed step's name as the fingerprint so the same step failing again within the week adds
nothing and a different one is posted at once, and a body that names the job that failed so the
token case is told from the others. A walk cancelled by its timeout leaves nothing for the jobs
after it, which is what the give-up rule above is for.

### autorelease.yml - Autorelease

Runs only on push to `main` that changes
`custom_components/be_electricity_prices/manifest.json` (`.github/workflows/autorelease.yml`),
with `contents: write`. It gates on the Tests + Validate checks so a manifest bump on a red branch
can never publish: the `verify` job **calls** `test.yml` via `workflow_call`
(`.github/workflows/autorelease.yml`), and separate `hacs`/`hassfest` jobs mirror `validate.yml`.
`verify` used to be a hand-copy of `test.yml` carrying a note that the two must be kept in sync;
calling it removes the chance to forget. `test.yml`'s concurrency group includes `github.workflow`
(the **caller's** name) for that reason — without it the standalone Tests run and the one
autorelease calls would share a group on a push to `main` and `cancel-in-progress` would kill the
release's own gate. The `release` job needs all three
(`.github/workflows/autorelease.yml`), then:

1. Extracts the version from `manifest.json` via `jq` and derives `tag=v<version>`
   (`.github/workflows/autorelease.yml`).
2. Skips if the release is already published with its zip (`gh release view` with the job's
   `PUBLISHED` filter, `.github/workflows/autorelease.yml`), making the workflow idempotent against
   re-pushes. It asks for the release rather than the tag because the tag is pushed first: when
   every `gh release create` attempt below fails, the tag is already on origin, and a re-run that
   tested it skipped the release and ended green with nothing published. And for a published one,
   because `gh release create` makes a draft, uploads and then publishes, and the lookup by tag
   finds a draft too: one left by a create that died at the publish call passed for the release.
   Re-running the failed job now finishes the release (`tests/test_autorelease.py` runs the check
   and release steps out of the workflow against a scratch origin and a fake `gh` that answers
   through the real `jq`).
3. Builds `dist/be_electricity_prices.zip` from the component directory, excluding `*.pyc` and
   `__pycache__` (`.github/workflows/autorelease.yml`), from the tag when it is already on origin:
   `main` may have moved since the run that pushed it, and the release has to carry the tag's code
   (`test_a_rerun_releases_what_was_tagged_not_main`). `hacs.json` names it with `zip_release`,
   so HACS and the Marketplace install this zip rather than the archive of the tag, which the test
   fixtures put over the 100 MiB the Marketplace accepts (#163). A symbolic link anywhere from
   `custom_components` down fails the step first: zip stores what a link points at, a folder's
   files included, so a link to the runner's temp folder, where the checkout keeps the job's
   write token, would ship the token to every installation, and the repository holds no link
   there (`test_the_release_zip_refuses_a_symbolic_link`).
4. Tags, pushes the tag, and runs `gh release create --generate-notes` with the zip attached,
   retrying up to five times with exponential backoff (a past release, v0.5.28, was lost to a 504
   from GitHub's REST API), treating a release an attempt published before it died as success and
   deleting a draft one left behind, the tag kept, before the next (`.github/workflows/autorelease.yml`).

The practical consequence: tagging and publishing a GitHub release is fully automatic once a
manifest version bump lands on `main`. Do not tag or create releases by hand.

### Version-bump policy

The release trigger is a change to `manifest.json`'s `version`, so bumping the manifest is
equivalent to shipping a release. Bump it only when a user sees a runtime change: a parser fix, a
new supplier or contract, a pricing correction, a coordinator behaviour change. Even a new feature
takes a PATCH bump; the maintainer sets the exact number. CI-only, test-only, and
documentation-only changes must not touch the manifest version. When in doubt, do not bump; ask the
maintainer.

## Local dev commands before committing

`scripts/gate.sh` runs all of them in one go and is what to use before a push:

```
scripts/gate.sh                     # the whole suite on both ends, about 13 minutes a run on a Pi alone
scripts/gate.sh tests/test_ebem.py  # one file, for a quick pass
```

It checks a throwaway git worktree of HEAD rather than the working tree. The gate is what protects
a push and takes twenty minutes, so it reads files that are still being edited: two runs were
voided that way on 2026-09-17, one by a test file changing under pytest and one by a commit
shifting the lines an `inspect`-based test reads, and both looked green until the next run
disagreed. Editing while it runs now cannot reach it, and what it verifies is what a push would
publish. The consequence is that uncommitted work is NOT tested: commit first, then gate. The
interpreter, `tmp/actionlint` and the installed plugins come from the real tree, since the
worktree holds tracked files only; without the actionlint binary that one check is skipped and
says so. The gate refuses to start unless pip, reading `requirements-dev.txt` in a dry run that
may look nothing up (`pip install --dry-run --no-index`), finds every requirement met by `.venv`
and nothing to install, and prints what pip found when it does not. A pin moved without the
venv following would otherwise pass here on versions CI no longer runs. pip reads the file
itself because a copy of its reading kept missing cases it handles, a comment running on into
the next line or a line separator other than a newline among them. It runs without the `PIP_`
variables and pip config files of whoever runs the gate, since one naming another interpreter
or turning dependencies off made a refusal pass. `--no-index` keeps it off the package index
only: a URL, VCS or editable line in the file would still be fetched, so the file holds none.

Every check starts at once. pytest spreads over all the cores and the others take one each, so
run one after the other they left three of a Pi's four cores idle for about four minutes; each
mypy pass gets its own cache directory, since two processes writing one cache can corrupt it.
When `GATE_REMOTE` names a host that answers, pytest runs there instead, on the same snapshot
shipped with `git archive`, while the rest runs locally. Measured on 2026-09-26 against one
commit, cold caches, with maci7, an eight-thread Intel MacBook Air, as the remote:

| | Pi 4 | maci7 |
| --- | --- | --- |
| one check after the other | 896 s | 597 s |
| everything at once | 763 s | 547 s |
| pytest on maci7, the rest on the Pi at the same time | about 365 s | |

Unset, everything runs locally. Before the checks start, the integration's own requirements are
brought to the newest the manifest allows, and the suite runs on them and then on their floor,
kept in `tmp/floor` (`~/be_gate/floor` on the remote) and installed again only when the manifest,
`requirements-dev.txt` or the interpreter changes: it is resolved under the constraints of the
Home Assistant in the venv and put ahead of the venv, so one kept past a pin or interpreter move
shadowed the venv with stale packages. The two runs mirror the two matrix jobs of `test.yml`
(`scripts/gate_pytest.sh`). Its third job,
`test-current-ha`, which runs the suite on a current Home Assistant, is left to CI. The remote needs a venv at
`~/be_gate/.venv`, which the gate refreshes with uv whenever `requirements-dev.txt` changes, GNU
`date` first in its `PATH` for the tests of `scripts/file_ci_issue.sh`, and GNU `timeout`. A remote
that cannot be reached, or drops mid-run, costs a local pytest, never a gate result. pytest gets
an hour and a half, more than twice the two runs on a Pi with an empty text cache, under
`timeout` on the host it runs on, so a suite
that hangs is stopped there and fails the gate with a line saying so, rather than holding it for
good. An ssh keepalive notices a remote that went
away without closing the connection, a Mac put to sleep for one, within about 15 s, and on a Mac
the suite runs under `caffeinate -s -i` so the machine does not sleep under it: with the screen off
the Mac only half-wakes for the connection, and `-i` alone let it go back to sleep mid-run.

The individual invocations, derived from `.github/workflows/test.yml`, if you would rather run
one by hand:

```
ruff check .
ruff format .          # workflow uses `ruff format --check .`; run the formatter locally
mypy --strict custom_components/be_electricity_prices
mypy custom_components/ tests/ scripts/
python scripts/doc_ref_check.py
pytest tests/ -q -n auto --dist loadfile
```

Notes:

- The workflow runs `ruff format --check .` (verify only). Run `ruff format .` locally to apply the
  formatting, then commit; a stray unformatted file fails the check step.
- Both mypy passes matter: `--strict` on production code, and the non-strict pass over
  `tests/`/`scripts/` that also type-checks `live_check.py`.
- `doc_ref_check.py` needs no network or fixtures and reports in seconds, so run it after any doc
  edit: it fails on a file or markdown anchor that does not resolve and on a private name
  defined nowhere in the tree. `--verbose` lists the names beside a file that the tree does not
  define, which it only counts otherwise.
- The suite is split across cores BY FILE, so a file's fixtures are built once in one worker
  rather than scattered across several. Measured on a Raspberry Pi 5 over 2087 tests: 21:52
  serial, 13:27 on two workers, 9:58 on four. Each worker pays one Home Assistant import, which
  is why this is not in `addopts`: on a single file that fixed cost dominates and four workers
  take 2,4x as long as none (310 s against 128 s over 101 tests).
- To iterate on a single provider, target its module WITHOUT the split, for example
  `pytest tests/test_bolt.py -q`.
- The full live check is network-bound and can be run locally with
  `python scripts/live_check.py`; it writes `catalog_report.md`, `tax_report.md`,
  `network_report.md`, `edition_report.md`, `jump_report.md`, `drift_report.md` and their fingerprint and
  failure-label files to the repo root and prints the
  extractor report to stdout. It is not part of the pre-commit gate.
- `python scripts/archive_cards.py --out tmp/archive` stores today's cards under `tmp/archive`
  the way the daily workflow stores them in `be_price_cards`. A full walk asks about 250
  cards and takes 21 minutes on a Raspberry Pi, most of it Bolt's and Mega's PDF parses, and
  writes about 7 MB. Not part of the gate either.
- Per the repository conventions, ensure `__pycache__` contents are cleared before committing and
  keep `README.md` and any man page in step with runtime-affecting changes.
