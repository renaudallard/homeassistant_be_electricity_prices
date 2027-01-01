# Glossary

This document covers the Belgian-energy and Home Assistant domain vocabulary a
contributor meets while working on the `be_electricity_prices` integration. Each
entry is defined by how *this codebase* uses the term, with a reference into the
source where it is declared or consumed. References are relative to the
`custom_components/be_electricity_prices/` package unless prefixed with `scripts/`
or `tests/`; provider paths are under `providers/`. No EUR values are invented
here: any number shown is copied from a source comment or test and labelled
illustrative.

Related reading:

- [architecture.md](architecture.md) - module map and end-to-end data flow.
- [pricing-model.md](pricing-model.md) - how these terms combine into the all-in price.
- [provider-framework.md](provider-framework.md) - the extractor protocol and dataclasses many of these terms live in.
- [coordinator.md](coordinator.md) - snapshot, probe, and refresh lifecycle.
- [config-flow.md](config-flow.md) - the config keys (`CONF_*`) users set.

## How the pieces fit

The integration fuses three inputs into one all-in EUR/kWh. The glossary terms
below map onto these three layers plus the taxes:

```
                 SupplierSnapshot (one live tariff card)
                 =========================================
  energy formula      DSO overlay           tax overlay
  (EnergyRates)       (DsoOverlay, per       (TaxOverlay:
   fixed / variable    sub-area: distribution federal excise,
   / dynamic / tou /    + transport +          energy contribution,
   tou_impact)          capacity + prosumer)   regional renewables, VAT)
        |                    |                        |
        +---------- pricing.compute_breakdown --------+
                             |
                    all-in EUR/kWh (+ injection credit)
```

`all_in = (energy + distribution + transport + levies) * (1 + VAT)`
(README.md#what-the-integration-computes). The coordinator selects one `contract` and one `dso` sub-area
per config entry (`providers/base.py`).

## Terms

| Term | Definition (as used here) | Reference |
| --- | --- | --- |
| AIEG | Small Walloon DSO, one of the five Wallonia distribution operators offered in the config flow. The source carries only the key and display label, not a spelled-out name. | `const.py` |
| AIESH | Small Walloon DSO (Association Intercommunale d'Electricite du Sud-Hainaut). | `const.py` |
| ArchivedSnapshotFetcher | Optional per-supplier callable that fetches the published card for a specific `(year, month)` so past consumption bills at that month's real rate; returns `None` when the supplier has no accessible archive (overwrite-in-place or API-only suppliers). | `providers/base.py` |
| all-in price | The single EUR/kWh the integration exposes: energy + distribution + transport + levies, times (1 + VAT). VAT spreads uniformly so the three component sensors sum to `current_price`. | README.md#what-the-integration-computes, README.md#what-the-integration-computes |
| Belpex-RLP-M | Eneco's monthly index for Zon & Wind Flex and Flex One: the RLP-weighted mean of the delivery month's hourly Belpex quotations, the weights being the mean of Synergrid's distinct regional RLP0N curves in local time. Known only at month end and published by Eneco on the next card, for December 2026 in its indexation document; the cards of 2027 are on the plain mean instead; the running month is priced on the weighted mean to date, which is Eneco's own interim rule. `VariableRates.rlp_indexed`, `spot_stats._rlp_month_mean`. | `synergrid.py`, `spot_stats.py` |
| Belpex / eSpot_15 / EPEX / EPEX DA | Names Belgian suppliers print for the wholesale day-ahead spot their dynamic formula multiplies. The integration always sources this curve from ENTSO-E, not the branded feed; the labels are only documentation of what a card references. | `providers/_rates.py`, README.md#what-the-integration-computes |
| bi-hourly meter (`METER_BI`) | Meter with two registers, peak (day) and off-peak (night). Drives the `peak` / `offpeak` energy and distribution columns. | `const.py`, `providers/_rates.py` |
| billing grid (quarter-hourly vs hourly) | The time resolution a contract is billed on. `DynamicRates.quarter_hourly` selects it: hourly by default (Eneco, Energy Knights Agilis Online, Frank, Luminus, Mega, TotalEnergies), native 15-minute for suppliers whose cards multiply the 15-minute spot (Belvus Dynamisch, Cociter, Dots Energy, EBEM, Ecofix, Ecopower Dynamische Burgerstroom, energie.be, Energy Knights Agilior Online, EnergyVision, Engie, OCTA+, Trevion, Wase Wind Vol dynamisch, Vol dynamisch energiedelen and Vast-dynamisch). Bolt and Frank sell one card on both settlements, so the entry chooses and `resolve_settlement_grid` sets the flag. YTD billing stays hourly because HA only retains hourly long-term statistics. | `providers/_rates.py`, `providers/_resolve.py` |
| Brugel | Brussels energy regulator. Sets the OSP annual fee tiers carried on the Sibelga overlay. | `const.py`, `providers/base.py` |
| Brussels (`REGION_BRUSSELS`) | One of the three Belgian regions. Single DSO (Sibelga), Brugel regulator, `brussels_renewables` levy. | `const.py`, `providers/base.py` |
| capacity tariff | Flanders-only network charge: `billed_peak_kw * capacity_eur_per_kw_year`, a day's share of it each day (`/ days in the year`), where `billed_peak_kw` is `mean(max(monthly_peak, VREG_CAPACITY_FLOOR_KW))` over the last 12 months and one monthly peak is the highest quarter-hour offtake of that month (the floor applies per month, before the mean)`. | `const.py`, `providers/base.py`, README.md#highlights |
| card archive | The `electricity/` tree of `be_price_cards`, where `.github/workflows/archive_cards.yml` stores every supplier's card as the extractor parsed it, daily, filed under the month the card names and kept for the running month and the thirty-six before it, a product's newest row whatever its month. `_snapshot_for_month` reads it first for a closed month, then the supplier's own archive for a month it does not hold or holds only as caught live on a month-indexed card, before proxying the current card. | `snapshot_months.py`, `scripts/archive_cards.py`, `const.py` |
| compensation regime (`SOLAR_REGIME_COMPENSATION`) | Walloon "compteur qui tourne a l'envers": injection nets against consumption. Only for installs certified before 2024-01-01, valid until 2030-12-31. Adds the DSO prosumer fee (per kVA) and, for some suppliers, a supplier PV forfait. | `const.py` |
| Contract | A dataclass for one product a supplier sells: `id`, `label`, `kind` (a `TariffKind`), the `regions` it is published in, and `spot_indexed_injection`. | `providers/_rates.py` |
| current_year_cost | Sensor: running bill since Jan 1, computed from HA's recorder per day (fixed/variable) or per hour (TOU/dynamic/spot-monthly), with per-month archived cards and pro-rated annual fees. | README.md#always-created, README.md#always-created |
| projected_year_cost | Sensor, shown as *Rolling year cost*: roughly what a year on this contract costs, priced in one pass at today's tariffs against the entry's own metered volume over the last 365 days. An indication, not a forecast. A month-indexed leg holds the running month's index for the year. No value on a dynamic contract or before the running month has an index, nor for a netted meter whose wired feed-in meter has too little history to net a year against. | README.md, `Always created` table |
| projected_year_consumption | Sensor: kWh the calendar year will have metered by 31 December, from this year's days so far plus last year's same remaining days. `projected_year_injection` is the same for feed-in. | README.md, `Always created` table |
| projected_year_end_cost | Sensor: the calendar year's bill as it will stand on 31 December, the year so far as billed and the rest on last year's same days at today's card. | README.md, `Always created` table |
| rolling_year_consumption | Sensor: kWh the meter recorded over the last 365 days, the volume `projected_year_cost` prices. `rolling_year_injection` is the same for feed-in. | README.md, `Always created` table |
| CWaPE | Walloon energy regulator. Defines the Tarif Impact 3-band hour-of-day schedule and the compensation-regime transition dates. | `const.py`, `providers/base.py` |
| CWaPE bands (pic / medium / eco) | The three hour-of-day bands of Tarif Impact, every day of the week: pic 17:00-22:00 (highest), medium 07:00-11:00 + 22:00-01:00, eco 01:00-07:00 + 11:00-17:00 (lowest). Both the energy side (`ImpactRates`) and the DSO side (`DsoOverlay.distribution_pic/medium/eco`) carry them. | `providers/_rates.py` |
| data management fee | DSO fixed yearly fee for meter data management, `EUR/year`, added to annual fees in the YTD bill. | `providers/base.py` |
| DsoOverlay | Per-sub-area network cost dataclass: distribution (single / peak / offpeak / exclusive_night / impact bands), transport, data-management fee, capacity rate, prosumer rate, Brussels OSP table. | `providers/base.py` |
| DSO (distribution grid operator) | The regulated operator of the local low-voltage grid; its distribution + capacity charges are one of the three fused inputs. Selected per entry as `CONF_DSO`, keyed by a canonical sub-area string. | `const.py` |
| DSO overlay | The `DsoOverlay` for the one sub-area a snapshot's `dsos` dict is keyed by the user's `CONF_DSO`; the coordinator picks it and feeds `compute_breakdown`. | `providers/base.py` |
| DSO tariff mode (`CONF_DSO_TARIFF_MODE`) | DSO-side billing mode orthogonal to the meter type: `simple`, `bi_horaire`, or `impact` (Wallonia only). Falls back automatically when the DSO publishes no Impact rates. | `const.py` |
| dynamic contract (`DynamicRates`, kind `dynamic`) | Energy = `factor * spot + base` per price slot against the ENTSO-E BE day-ahead spot. Requires an ENTSO-E API key, or the keyless day-ahead setting in its place. | `providers/_rates.py`, README.md#highlights |
| dynamic meter (`METER_DYNAMIC`) | Smart-meter mode where consumption is priced against the live spot / hour-of-day; dynamic and TOU contracts lock the meter picker to this. | `const.py`, README.md#configuration |
| energy contribution | Federal levy (cotisation energie), EUR/kWh, part of the tax overlay. | `providers/base.py` |
| energy fund | Flemish Energiefonds, billed as EUR/month (not per kWh); 0 outside Flanders and 0 for domiciled Flemish customers. A Flemish residential entry nobody is domiciled at (`CONF_DOMICILED` off) bills the non-residential rate of each year, read off vlaanderen.be. | `providers/base.py`, `energy_fund.py`, README.md#always-created |
| ENTSO-E day-ahead spot | The Belgian day-ahead wholesale price from the ENTSO-E Transparency Platform, the `spot` term in every dynamic and spot-indexed-injection formula. Fetched from `ENTSOE_BASE_URL` for BE domain `ENTSOE_BE_DOMAIN`. | `const.py` |
| EnergyRates | Union of the six energy-formula dataclasses a snapshot can carry: `FixedRates | VariableRates | DynamicRates | TimeOfUseRates | ImpactRates | SpotMonthlyRates`. | `providers/_rates.py` |
| exclusive-night circuit (`METER_EXCLUSIVE_NIGHT`) | A separate meter that only registers during DSO off-peak hours (electric water heater, night-storage heater), billed at the supplier's `exclusive_night` rate. Configured as a second config entry. | `const.py` |
| ExtractorError | Raised when a supplier source cannot be fetched or parsed; surfaces the `extractor_failed` repair issue. | `providers/base.py` |
| federal excise | Federal excise duty (accijns / droit d'accise), EUR/kWh, in the tax overlay. | `providers/base.py` |
| fetch_for_month | The `ArchivedSnapshotFetcher` slot on a `SupplierExtractor`; enables time-correct historical billing. `None` means the coordinator uses the current snapshot as a proxy. | `providers/base.py` |
| fixed contract (`FixedRates`, kind `fixed`) | Constant EUR/kWh, optionally bi-hourly (`peak`/`offpeak`) and with an `exclusive_night` rate and a `yearly_fixed_fee`. | `providers/_rates.py` |
| Flanders (`REGION_FLANDERS`) | One of the three regions. Eight Fluvius sub-areas, VREG regulator, the capacity tariff, `flanders_renewables` levy, Energiefonds. | `const.py`, `providers/base.py` |
| Fluvius | The single Flemish DSO, but with eight sub-areas that have materially different distribution rates; each is a distinct canonical DSO key. | `const.py` |
| Fluvius sub-areas (8) | Antwerpen, Halle-Vilvoorde, Imewo, Intergem (Midden-Vlaanderen), Iveka (Kempen), Limburg, West, Zenne-Dijle. Stored verbatim in `CONF_DSO`, so the keys are stable forever. | `const.py` |
| injection (feed-in) | Solar energy fed back to the grid; compensated via `InjectionRates`. Residential injection is exempt from VAT, so its values are NEVER VAT-inclusive regardless of the consumption snapshot's `vat_rate`; professional cards print it excluding VAT and it is credited as printed, `vat_applies` recording that they tax it. | `providers/_resolve.py` |
| InjectionRates | Injection compensation dataclass: a monthly `current` indicative and/or the hourly `factor * spot + base` formula, plus optional per-TOU-slot triplet, itself carrying a month coefficient pair per slot when the card indexes each slot monthly. Values may go negative at low spot. | `providers/_rates.py` |
| injection regime (`SOLAR_REGIME_INJECTION`) | Post-2024 Walloon installs and Flemish smart meters: each injected kWh is credited at the supplier's own injection price. Creates the `injection_price` sensor. | `const.py`, README.md#configuration |
| ImpactRates | Wallonia Tarif Impact energy dataclass, three rates on the CWaPE `pic`/`medium`/`eco` bands (no weekend exception). Requires an SMR3 meter and DSO Impact opt-in. | `providers/_rates.py` |
| meter types | The four `CONF_METER` values: `mono`, `bi`, `dynamic`, `exclusive_night`. | `const.py` |
| mono meter (`METER_MONO`) | Single-register meter, one rate around the clock (`single`). | `const.py`, `providers/_rates.py` |
| MTU (Market Time Unit) | The ENTSO-E settlement interval. Belgium moved to a 15-minute MTU at the SDAC 15-min go-live (2025-10-01), which is why the spot curve is now published at quarter-hour granularity. | `const.py` |
| ORES | The largest Walloon DSO, covering most of the region. | `const.py` |
| OSP tiers (Brussels) | Brugel Obligations de Service Public annual fee, keyed by connection-power tier (`le1_44` through `gt56`, every band the card prints). Only the Sibelga overlay carries the table; `CONF_CONNECTION_KVA_TIER` selects the billed value, and the same answer picks the power term band beside it. | `const.py`, `providers/base.py` |
| probe (`SnapshotProbe`) | A cheap freshness check (HEAD, ETag, Last-Modified, or resolved PDF URL) run hourly; an unchanged return means the snapshot is still valid, so the full fetch is skipped. `None` means no probe and the time-based TTL takes over. | `providers/base.py`, README.md#supported-providers |
| prosumer / prosumer fee | Compensation-regime solar cost in EUR per kVA of inverter capacity per year. The DSO publishes `prosumer_eur_per_kva_year` (Wallonia only, until 2030); some suppliers add `supplier_prosumer_eur_per_kva_year` on top (already TVAC). | `providers/base.py` |
| quarter-hourly (`quarter_hourly=True`) | See billing grid. Keeps ENTSO-E's native 15-minute slots for the live table, next-slot sensor, and cheapest-window service. | `providers/_rates.py` |
| region | One of Flanders / Wallonia / Brussels (`REGIONS`). Determines DSO choices, regulator, and which regional renewables levy applies. | `const.py` |
| region connection fee | Regional per-kWh connection levy in the tax overlay (`region_connection_fee`). | `providers/base.py` |
| regional renewables | Region-specific green-energy / cogen surcharges: `flanders_renewables`, `wallonia_renewables`, `brussels_renewables` (EUR/kWh). The pricing engine picks the one matching the entry's region; extractors leave the others at 0. A card whose energy row carries the cost (Luminus from November 2026) bills 0 for its own region too and sets `renewables_in_energy`; a contract signed on an earlier Luminus card still bills the cost beside its rate (`cohort_green.py`). | `providers/base.py` |
| RESA | Walloon DSO for the Liege area. | `const.py` |
| REW (Régie de Wavre) | Small Walloon municipal DSO. | `const.py` |
| SDAC 15-minute go-live | The Single Day-Ahead Coupling switch to a 15-minute MTU on 2025-10-01, after which ENTSO-E publishes the BE curve at 15-minute resolution. | `const.py` |
| Sibelga | The single Brussels DSO; its overlay uniquely carries the Brugel OSP tier table. | `const.py` |
| SMR3 | Smart Meter Rollout phase 3, the Belgian digital smart meter. Required for TOU, dynamic, and Tarif Impact billing; Flemish digital meters are SMR3 from install (no compensation-regime prosumer fee there). | `providers/base.py`, `const.py` |
| snapshot (`SupplierSnapshot`) | Everything extracted from one supplier tariff card for one `(supplier, contract)`: energy formula, per-DSO overlays, tax overlay, optional injection, source URL, and `valid_until`. | `providers/base.py` |
| SnapshotFetcher | The required per-supplier callable that fetches and returns a `SupplierSnapshot` from a live source. | `providers/base.py` |
| solar_kva / kVA | Solar inverter apparent-power capacity in kVA (`CONF_SOLAR_KVA`); 0 means no panels. Multiplies the prosumer fee. Also the unit of the Brussels connection-power tier. | `const.py` |
| SOLAR_REGIME_* | The three solar regimes: `none`, `compensation`, `injection` (`CONF_SOLAR_REGIME`). | `const.py` |
| source_url / publication_label | Snapshot provenance: the card URL, kept in the snapshot cache and the card archive rows, and its human publication month, surfaced in diagnostics and the `snapshot_publication` attribute. | `providers/base.py` |
| spot_indexed_injection | Contract flag: True when a non-dynamic product's feed-in is index-linked while its energy leg fetches no spots, so pricing the injection needs an ENTSO-E key or the keyless setting even though the energy is fixed, variable or three-band. Covers both a per-hour `factor * spot + base` formula (Cociter Tarif Variable) and a delivery-month mean (most of the static range). | `providers/_rates.py` |
| SpotMonthlyRates | Energy shape billing a flat rate for the whole month: `factor * monthly_mean(spot) + base`. Used by energie.be Variabel, Energy Knights Essentia Online and Essentia Online Green, Frank Energie's Variabel tiers, Trevion Groene Stroom Flex / LifePowr / FlexiO Max, EnergyVision 1.800 kWh vast / vaste injectieprijs 3 jaar / Laadpunt / Goedkope groene stroom / Groene stroom / the withdrawn Goedkope stroom (all Belpex_RLP), and by the expert custom monthly-average mode; the coordinator threads the delivery month's mean spot through the same `spot_eur_per_kwh` parameter `DynamicRates` uses. Needs an ENTSO-E key or the keyless setting, like a dynamic contract. Also carries per-meter, per-TOU-slot or per-Impact-band coefficient pairs when a month-indexed variable, TOU or Impact card is re-priced through it. | `providers/_rates.py` |
| SPP (Synergrid solar production profile) | The national 15-minute solar production profile Synergrid publishes for PV settlement. SPP-indexed injection contracts weight the day-ahead price by it. The ex-ante profile (a free `.xlsx`) is fetched whenever an entry's injection is SPP-weighted: a card that INDEXES on Belpex_SPP asks for it with no user opt-in (energie.be Variabel, Energy Knights Essentia Online, Trevion Groene Stroom Flex / LifePowr / FlexiO Max, EnergyVision 1.800 kWh vast / Laadpunt / Groene stroom / Goedkope stroom), and the expert custom monthly contract can opt in by hand. `synergrid.py` streams and parses it, `_spp_weighted_month_mean` (`spot_stats.py`) applies it. What a missing profile falls back to differs: the opt-in degrades to the plain monthly mean, an SPP-indexed card must not and keeps its printed indicative. | `synergrid.py`, `coordinator_profiles.py` |
| supplier: custom (`SUPPLIER_CUSTOM`) | The expert escape-hatch supplier for products with no public card: the user types the commodity formula and all regulated DSO + tax values, and the coordinator builds the snapshot from the config entry (no fetch). Three modes: dynamic, monthly-average, fixed. | `const.py`, `providers/custom.py` |
| SupplierExtractor | The registry entry a provider module exposes as top-level `EXTRACTOR`: id, label, contracts, `fetch`, optional `probe` and `fetch_for_month`. | `providers/base.py` |
| Tarif Impact (kind `tou_impact`) | Wallonia CWaPE 3-band time-of-use tariff (pic/medium/eco), opt-in for SMR3 customers. Distinct from plain TOU because the schedule is the CWaPE one with no weekend exception, and the DSO Impact tariff gates eligibility. | `providers/_rates.py`, `const.py` |
| TariffKind | The `Literal` of the six contract kinds: `fixed`, `variable`, `dynamic`, `tou`, `tou_impact`, `spot_monthly`. | `providers/_rates.py` |
| TaxOverlay | Federal + regional levy dataclass: excise (a single rate, or `federal_excise_bands` on a card that prints a degressive schedule), energy contribution, three regional renewables, connection fee, energy fund (per month), `vat_rate`, and `published_vat_rate`. | `providers/base.py` |
| card_vat_rate / assumed_vat_rate | `TaxOverlay` fields: the VAT rate a card states for its own customers, and the rate a parser grossed a formula by where the card states none (or, on a card priced excluding VAT, set its `vat_rate` to). `resolve_vat_rate` moves an assumed one onto the delivery month's rate (`vat_rates.py`). | `providers/base.py`, `providers/_resolve.py` |
| apply_vat / CONF_INCLUDE_VAT | Resolves an ex-VAT snapshot for one config entry: bakes the fixed and annual fees by the chosen factor and sets the per-kWh `vat_rate` with it. The Flemish energy fund is excluded: it is levied VAT-free and is billed exactly as the card prints it. Identity on a VAT-inclusive card. Called per entry (never before the cross-entry shared cache) so a VAT-deductible business and a private customer can share a tuple. It zeroes `vat_rate` on an ex-VAT resolve, so it copies the card's own rate into `published_vat_rate` first: that is the only surviving record of the basis a typed yearly fee was entered at, and the cohort leg reads it as `published_vat_rate or vat_rate` on all three of its call paths. | `providers/_resolve.py`, `cohort.py` |
| federal_excise_bands / CONF_ANNUAL_CONSUMPTION_KWH | Degressive excise schedule `((upper_kwh, eur_per_kwh), ...)` printed by cards that band the special excise by annual consumption. `resolve_excise_band` blends the schedule over the entry's annual volume into `federal_excise`, since the cards bill it per tranche; the last rate extends past the last band, and it is identity when the card prints one rate. | `providers/_resolve.py` |
| TimeOfUseRates (kind `tou`) | Three-slot hour-of-day energy contract (peak / transition / offpeak) with a product-dependent `weekend_rule`. Requires an SMR3 meter. | `providers/_rates.py` |
| TOU slots (peak / transition / offpeak) | The weekday TOU schedule shared across products: peak 07:00-11:00 + 17:00-22:00, transition 11:00-17:00 + 22:00-01:00, offpeak 01:00-07:00. | `providers/_rates.py` |
| transport | High-voltage transmission (TSO) charge in EUR/kWh on the DSO overlay, part of the network component. | `providers/base.py` |
| TSO (transmission system operator) | Elia, the operator of the Belgian high-voltage grid whose transmission charge is the `transport` term. Distinct from the DSO (local distribution). | `providers/base.py`, README.md#what-the-integration-computes |
| TTL | Time-based cache expiry (24 h) used for suppliers with no usable probe (energie.be, Engie, Luminus, Dots Energy, the social tariff) and for products whose probe has no key to give (Mega's professional cards, EnergyVision's Brussels cards); DATS 24's withdrawn product reads its last card once, on a probe key that never changes. | README.md#how-often-the-integration-polls, `providers/base.py` |
| TVAC / VAT convention (`vat_rate`) | TVAC = "TVA comprise" (VAT included). `vat_rate = 0.0` means the snapshot's prices are ALREADY VAT-inclusive (the convention for cards that print TVAC, e.g. Cociter, Eneco); a snapshot shipping ex-VAT numbers sets the rate explicitly (e.g. Ecopower cards are HTVA so `0.06`). Per-kWh values are then grossed in `_finalize_breakdown`, and the fixed/annual fees, which no pricing path grosses, are baked by `apply_vat`. | `pricing.py`, `providers/_resolve.py`, README.md#supported-providers |
| variable contract (`VariableRates`, kind `variable`) | Monthly-reindexed EUR/kWh: `current` effective rate, optional `peak`/`offpeak`/`exclusive_night`, a `formula` string, and `yearly_fixed_fee`. | `providers/_rates.py` |
| VREG | Flemish energy regulator. Set the capacity tariff and its regulated monthly-peak floor. | `const.py` |
| VREG_CAPACITY_FLOOR_KW | Regulated minimum (2.5 kW) the capacity tariff bills against. Fluvius's methodology applies it to each monthly peak before the twelve-month mean (`Rekenkundig gemiddelde van de Max (Maandpiek (m), 2.5)`), which is why the mean itself needs no clamp. Set by VREG at the January 2023 capacity-tariff introduction. | `const.py` |
| Wallonia (`REGION_WALLONIA`) | One of the three regions. Five DSOs, CWaPE regulator, Tarif Impact, the compensation-regime prosumer fee, `wallonia_renewables` levy. | `const.py` |
| weekend rule (`WeekendRule`) | Per-TOU-product weekend override: `weekend_offpeak` (the generic CWaPE default, whole weekend and public holidays off-peak), `weekend_no_peak` (Engie Empower Flextime, no peak slot on weekends), `smartflex_seasonal` (Luminus SmartFlex, seasonal bands every day with no weekend exception), `daily_bands` (TotalEnergies myComfort Smart, the CWaPE bands every day). | `providers/_rates.py` |
| yearly_fixed_fee | Supplier flat annual subscription (EUR/year) on every energy dataclass; a separate `yearly_fixed_fee_exclusive_night` applies on an exclusive-night entry when the card prints one. | `providers/_rates.py` |

## Notes and gotchas

- Canonical DSO keys are frozen: they are stored verbatim in every user's
  `CONF_DSO` and are keys of `SupplierSnapshot.dsos`, so renaming one silently
  breaks existing entries (`const.py`). Per-provider extractors map their PDF
  labels onto these keys, never the reverse.
- `vat_rate = 0.0` does not mean "no VAT": it means the prices are already
  VAT-inclusive. Injection is a separate case: residential injection is
  VAT-exempt whatever `vat_rate` says, and a professional card's is credited
  as printed, excluding VAT (`apply_vat`, `providers/_resolve.py`).
- The `exclusive_night` distribution rate falls back to `distribution_offpeak`
  when an extractor has not mapped the column yet (`providers/base.py`); the
  supplier `exclusive_night` energy rate falls back to `single` / `current`
  (`providers/_rates.py`).
- `quarter_hourly` affects the live/next-slot/cheapest-window paths only; YTD
  billing is always hourly because HA retains only hourly long-term statistics
  (`providers/_rates.py`).
- Compensation-regime prosumer costs come from two independent sources that add
  together: the DSO rate (`DsoOverlay.prosumer_eur_per_kva_year`) and the
  optional supplier forfait (`SupplierSnapshot.supplier_prosumer_eur_per_kva_year`,
  already TVAC).
