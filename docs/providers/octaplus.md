# Provider: octaplus

This document describes the OCTA+ tariff-card extractor
(`providers/octaplus.py`), the source of truth for turning an OCTA+ residential
electricity card into a `SupplierSnapshot`. It is written for a maintainer who
must repair the extractor after OCTA+ changes its PDF layout. It is grounded in
`providers/octaplus.py` and its fixture-driven tests `tests/test_octaplus.py` and
`tests/test_octaplus_2027.py`
(the test pins the expected parse output against real April 2026 cards, so it is
the ground truth for what a correct parse produces).

Related reading:

- [../provider-framework.md](../provider-framework.md): the `SupplierExtractor`
  protocol, the dataclasses (`FixedRates`, `VariableRates`, `DynamicRates`,
  `ImpactRates`, `InjectionRates`, `DsoOverlay`, `TaxOverlay`,
  `SupplierSnapshot`), the probe / fetch / fetch_for_month contracts, and the
  shared PDF helpers in `_pdf.py`.
- [../pricing-model.md](../pricing-model.md): how the snapshot feeds
  `compute_breakdown`, how the injection shape is priced, and how the
  supplier-side PV forfait is billed on top of the DSO prosumer column.

## Overview

OCTA+ (extractor `id="octaplus"`, label `"OCTA+"`, `octaplus.py`) sells
residential electricity only in Wallonia and Flanders. Brussels is rejected: the
Brussels offers on OCTA+'s site are professional-only, so `_OCTAPLUS_REGIONS`
(`octaplus.py`) is `frozenset({REGION_FLANDERS, REGION_WALLONIA})` and
`EXTRACTOR.regions()` (the union over contracts, `base.py`) is those two
regions. `fetch` raises `ExtractorError("... not available in region ...")` for
any other region (`octaplus.py`, exercised by
`test_brussels_region_rejected`).

OCTA+ publishes one PDF per (product, region) at a stable, predictable URL
(`octaplus.py, 87, 136-137`):

```
https://files.octaplus.be/tariffs/E_OCTA_<SLUG>_RE_<VL|WL>_FR.pdf
```

`<SLUG>` is the product slug (see the contracts table), and `<VL|WL>` is the
region code (`_REGION_TO_CODE`, `octaplus.py`): `VL` for Flanders, `WL`
for Wallonia. The live card overwrites in place under the same filename
(`octaplus.py`); past months come from the site's archive endpoints (see
[`fetch_for_month`](#fetch_for_month)). A human-facing listing page at
`_LISTING_URL` (`octaplus.py`) links every card and is used only by
`discover` for CI drift detection, not by `fetch`.

## Contracts

Nineteen products are declared in `_CONTRACTS` (`_octaplus_contracts.py`). The
`_ContractDef` `slug` field is the URL token; `regions=None` means "every region
OCTA+ serves" (both), overridden only for the Impact variants.

| contract id | label | TariffKind | slug | regions | notes |
| --- | --- | --- | --- | --- | --- |
| `octaplus_fixed` | OCTA+ Fixed | `fixed` | `FIXED` | FL + WL | Standard fixed card. Bi-hourly + exclusive-night rates. |
| `octaplus_fixed_impact` | OCTA+ Fixed Impact | `tou_impact` | `FIXED` | WL only | Impact comptage (SMR3). Reuses the same `FIXED` PDF but prices the three CWaPE bands. Wallonia-only. |
| `octaplus_ecofixed` | OCTA+ Eco Fixed | `fixed` | `ECOFIXED` | FL + WL | Green fixed variant. |
| `octaplus_smartvariable` | OCTA+ Smart Variable | `variable` | `SMARTVARIABLE` | FL + WL | Monthly-indexed variable. |
| `octaplus_flux` | OCTA+ Flux | `variable` | `FLUX` | FL + WL | Variable variant. |
| `octaplus_ecoflux` | OCTA+ Eco Flux | `variable` | `ECOFLUX` | FL + WL | Green variable variant. |
| `octaplus_dynamic` | OCTA+ Dynamic | `dynamic` | `DYNAMIC` | FL + WL | `Epex 15'` spot formula, quarter-hourly. |
| `octaplus_ecodynamic` | OCTA+ Eco Dynamic | `dynamic` | `ECODYNAMIC` | FL + WL | Green dynamic variant. |
| `octaplus_boostfix` | OCTA+ Boost Fix | `fixed` | `BOOSTFIX` | FL + WL | Fixed card of the October 2026 range. |
| `octaplus_boostfix_impact` | OCTA+ Boost Fix Impact | `tou_impact` | `BOOSTFIX` | WL only | Impact comptage on the `BOOSTFIX` card. |
| `octaplus_ecoboostfix` | OCTA+ Eco Boost Fix | `fixed` | `ECOBOOSTFIX` | FL + WL | Green fixed variant of the October 2026 range. |
| `octaplus_ecoboostfix_impact` | OCTA+ Eco Boost Fix Impact | `tou_impact` | `ECOBOOSTFIX` | WL only | Impact comptage on the `ECOBOOSTFIX` card. |
| `octaplus_boostflex` | OCTA+ Boost Flex | `variable` | `BOOSTFLEX` | FL + WL | Monthly-indexed variable of the October 2026 range. |
| `octaplus_ecoboostflex` | OCTA+ Eco Boost Flex | `variable` | `ECOBOOSTFLEX` | FL + WL | Green variable variant of the October 2026 range. |
| `octaplus_basiconline` | OCTA+ Basic Online | `variable` | `BASICONLINE` | FL + WL | Online-only variable, 40 EUR standing charge on the October 2026 card. |
| `octaplus_boostfixplus` | OCTA+ Boost Fix Plus | `fixed` | `BOOSTFIXPLUS` | FL + WL | Green fixed card of January 2027, 150 EUR standing charge. |
| `octaplus_boostfixplus_impact` | OCTA+ Boost Fix Plus Impact | `tou_impact` | `BOOSTFIXPLUS` | WL only | Impact comptage on the `BOOSTFIXPLUS` card. |
| `octaplus_boostflexplus` | OCTA+ Boost Flex Plus | `variable` | `BOOSTFLEXPLUS` | FL + WL | Green variable card of January 2027, 150 EUR standing charge. |
| `octaplus_dynamicplus` | OCTA+ Dynamic Plus | `dynamic` | `DYNAMICPLUS` | FL + WL | Green dynamic card of January 2027, 150 EUR standing charge. |

Notes:

- Fixed, Fixed Impact, Eco Fixed, Flux and Eco Flux carry `withdrawn=date(2026, 10, 1)`
  (`_RANGE_REPLACED`). OCTA+ replaced them with the Boost range on its October 2026
  cards: the tarifs page and the October archive listing name none of them, while their
  fixed URLs still answer with the cards of 31 August, which `probe` sees as unchanged.
  They stay registered so an entry on one keeps pricing on that last card and is told
  so by the `contract_withdrawn` Repairs card; new setups still list them, marked †,
  for a household under contract on one, and both compare pages no longer offer them. Their past months still come from the archive endpoint.
- Eco Boost Fix, Eco Boost Fix Impact, Eco Boost Flex and Eco Dynamic carry
  `withdrawn=date(2027, 1, 1)` (`_ECO_REPLACED`) for the same reason: neither the tarifs page
  nor the January 2027 archive listing names them, and their files still answer with
  December's cards. The Plus products are the green ones sold since, "100% vert" on the card
  and at the Eco cards' 150 EUR a year. They are registered
  as products of their own, as the Boost range was, so a contract signed on an Eco card keeps
  pricing on the last of those.
- A Smart Variable Plus card answers at `E_OCTA_SMARTVARIABLEPLUS` and is in the January
  archive listing, but the tarifs page does not offer the product, so it is not registered.
  If the page links it one day, `discover` reports it.
- The page links Basic Online's card as `E_OCTA_BASIC` since January 2027, which answers 404.
  The card headed "BASIC ONLINE" is still up at `E_OCTA_BASICONLINE`, and `discover` reads the
  one as the other (`_LISTED_AS`). The archive listings of December 2026 and January 2027 leave
  that card out, so those months come from the card archive.
- Smart Variable, Flux, Eco Flux, Boost Flex, Boost Flex Plus, Eco Boost Flex and Basic Online carry
  `month_indexed_energy`, the registry twin
  of the parsed `month_indexed`, which offers the optional ENTSO-E key on every solar
  regime.
- The four Impact contracts are the only region-limited products. Each sets
  `regions=frozenset({REGION_WALLONIA})` (`octaplus.py`) because
  Impact comptage is a Walloon CWaPE concept and the Flanders fixed cards
  carry no Impact block. `test_octaplus_is_registered` pins this: nineteen
  contract ids, and `impact.regions == frozenset({"wallonia"})` for each.
  The variable cards price Impact in Wallonia too, without a contract of
  their own: the same product is billed on the three bands when the entry is
  on the Impact configuration (see the variable section below).
- The dynamic products set `quarter_hourly=True` on every card from 2026
  (`octaplus.py`), because OCTA+ indexes on the 15-minute EPEX spot (`Epex 15'`);
  a card from before 2026 names `Belpex Hourly` and sets `False`. Billing thus
  uses the native 15-minute grid, like Engie / Cociter / EBEM / Ecofix; without
  it the live price table would aggregate to hourly and the current / next-slot
  sensors and the cheapest-window service would lose the quarter-hour
  resolution. YTD billing stays hourly regardless (HA keeps only hourly
  long-term statistics). See `DynamicRates` docs in `_rates.py`.
- 13 of the 19 products carry `spot_indexed_injection=True`. The flag does not
  mean a per-hour index, which is what this said: it means the injection needs
  spots the ENERGY leg never fetches, and a monthly Epex SPP index needs them
  just as much as an hourly one. The three dynamic products leave it False,
  their energy formula collecting the key already, and so do the other three Plus
  products (`_NO_FEED_IN_CONTRACTS`), whose cards have never printed a feed-in price.

## Fetch strategy

### `fetch` (`octaplus.py`)

1. Validate `contract_id` against `_CONTRACTS_BY_ID`, raise
   `ExtractorError("unknown OCTA+ contract ...")` on miss
   (`test_unknown_contract_raises`).
2. Validate `region` is `VL`/`WL`, raise `not available in region` otherwise.
3. Build the URL via `_document_url` (`octaplus.py`).
4. Read the card with `fetch_pdf_text` (pypdf). A card whose prices hold the green
   cost (`includes_green_cost`), as every one since January 2027, is parsed from that.
   Any other is read again with `fetch_pdf_text_aligned(session, url,
   x_join_threshold=1.0)`, off the same download: the files of products no longer
   sold keep their last card. Both go to `parse_snapshot`.

The aligned text of a January 2027 card mixes the two columns of its small print, so
a formula reads *"Epex M * 1,110 + 3,7060 ; bihoraire l'élaboration de la carte"*.
pypdf gives one column after the other and every row whole, but for 6.21.2, the oldest
version the manifest takes, which prints each cell of the network tables on its own line
(`whole_rows`, `_octaplus_overlays.py`).

The `x_join_threshold=1.0` is load-bearing. OCTA+'s tax block renders each glyph
as its own pdfplumber word with sub-point gaps (`"5 ,0 3 2 9 0 ,2 0 4 2"`); a
1.0pt merge threshold reassembles them into `"5,0329 0,2042"` while keeping real
inter-word spacing intact (`octaplus.py`,
`extract_pdf_text_aligned` at `_pdf.py`, exercised by
`test_federal_taxes_use_first_tier`). The aligned extractor also exists because
pdfplumber's default text extractor returns OCTA+'s DSO block in column-major
order (one number per line); bucketing words by y coordinate reassembles each
visual row into a single line like `AIEG 10,87 12,05 ...`
(`octaplus.py`).

### `probe` (`octaplus.py`)

The freshness key is `head_freshness_key(session, url)` (`_pdf.py`),
which HEADs the per-(contract, region) PDF and returns its `Last-Modified` (or
`ETag`) header. This works because OCTA+ overwrites cards in place under stable
filenames, so the file's modification time is the correct freshness signal. The
probe returns `None` (falling the coordinator back to its time-based TTL) when
the contract or region is unknown, or when the HEAD fails or carries none of the
preferred headers.

### `fetch_for_month`

The live cards overwrite in place, but the site's "archive fiches tarifaires"
page is a Next.js page backed by two endpoints on `srv.octaplus.be/websiterest`,
which `fetch_for_month` reads:

- `getTarifArchive?Lang=FR&Region=<VL|WL>&AnneeMois=YYYYMM&Nrj=E&Canal=website&TypeContrat=RE`
  answers `{"Response": [{NomProduitNL, NomProduitFR, NomPdf}, ...]}`, one row per
  card the month had for that region and segment. `NomPdf` spells the same card
  the live URL does, spacing and plus sign aside (`2026-06 E OCTA+DYNAMIC RE VL
  FR.pdf` against `E_OCTA_DYNAMIC_RE_VL_FR.pdf`), so `_archive_name_key` folds
  both and `_resolve_archive_name` picks the row. A month whose list lacks the
  product answers `None` without a second request. The March 2026 lists misspell
  the fixed cards `2026-03 E OCTA+FIXEDD RE VL FR.pdf` and `...ECOFIXEDD...`, in
  both regions, so a name that differs from the wanted one only by a doubled
  letter is taken when it is the only such name (`_archive_name_loose`). Across
  all sixteen archived lists that reaches exactly those five cells, Fixed, Eco
  Fixed and Fixed Impact, which were otherwise billed on today's card.
- `getTariffSheet?Canal=website&RequestedPDF=<NomPdf>` answers
  `{"Response": {"Ok": "True", "TariffSheet": "data:application/pdf;base64,..."}}`,
  which `_fetch_archive_pdf` unwraps and magic-checks. The text is extracted with
  the same word-coordinate alignment `fetch` uses, in a worker thread, and for a month
  from January 2027 on with pypdf first, as `fetch` does. A Walloon
  card whose aligned text reads no network row is rendered a second time by
  pypdf (`extract_pdf_text`), and its table is read from that (see Wallonia
  below).

Measured on 11 September 2026, the June 2026 Dynamic Flanders card parsed whole
(label `06/2026`, validity date 30 June 2026, all eight DSO rows). The dynamic
cards' validity date is the authoritative tier of `archive_validity_check`; the
fixed cards print none and fall back to the `MM/YYYY` month in their title.

This is what makes a contract start date work on an OCTA+ entry: until it was
wired the signing-cohort splice had no card to read, so the entry stayed on the
current card whatever date was set, and every past month of the year-to-date was
billed on today's card as a proxy. The docs used to say there was no accessible
archive; the archive page had one all along.

### `discover` (`octaplus.py`)

CI-only. It GETs `_LISTING_URL` and regex-scrapes every
`E_OCTA_<SLUG>_RE_(VL|WL)_FR.pdf` link, returning the set of slugs.
`live_check` diffs this against the slugs of the products still sold
(`_CATALOG_BASELINES`, `scripts/live_check.py`) to catch OCTA+ adding, renaming, or
retiring a product. A withdrawn one is left out, so its slug coming back reads as new.
It swallows `ExtractorError` and returns an empty set on fetch failure.

## Parsing

`parse_snapshot` (`octaplus.py`) is a pure function (no I/O) exposed for
unit tests. It dispatches by `contract.kind` and by region. Fields pulled:

| snapshot field | source function | notes |
| --- | --- | --- |
| `energy` | `_extract_energy` | shape depends on kind (see below) |
| `injection` | `_extract_injection` | printed estimate plus the month formula on non-dynamic (Belpex SPP, or the monthly Belpex up to March 2025), factor/base on dynamic |
| `publication_label` | `_extract_publication_month` | MM/YYYY, off the days the card is for since January 2027 (`card_days`) |
| `taxes.federal_excise`, `taxes.energy_contribution` | `_extract_taxes` | first federal tier, the one from 0 kWh |
| `taxes.federal_excise_bands` | `_extract_taxes` | the four tiers from that row on, until July 2026 (`excise_tier_bands`, `_parse.py`), including the editions whose aligned text mangles the unit on later rows ("kWhW", "k h": Ecoflux Wallonia January to May 2026, Flux Wallonia October and December 2025, Dynamic and Eco Dynamic Flanders November 2025); None from August 2026 |
| `taxes.region_connection_fee` | `_extract_taxes` | Wallonia only |
| `taxes.flanders_renewables` | `_extract_flanders_renewables` | Flanders only, green + cogen |
| `taxes.wallonia_renewables` | `_extract_wallonia_renewables` | Wallonia only |
| `dsos` | `_extract_flanders_dsos` or `_extract_wallonia_dsos` | region-branched |
| `valid_until` | `parse_valid_until` (`_validity.py`) | shared helper; `card_days` since January 2027 |
| `network_year` | `network_year` (`_octaplus_overlays.py`) | the year before, from January 2027 on |
| `supplier_prosumer_eur_per_kva_year` | `_extract_supplier_prosumer` | PV forfait, annualised |

### Energy block (`_extract_energy`, `octaplus.py`)

`_extract_yearly_fee` always runs first and matches `Redevance
fixe (€/an) <value>` (illustrative ~65 EUR/year per the comment and
`test_fixed_wallonia_extracts_meter_rates`). A miss raises rather than defaulting
to 0, so a layout drift surfaces instead of silently dropping the annual fee. The
fixed cards bill it "par année entamée", owed on a change of tariff too, and the
others for the first six months at least (`minimum_fee`, [the pricing
model](../pricing-model.md#the-standing-charge-of-a-contract-left-early)). The cards since
January 2027 say neither.

By kind:

- **`dynamic`**: parses the prose formula `Epex 15' * <factor> <sign> <base>`
  (`_EPEX_FORMULA`, `_octaplus_formulas.py`), which also accepts `Belpex 15'`, the name the January and
  February 2026 cards give the index (`test_dynamic_formulas_read_the_belpex_spelling`),
  and `Belpex Hourly`, the index the cards from 2023 to 2025 name: without it a
  contract signed before 2026 could not read its own card and was priced on
  today's formula. Such a card settles by the clock hour, so its leg carries
  `quarter_hourly=False` where every 2026 card carries `True`
  (`test_a_card_from_before_2026_is_read_on_the_hourly_index`). A contract
  with a start date on such a card is still settled on the current card's grid
  (`_CohortLegs.energy_on`, `cohort.py`).
  The consumption formula is read by `_dynamic_consumption_formula` within a
  short distance of its own lead-in (`_CONSUMPTION_LEAD`: *"La formule tarifaire
  HTVA (en €/MWh) est la suivante:"* up to the May 2026 card, *"La formule de
  prix est la suivante, en EUR/MWh HTVA :"* from June, *"en cEUR/kWh HTVA"*
  from November 2026), as the feed-in one is read after its own. From June the
  feed-in paragraph opens with the same sentence, spelt *"en €/MWh HTVA"*, and
  *"en €/kWh HTVA"* from November; the lead accepts every spelling and the match
  that is the feed-in formula is skipped. Reordering the two paragraphs or spelling
  both units alike cannot bind the feed-in formula as the consumption rate
  (`test_dynamic_consumption_formula_skips_injection_on_reorder`,
  `test_the_june_leads_are_told_apart_by_more_than_the_unit`),
  and a consumption formula in an unknown spelling fails the parse instead of
  being billed off the AMR clause further down
  (`test_an_unread_consumption_formula_is_not_taken_from_the_amr_clause`).
  The card formula is HTVA, in the unit its sentence states (see
  [Formula units](#formula-units)), and is converted to the model's TVAC
  EUR/kWh: `factor = factor_pdf * vat`, `base = base_eur_mwh / 1000 * vat`, or
  `base / 100 * vat` for a base in c€/kWh. VAT comes from `_vat_multiplier` reading `Tarifs N% TVAC`, a header the cards
  printed through May 2026 and not since: from June the formula is grossed by the
  residential rate and the snapshot records it as `TaxOverlay.assumed_vat_rate`
. `test_dynamic_parses_smr3_formula` pins illustrative
  `factor == 1.14798` and `base == 0.0044202` for `Epex 15' * 1,083 + 4,17` at
  6% VAT.
- **`tou_impact`**: reads three CWaPE-band supplier rates `Impact Pic`,
  `Impact Medium`, `Impact Eco` (c€/kWh) off the Fixed card and returns
  `ImpactRates`. Missing any band raises. Illustrative expected
  values in `test_fixed_impact_extracts_three_cwape_bands`: eco 0.1284, medium
  0.1683, pic 0.1972. All three contracts guarantee those bands
  for at least the first 12 months of supply, as the meter rates beside them, so one with a
  contract start date is billed the card it was signed on (`bands_are_fixed`,
  `providers/__init__.py`); until 2026.12.40 it moved with every new card.
- **`fixed` / `variable`**: reads the aligned meter table via `_meter_value`
, which matches `<label> <value>` and divides by 100 (c€ to EUR):
  `Compteur monohoraire` (single/current), `Heures pleines` (peak), `Heures
  creuses` (offpeak), `Compteur exclusif nuit` (exclusive_night). `mono` is
  mandatory; `peak` and `offpeak` are mandatory too (OCTA+ always prints the
  bi-hourly table, so a miss is a drift, not a mono-only card, and raises
  `bi-hourly rates`; `test_missing_bihourly_rates_raises`). `exclusive_night`
  stays nullable (separate optional circuit). `fixed` returns `FixedRates`,
  `variable` returns `VariableRates`.

### Publication month (`_extract_publication_month`, `octaplus.py`)

Two layouts are handled. Pre-2026 cards print `Clients résidentiels en <region>
- MM/YYYY - Tarifs N% TVAC`; the regex anchors on that prose so a footer
`-MM/YYYY-` cannot shadow the title date. The 2026 redesign dropped that line
and moved the date to a `FICHE TARIFAIRE <MOIS> <YYYY>` banner with the French
month spelled out and accented; the fallback maps the folded month name through
`_FRENCH_MONTHS`. `test_publication_month_reads_fiche_tarifaire_banner`
exercises both, including accented `FÉVRIER` and `AOÛT`.

### Taxes (`_extract_taxes`, `_octaplus_overlays.py`)

OCTA+ prints four federal-tier rows on page 2; the residential tier is the first
(`0 & 3.000 kWh`). The regex `0\s*&\s*<bound>\s*kWh\s+<a>\s+<b>` takes the row
from 0 kWh whatever its upper bound (`TIER_BOUND`, `_parse.py`): the table the law
of 25 October 2026 set starts at 0 to 20.000 kWh, as Ecopower's November card
prints it, while OCTA+'s November card prints the new rate on the old rows. It
anchors on the kWh range rather than the leading `Consommation` word, because that word can be
mangled on Flanders cards where the federal column shares its row bucket with the
Fonds Energie sidebar (e.g. `CCCConsommaaaation`). Group 1 is `federal_excise`,
group 2 is `energy_contribution`, both divided by 100. A miss raises
(`test_missing_federal_tax_tier_raises`; note that test's fixture text uses a
non-matching separator to force the raise). Wallonia adds
`region_connection_fee` from `Redevance raccordement Wallonie <value>`
. Illustrative pinned values: `federal_excise 0.050329`,
`energy_contribution 0.002042` (`test_federal_taxes_use_first_tier`),
`region_connection_fee 0.00075` (`test_taxes_split_correctly_per_region`).

The `TaxOverlay` sets `vat_rate=0.0` (`octaplus.py`): OCTA+ snapshots ship
VAT-incl (TVAC) numbers, so the pricing engine must not re-scale them. See the
`vat_rate` convention in `base.py`.

### Regional renewables

- **Wallonia** (`_extract_wallonia_renewables`): anchors on `Région
  wallonne` and takes its first numeric neighbour, bounding the non-digit run to
  80 chars so a far-away digit cannot be grabbed. Mandatory; raises on a miss.
  Illustrative ~3.1 c€/kWh; pinned `0.03095`.
- **Flanders** (`_extract_flanders_renewables`): sums two rows,
  `Coûts énergie verte` (green energy) and `Coûts cogénération` (WKK). Raises
  when either is absent. Pinned illustrative `(1.166 + 0.430) / 100`
  (`test_taxes_split_correctly_per_region`).

Both raises are covered by `test_missing_regional_renewables_raises`.

### Injection (`_extract_injection`, `octaplus.py`)

Injection taxonomy: **month-indexed formula** on fixed/variable/Impact,
**hourly factor*spot+base** on dynamic. `current` is the first injection column
on the `Compteur monohoraire` line, divided by 100, pinned illustrative `0.0472`
(`test_fixed_wallonia_extracts_meter_rates`). The line prints the consumption
columns first: one on the 2026 cards and on every fixed card, two (*Prix
mensuels*, *Prix estimés*) on the variable cards of 2023 to 2025, so a variable
card printing three figures or more reads the third. Up to April 2025 the
injection is printed twice as well, and its first column is the figure the Fixed
card of the same month prints: *"12,09 16,23 5,92 8,73"* on Smart Variable's
November 2023 card. Read as the second figure, those cards gave the consumption
estimate as the feed-in. A figure can be negative, *"10,23 11,89 -0,99 1,23"* in
May 2025 (`test_the_printed_feed_in_figure_is_the_first_injection_column`).

On a non-dynamic card that number sits under the card's own **Prix estimés**
heading, or **Prix mensuels** where both are printed, and is not the rate: *"Le prix
de votre injection est indexé mensuellement sur base du paramètre d'indexation de
la Epex SPP ... La valeur de la Epex du mois en cours ne sera connue qu'en fin de
mois"*. `_SPP_FORMULA_RE` (`_octaplus_formulas.py`) parses the stated formula, in the
unit its sentence states (see [Formula units](#formula-units)), and the leg is marked `spp_indexed`, which resolves
it against the delivery month's own solar-weighted mean and keeps the month
coefficients off the hourly spot. The estimate stays as `current`, the fallback
while that mean is unpublished
(`test_fixed_injection_carries_the_monthly_spp_formula`,
`test_fixed_injection_is_never_priced_per_hour`,
`test_every_non_dynamic_kind_gets_the_spp_formula`).

The cards up to March 2025 name the Belpex itself: *"... sur base du paramètre
d'indexation de la Belpex ... monohoraire : Belpex M * 0,915 – 19,83"*, written
`Belpex *` in late 2023. That index is the plain monthly mean of the day-ahead:
the November 2023 card prices its estimate on *"la dernière valeur de la Belpex
connue (86,4 €/MWh HTVA)"*, October's mean to the cent, and prints the 5,92 the
formula gives on it. `_belpex_month_feed_in_rows` (`_octaplus_formulas.py`) reads
the rows only inside that sentence, which ends at *"La valeur de la Belpex"*,
since the same cards quote the AMR consumption formula as `Belpex * 1,02 + 9,21`,
and the leg is marked `month_indexed` rather than `spp_indexed`. Read with the
estimate only, a contract signed on one was credited the later cards' SPP
formulas from April 2025; OCTA+'s general conditions bill *"la carte tarifaire en
vigueur à la date de signature du Contrat"* (art. 7.1)
(`test_a_card_before_april_2025_reads_its_monthly_belpex_formula`,
`test_the_monthly_belpex_formula_gives_the_cards_own_estimate`,
`test_the_amr_clause_is_not_read_as_the_monthly_feed_in`,
`test_a_cohort_signed_before_april_2025_keeps_its_belpex_formula`).

The card states the formula three times, once per meter configuration
(`monohoraire`, `bihoraire heures pleines`, `bihoraire heures creuses`). They are
identical today and `InjectionRates` carries a single coefficient pair, so the
coefficients are surfaced only while all three agree; a card that splits them
falls back to the printed estimate rather than billing two meter types on a
third one's formula (`test_disagreeing_meter_formulas_keep_the_estimate`).

For `dynamic`, the injection
formula is found within 500 characters after the `_INJECTION_LEAD` prose
(`_injection_formula`, `_octaplus_formulas.py`; 174 to 252 on every archived card) and yields `factor` and `base`
that are NOT VAT-adjusted (injection is VAT-exempt, `_rates.py`), in the
unit its sentence states (`base = b_eur_mwh / 1000` up to October 2026). Pinned illustrative `factor 1.0`, `base -0.01389` for
`Epex 15' * 1 - 13,89 €/MWh` (`test_dynamic_extracts_injection_formula`). Returns
`None` only when both `current` and `factor` are absent.

`_INJECTION_LEAD` accepts either the pre-2026 lead-in `Le prix de
votre injection` or the 2026 rewording `les prix de l'électricité injectée sont
indexés`, with the curly apostrophe the card uses.
`test_dynamic_injection_survives_reworded_lead_in` guards this.

The window is bounded because the same card quotes, some 2.600 characters
further on, the formulas it would bill an AMR meter on, the consumption one
first. An open search walked into that clause whenever the real formula went
unread, which is what the January 2026 cards did, and credited the consumption
formula as the feed-in. Bounded, such a card reads no formula, and a Dynamic one is
refused (`test_an_unread_injection_formula_is_not_taken_from_the_amr_clause`).

The cards since January 2027 state no feed-in price at all and are read without one
([below](#cards-since-january-2027)).

### Formula units

Every formula is read in the unit its own sentence states, the last statement
before it within 600 characters (`_UNIT_RE`, `_formula_coefficients`,
`_octaplus_formulas.py`): *"(en €/MWh)"* up to May 2026, *"en EUR/MWh HTVA"* and
*"en €/MWh HTVA"* from June, and from November 2026 *"en cEUR/kWh HTVA"* ahead of
the consumption formulas and *"en €/kWh HTVA"* ahead of the feed-in ones. No
formula on an archived card sits more than 333 characters after its statement,
the seventh formula of a Walloon variable card being the farthest. Smart
Variable's cards of January to May 2026 state none ahead of their meter
formulas, which are in EUR/MWh, so a formula with no statement is read in
EUR/MWh.

- **EUR/MWh**: the factor as printed, the base divided by 1000.
- **c€/kWh**: the November cards add *"Au cas où la valeur du paramètre serait
  exprimée en EUR/MWh, celle-ci devra être divisée par 10 avant d'y appliquer la
  formule de prix en cEUR/kWh"*, so the factor stays as printed and the base is
  divided by 100. *"Epex 15' * 1,094 + 0,5520"* bills what October's *"1,094 +
  5,520"* in EUR/MWh did.
- **€/kWh, on a feed-in formula only**: the November feed-in sentences print a
  factor and a base both a tenth of October's, *"Epex SPP M * 0,0879 – 1,61"*
  where October printed *"0,8790 – 16,15"* in €/MWh, and *"Epex 15' * 0,0922 –
  1,31"* on the dynamic cards. Read literally the credit cannot be right, and
  read under the card's own c€/kWh rule it would pay −0,39 c€/kWh at 100 €/MWh.
  The estimates on the first page are that factor applied to the parameter in
  EUR/MWh, giving c€/kWh, so that is how it is read: the factor times 10, the
  base divided by 100, which is October's formula again.

  OCTA+ put the November cards up again on 5 November 2026 at 15:10 UTC, under
  the same addresses and the same *"en €/kWh HTVA"*, with the factor printed
  for the parameter in c€/kWh that the card's own rule divides by 10: *"Epex
  SPP M * 0,8790 – 1,61"*, *"Epex SPP M * 0,8520 – 1,34"* on Smart Variable,
  *"Epex 15' * 0,9220 – 1,31"* on the dynamic cards. The first-page estimates
  (6,63, 6,65 and 12,12 c€/kWh) come out of those factors as printed, and Boost
  Flex's and the dynamic card's are the ones the 1 November cards printed, so
  the wording does not tell the two printings apart. The factor is
  therefore read on whichever parameter puts it between 0,15 and 2 of the index
  (`_feed_in_factor`), the bound the live check already holds it to: times 10
  for the first printing, as printed for the second. The two readings are ten
  times apart and the bound's ends 13,3, so only a factor printed between 0,15
  and 0,2 could fit both; that one, like a factor that fits neither, is refused
  and the monthly credit keeps the printed estimate
  (`test_a_feed_in_factor_either_reading_could_be_is_refused`). Read times 10,
  as it was until the fix, the second printing credited 8,79 on the solar index
  and 9,22 on the dynamic cards' spot, ten times the feed-in, from that
  afternoon on; the fix came with snapshot schema v89
  (`test_the_reissued_november_2026_cards_credit_what_october_did`).

Checked against the V-test values OCTA+ publishes for the month
(`paramètres_forward_fr.pdf`, behind octaplus.be/prixattendus, in EUR/MWh): every
estimate on the first page of the sixteen November 2026 cards, 61 figures, comes
out of the formulas read that way, and
`test_the_november_2026_dynamic_card_is_read_in_its_own_units` and
`test_the_november_2026_variable_card_is_read_in_its_own_units` pin it on two of
them. Read as EUR/MWh, as they were until then, the November cards billed every
formula base and every feed-in factor ten times too small, and the dynamic cards
did not parse; the fix came with snapshot schema v87.

Any other unit, c€/MWh, or €/kWh ahead of a consumption formula, is refused:
the dynamic card fails the parse, a variable meter keeps its printed rate, and
a monthly feed-in keeps the printed estimate
(`test_a_formula_in_a_unit_no_card_has_used_is_not_read`).

### Year-one credit note (`_extract_credit_note`, `octaplus.py`)

The June to September 2026 cards grant *"une note de crédit de 180 € après une
année de consommation sur base de ce tarif (promotion unique, non cumulable avec
d'autres avantages)"*: 180 EUR on Fixed and Fixed Impact (150 in June), 110 on Flux,
95 on Dynamic (65 in June), nothing on the Eco cards or Smart Variable. It lands in
`welcome_credit_eur` with `welcome_credit_kind = "anniversary"`: a lump on the
invoice once a year has been consumed, with no cap stated, on the card's TVAC basis.
Like every welcome credit it is read off the card of the contract's signing month,
so it needs a contract start date. The card names existing customers too, and a
customer who signed before June is credited what their own card grants. One who chose a
later card since, its month typed as the tariff card month, is credited that card's, a
year from that month and not from the start date (`Contract.renewal_credit_from`). The note
the contract before was still owed is then left out, unless the renewal is recorded as a
supplier switch.

The cards of July 2025 to May 2026 grant the same under other words: *"Si vous
souscrivez un nouveau contrat Fixed, vous recevrez une réduction (*) de 60 € TVA
incluse"*, the footnote adding *"uniquement accordée après douze mois ininterrompus
de consommation [...] et octroyée sur une note de crédit"*, and from August 2025 naming
*"un nouveau client ou un client existant choisissant ce nouveau contrat"*. It is 30 EUR on Fixed in
2025 and 60 in 2026, 60 on Fixed Impact, 84,80 on Flux and 110 from October 2025, and
65 on Dynamic from February 2026, read since schema v102. The Fixed and Fixed Impact
cards of March 2026 keep it to a contract signed on the first six days (*"Proposition
valable du 01/03/2026 au 06/03/2026"*); a signing month cannot tell those days apart,
so theirs is not read. The October 2026 cards grant nothing. Nor does a contract get a
note that is dated before its product's first card (`first_card`), January 2026 for
Fixed Impact and July 2025 for Flux: with no card of its own month it is priced on the
last one, whose 180 or 110 EUR it was never granted. With a later card month typed it
gets that card's (`credited_from`, `signing_month.py`). A card
granting no note keeps the
snapshot's default `welcome_credit_kind`: marking it `anniversary` billed nothing
differently and rewrote 175 archive rows that grant nothing.

### Supplier PV forfait (`_extract_supplier_prosumer`, `_octaplus_overlays.py`)

Fixed and variable cards print `+ <value> €/kVA par mois` ("Forfait panneaux
solaires", applicable only under the compensation regime). It is TVAC and must
NOT be VAT-scaled. The regex `([\d.,]+)\s*€/kVA\s+par\s+mois` deliberately omits
the `HTVA` the unrelated AMR fallback rate carries, so it picks the forfait and
never the AMR `1,50 €/kVA HTVA par mois`. The card value is per month, so it is
annualised (`* 12`) to match `supplier_prosumer_eur_per_kva_year` (the
coordinator divides by 12). The SMR3 dynamic product drops the compensation
regime and omits the line, so `kind == "dynamic"` returns `None`; on any other
kind a miss raises (layout drift). Pinned illustrative `4,77 * 12 = 57.24`
TVAC, and `None` on dynamic (`test_supplier_pv_forfait_extracted_and_absent_on_dynamic`).
This forfait is billed on top of the DSO prosumer column by `_compute_prosumer`,
exactly like the Cociter Variable and Mega forfaits (see
[../pricing-model.md](../pricing-model.md)).

### Cards since January 2027

The template changed again, and with it what the figures mean
(`tests/test_octaplus_2027.py`):

- **Green cost in the price.** *"Les prix de l'électricité mentionnés sur cette carte
  tarifaire comprennent, dans leur composition, les coûts que nous encourons pour répondre
  aux obligations régionales en matière de quotas d'Energie Verte (et, pour la Flandre, de
  Cogénération). A titre informatif, nous affichons ci-après les coûts"*: 3,2648 c€/kWh in
  Wallonia, 1,1660 and 0,4300 for cogeneration in Flanders. `includes_green_cost` finds the
  sentence, and `without_included` (`_included.py`) takes the cost out of every rate and
  formula base. It stays beside them in the tax overlay with `renewables_signed`, so the two
  add up to the price printed and a contract signed on the card keeps the cost of that card.
  The formulas hold it as the rates do: Boost Flex's Walloon formula ends in + 3,7060 and the
  Flemish one in + 2,1360, and both come to 0,63 c€/kWh before VAT without it.
- **Plain monthly mean.** The variable cards price on *"Epex M = Moyenne arithmétique de tous
  les prix quart-horaires Epex Spot DA du mois de livraison"*, where they had weighted the
  month on the load profile: `month_indexed` without `rlp_indexed`. A card that names `Epex M`
  and does not define it that way is refused (`mean_month_formulas`).
- **One excise column**, *"Droits d'accise speciaux"*, 4,4732 on all four tiers, and no energy
  contribution. 4,4732 is the excise of 2026. The law's bills either way, so the live check
  allows it on January's cards.
- **The network of 2026.** The tables print RESA at 11,07 and Antwerpen at 5,35, where the
  regulators' sheets of 2027, and Eneco's card of the month, have 12,70 and 5,68. The card says
  the regulators' tariffs prevail over its own, so `network_year` names the year before and a
  month of 2027 is billed off the CWaPE's or Fluvius's sheet once it is read
  ([data sources](../data-sources.md)).
- **No feed-in price.** The cards refer to *"nos conditions d'achat de votre Injection
  mentionnées sur cette carte tarifaire"*, which are not on it, and neither the tarifs page nor
  the archive lists another card for them. The one formula printed, *"Epex 15' * 1 – 2,081
  c€/kWh"*, is for a meter moved to hourly billing: December's cards carried it beside the
  product's own *"Epex SPP M * 0,8790 – 1,6150"*. So `states_no_feed_in` leaves `injection`
  empty. A contract signed in 2026 keeps the formula of its own card
  (`_cohort_injection_from_archived`), and any other on the injection tariff is credited
  nothing and told so (`feed_in_not_printed`). A card that words its feed-in again is read for
  it, and refused where no price comes out.
- **The month** is only in *"pour tout contrat signé du 01/01/2027 au 31/01/2027"*
  (`card_days`). A card without those days is refused.

## DSO overlay coverage

Region-branched in `parse_snapshot` (`octaplus.py`).

### Wallonia (`_extract_wallonia_dsos`, `_octaplus_overlays.py`)

Five DSO keys via `_WALLONIA_LABELS`: `AIEG` -> `DSO_AIEG`,
`AIESH` -> `DSO_AIESH`, `ORES\(` -> `DSO_ORES` (eight ORES sub-areas share one
tariff line, match the first), `RESA` -> `DSO_RESA` (bare token anchors both
`RESA` and the older `TECTEO - RESA`), `Régie de Wavre` -> `DSO_REW` (accent
class + optional spacing anchors both the old `REGIEDEWAVRE` and the spaced
`REGIE DE WAVRE`). Labels are matched case-insensitively because the 2026
template recased ALLCAPS to title case.

Each Wallonia row carries 10 numbers: `mono | jour | nuit | PIC | MEDIUM | ECO |
excl_nuit | terme_fixe (€/an) | col_a | col_b`. The last two columns are the
prosumer forfait (€/kVA/an) and transport rate (c€/kWh), but the 2026 template
swapped their order. The parser disambiguates by magnitude:
`prosumer = max(col_a, col_b)`, `transport = min(col_a, col_b)`, because the
forfait (~80-100) always dwarfs the transport rate (~2-3 c€/kWh)
. The three PIC/MEDIUM/ECO bands populate
`distribution_pic/medium/eco`, feeding the Impact product's DSO side. Pinned
illustrative for `aieg`: single 0.1087, peak 0.1205, offpeak 0.0667, transport
0.0275, data_management 19.49, prosumer 81.04
(`test_wallonia_dsos_extract_full_set`, and the 2026-template variant
`test_wallonia_dsos_new_2026_template`).

`fetch` refuses a live card whose table misses any of the region's areas
(`_areas`, `_octaplus_overlays.py`, through `require_every_area`,
`_parse.py`), since an entry on the missing area would fail every tick until
the next good card (`test_a_live_card_missing_an_area_is_refused`,
`tests/test_octaplus.py`). `fetch_for_month` refuses it for the running month
alone (`running_month_short_of_an_area`, `_parse.py`), so the last good card
stands in rather than the month walk dropping the running month. The Walloon
cards up to December 2025, before the Impact tariff, print a seven-column table
(mono, jour, nuit, exclusive night, meter rental, transport, prosumer), read by
`_extract_wallonia_2025_dsos` (`_octaplus_overlays.py`) where no row of the 2026
layout reads. On most of them the aligned text damages it: the first digit of a
column lost (`,00` for the 7,00 of AIEG's exclusive night), a figure smeared into
`22222222222,98`, the first letters of the labels. A row is read only when it ends
in seven whole figures, so a damaged one is left out rather than read short. Of
the archive's 103 Walloon cards from October 2023 to December 2025, 44 read whole
from the aligned text and 59 read no row of it, so `fetch_for_month` reads those
59 from pypdf's render of the same bytes (`extract_pdf_text`), which prints the
table whole. That second render, about 0,8 s on a Raspberry Pi against 2 s for
the aligned one, is asked for only where the aligned text read no row, so the 44
read as they did (`test_a_smeared_walloon_table_is_read_from_the_plain_render`),
and a card pypdf cannot read keeps the empty table and its energy
(`test_a_card_pypdf_cannot_read_keeps_what_the_aligned_text_gave`).
On the 59, every figure the aligned text kept whole is the plain render's, and
every damaged one is its tail, the digits it lost printed elsewhere as one run;
each table equals the one the month's other OCTA+ cards print. Every row read is
what the card prints, which is not always what Engie's and Eneco's cards of the
same month print: a cent of rounding, what OCTA+ printed behind the regulator or
on its own (January 2025's whole table, 2024's; transport 2,61 into March 2024
and 3,20 into March 2025; AIESH's January 2024 tariff kept through 2024; in
2023 a transport of 2,71 and a Régie de Wavre row of its own), and the months
the other two disagree themselves
(Engie's AIEG and AIESH rows of November and December 2023 and its January 2024
table, see [engie.md](engie.md)). The cards up to January 2024 print each ORES sub-area on a distribution
tariff of its own, which one `ores` area cannot tell apart, so those leave ORES
out (`ores_sub_areas_split`, `_parse.py`;
`test_wallonia_card_before_the_impact_tariff_reads_whole_rows`). A past card
short of an area keeps its energy, which its month and a contract signed in it
are billed on. A month whose table read no area at all is dropped, with no
search for another card (`_short_of`, `snapshot_areas.py`); one that read some
areas bills the missing one on the nearest card of its year that prints it
(`_with_nearest_area`), or drops the month where none does: a card of 2026 is
never taken, since the Impact tariff changed the Walloon network's very shape
(`test_an_archived_card_short_of_an_area_keeps_its_energy`, on the real
November 2025 Fixed card with its AIESH row relabelled, which also pins the
running month's refusal).

### Flanders (`_extract_flanders_dsos`, `_octaplus_overlays.py`)

Eight Fluvius sub-areas via `_FLANDERS_LABELS`. Note the label-to-
key mapping is not one-to-one by name: `Fluvius Kempen` -> `DSO_FLUVIUS_IVEKA`
and `Fluvius Midden-Vlaanderen` -> `DSO_FLUVIUS_INTERGEM`.

Flanders cards carry two rows per DSO. The digital-meter row has
`dist_normal | dist_excl_night | data_mgmt_qh (€/an) | data_mgmt_year (€/an) |
capacity (€/kW/yr) | - | -`; a second analog-meter row carries the prosumer rate
as its last column. The parser first collects prosumer rates from the analog row
, then reads the digital row per DSO. The digital regex
is anchored on the sub-area suffix (label with `Fluvius ` stripped) rather than
the full label, and tolerates multi-glyph cell separators (`-------- --------`),
because some cards (Dynamic Flanders) prepend header glyphs to one digital row
and strip the leading `F` from the rest (e.g. `luvius Halle-Vilvoorde`).

The prosumer rate is read only from an analog row of whole figures whose last
one has two or three digits before the comma; a row that is not stores none.
The aligned text of the Dynamic cards of July and October 2024 and February to
April 2025 runs the leading digits of the column into the first row
(`566665768,43` for Antwerpen's 58,43 in February 2025) and leaves the other
rows a digit short (`5,46` for Halle-Vilvoorde's 65,46), and both were stored as
the rate. Those rows store none now, like the Dynamic cards of July to December
2025 but November, whose labels the same smear damages. Cards of 2023 to 2025,
Eco Dynamic and Eco Fixed above all, run a dash cell into the first row instead
(`- --------`), so the other rows print one dash where two were asked for and
stored no rate: one dash is read now
(`test_a_smeared_analog_prosumer_column_stores_nothing`,
`test_an_analog_row_printing_one_dash_cell_is_read`). Over the archive's 204
Flemish rows from October 2023 to October 2026 that drops 26 smeared figures and
reads 52 rates left out, each the one the month's other OCTA+ cards print, and
moves no other field. No bill moved: nothing bills a Flemish prosumer rate, since
`_compensation_kva` (`fees.py`) gates every reader to the Walloon compensation
regime.

Gotcha: group 3 is the card's `quart-horaire` data-management column (~61 EUR),
deliberately NOT used. Fluvius has billed every low-voltage metering regime one
data-management fee since 2025, 17,85 EUR a year excluding VAT in 2026; billing
the dynamic at group 3 would over-charge ~42 EUR/yr. The mensuel/annuel value
(group 4, ~18,92 EUR) is that fee, so it is used for all meter regimes. Flanders `transport` is set to 0.0. Pinned
illustrative for `fluvius_antwerpen`: transport 0.0, single 0.0535, capacity
52.37, prosumer 54.63 (`test_flanders_dsos_extract_full_set`).

## Quirks and historical bugs (land mines)

- **VAT convention**: snapshot prices are TVAC, so `vat_rate=0.0`
  (`octaplus.py`). The dynamic formula is the exception: it is HTVA on the
  card and is scaled by the parsed VAT multiplier before storage
.
- **Injection is VAT-exempt**: dynamic injection factor/base are stored
  un-scaled; a regression that VAT-scaled them would mis-credit
  feed-in.
- **Fixed-card injection column index**: `current` is the *second* number on the
  `Compteur monohoraire` line; a column-index slip that grabbed the consumption
  rate would over-credit feed-in ~3.4x (`test_fixed_wallonia_extracts_meter_rates`).
- **The variable ENERGY column is an estimate too, and a worse one.** The card
  says so: *"Les prix de l'électricité consommée mentionnés en page 1 sont
  purement indicatifs et sont basés sur la valeur actuelle du paramètre
  « V-test » ... Cette méthode a pour but de refléter les prix moyens attendus
  pour les 12 mois à venir."* That is a forward forecast of a whole year, not
  last month's index, so it does not track the delivery month at all: measured
  against the contract over Jan–Aug 2026 the April card ran +9,4% on average
  and +37,2% in April alone, the August card +19,8% and +50,2%. `_extract_energy`
  parses the four per-meter `Epex RLP M` formulas and sets `month_indexed`, with
  the printed figure kept as the keyless fallback.

  In Wallonia the same card prices Tarif Impact on its own: page one prints
  `Impact Pic` / `Impact Medium` / `Impact Eco` rows beside the meters, and the
  formula paragraph one formula per band, *"Impact Eco : Epex RLP * 0,830 +
  6,770 ; Impact Medium : Epex RLP * 1,142 + 6,770 ; Impact Pic : Epex RLP *
  1,366 + 6,770"* on the October 2026 Boost Flex card (the lines wrap inside a
  formula, so the gaps take a newline). `_with_impact_bands` reads the rows into
  `VariableRates.impact_*` and `RLP_MONTH.bands` (`_octaplus_formulas.py`) the formulas into
  `formula_factor_pic` ... `formula_base_eco`, which the monthly leg carries as
  `factor_pic` .... An entry on the Impact configuration is then billed per
  band, on the printed rows without a key and on the formulas with one; on any
  other configuration nothing changes, and a night circuit keeps its own
  formula. The bands are kept only when all three rows and all three formulas
  read: the June 2026 cards print the rows with no formulas and keep their
  meter rates, Smart Variable prints `-` in each row up to December 2026, and the Flemish cards
  print none. Routed onto the meter rates, the October cards billed an Impact
  entry about 29 EUR a year too much on Boost Flex and Basic Online and 52 on
  Eco Boost Flex at 3500 kWh, cheap in the PIC hours and dear in the others.
  `test_a_walloon_variable_card_prices_the_impact_bands_it_prints` pins it.

  The Walloon fixed cards print the same three rows, so Boost Fix, Eco Boost Fix
  and the withdrawn Fixed and Eco Fixed carry them in `FixedRates.impact_*` and
  bill them on the Impact
  configuration, like Boost Fix Impact, the same card sold as a product of its
  own. December's Boost Fix, 26,51 / 22,75 / 17,55 c€/kWh, was billed on its
  day/night pair instead, about 36 EUR a year too much. A price typed as the
  signed one replaces the bands.

  `Epex RLP M` weights the day-ahead by the residual load profile, "une moyenne
  arithmétique des profils de consommation RLP de tous les gestionnaires de
  réseau de distribution en Belgique" in the words of
  [octaplus.be/prixelec](https://www.octaplus.be/prixelec), which publishes each
  month's value after it closes. That is the mean over every column of
  Synergrid's workbook, so the leg carries `rlp_indexed` and the `columns` blend:
  it gives the 121,058, 135,111, 181,836 and 237,795 EUR/MWh the page lists for
  June, August, October and November 2026, the values Belvus and Ecopower print
  for those months. Until December 2026 it was left on the plain mean (112,13 and
  129,32 for June and August), 22 to 24 EUR a year too low at 3500 kWh. The
  cards themselves print a forecast and never what a month settled at, so an
  entry with no day-ahead source keeps the printed figure.
  The cards up to December 2025 name the same index "Belpex RLP"
  (`test_a_card_up_to_2025_reads_its_belpex_rlp_formulas`): a contract signed on
  one is billed on its own formulas, 1,058 + 4,66 on Flux and 1,15 + 10 on Smart
  Variable.
- **That column is an ESTIMATE, not the rate**: it sits under `Prix estimés` and
  the card says the delivery month's Epex is only known at month-end. Billing it
  flat is a month-lag mis-credit, which is what `_SPP_FORMULA_RE` and
  `spp_indexed` exist to stop.
- **The trailing period after the last formula**: the third meter variant ends
  the sentence, so a `[\d.,]+` value class swallows the period and turns
  `13,39.` into a different number. The value is anchored as
  `\d+(?:[.,]\d+)?`.
- **Two card generations, three spellings of the same formula.** OCTA+ reissued
  every card in August 2026: `Epex SPP x 0,852 - 13,39` became
  `Epex SPP M * 0,8560 - 16,20`, and the three per-meter rows collapsed to one.
  The January and February 2026 cards print the first one as
  `Belpex SPP x 0,852 - 13,39`, as their dynamic sibling names its index
  `Belpex 15'`. `_SPP_FORMULA_RE` accepts all three; reading only `Epex` left
  those 22 rows on the printed estimate, which is last month's figure. The optional `M` must be followed by the
  operator, because the same prose names the parameter on its own first
  (*"sur base du paramètre « Epex SPP M » dont les dernières valeurs connues"*)
  and that sentence would otherwise bind as a formula. This is also why the
  fixtures now carry an August card beside the April ones: the first version
  of this parser was written against April cards only and matched nothing on
  anything live, while the suite stayed green
  (`test_august_redesign_formula_is_parsed`).
- **November 2026, the units moved.** Every card states its formulas in c€/kWh
  from then on, and its feed-in ones under a misprinted €/kWh. Read as EUR/MWh,
  every card but the dynamic pair still parsed, with every formula base and
  feed-in factor ten times too small: the live check's floor on a feed-in factor
  catches the second, nothing bounds a base that tightly, and the first-page
  estimates show both. See [Formula units](#formula-units).
- **5 November 2026, the feed-in factor printed for the other parameter.** The
  cards put up again that afternoon print the feed-in factor for the parameter
  in c€/kWh under the wording the first November cards used for the parameter
  in EUR/MWh, and read the same way they credited ten times the feed-in. The
  live check's ceiling on a feed-in factor catches it; the factor is now read on
  the parameter that keeps it inside that bound. See
  [Formula units](#formula-units).
- **Consumption vs injection formula collision**: both dynamic formulas share the
  `Epex 15'` shape; `_dynamic_consumption_formula` must skip the injection one by
  offset, robust to paragraph reordering.
- **Reworded 2026 injection lead-in and curly apostrophe**: `_INJECTION_LEAD`
  accepts both phrasings.
- **Wallonia column swap (2026)**: prosumer and transport columns swapped order;
  disambiguated by magnitude, not position.
- **Wallonia label recasing/renaming (2026)**: case-insensitive match,
  `TECTEO - RESA` -> `RESA`, `REGIEDEWAVRE`/`REGIE DE WAVRE` -> Régie de Wavre
  (`test_dynamic_pdf_uses_spaced_dso_label`, `test_octaplus.py`).
- **Flanders glyph corruption**: digital rows can lose the leading `F` and gain
  header glyphs; the suffix-anchored regex and multi-glyph separator tolerance
  work around it (`_octaplus_overlays.py`).
- **Flanders analog prosumer smear**: some cards run the leading digits of the
  analog prosumer column into its first row, or a dash cell; the rate is read
  only as a whole figure of two or three digits, on a row of one or two dash
  cells.
- **Flanders quart-horaire data-management trap**: use group 4 (~18,92), not the
  ~61 EUR group 3, or the dynamic over-charges ~42 EUR/yr.
- **Tax glyph explosion**: page 2 renders each character as its own word;
  `x_join_threshold=1.0` reassembles values (`octaplus.py`,
  `test_federal_taxes_use_first_tier`).
- **Federal-tier anchor**: match on the range from `0 &` to any bound in kWh, not
  the mangleable `Consommation` word.
- **PV forfait `HTVA` trap**: the regex must exclude the AMR `HTVA` rate to avoid
  binding `1,50` instead of `4,77`.
- **Fail-loud policy**: yearly fee, federal tier, regional renewables, and the
  bi-hourly rows all raise on a miss instead of defaulting to 0, so a layout
  drift surfaces (the coordinator then serves the cached snapshot).
- **A card costs its length**: the PV forfait, the Walloon connection fee, a
  value printed above its label (`_row_value`), the Walloon and Flemish
  network rows and the formulas (`_octaplus_formulas.py`) are read from where
  a figure, a row or a label starts. A figure starts at its first digit, a
  gap stops at the next label of its kind, and an optional mark takes the
  blanks after it.
  Tried from every place of a long run of digits, blanks or labels, each read
  the rest of the run again. A crafted card of 100,000 characters takes
  milliseconds where it took seconds to minutes
  (`test_a_crafted_card_is_read_in_time_linear_in_its_length`,
  `tests/test_octaplus.py`).

## Test fixtures

Under `tests/fixtures/`, exercised by `tests/test_octaplus.py` and, those of 2027, by
`tests/test_octaplus_2027.py` (April 2026
cards unless the row names another month):

| fixture | card variant |
| --- | --- |
| `octaplus_fixed_w.pdf` | OCTA+ Fixed, Wallonia (`WL`). Also parsed as the Impact comptage variant. |
| `octaplus_fixed_v.pdf` | OCTA+ Fixed, Flanders (`VL`). Flanders tax + DSO branch. |
| `octaplus_smartvariable_w.pdf` | OCTA+ Smart Variable, Wallonia. Variable-kind path. |
| `octaplus_fixed_w_aug.pdf` | OCTA+ Fixed, Wallonia, **August 2026 redesign**. `Epex SPP M * 0,8560 - 16,20` in place of April's three `Epex SPP x` rows. Kept as served, not re-rendered: ghostscript reorders the DSO and tax column headers. |
| `octaplus_dynamic_w.pdf` | OCTA+ Dynamic, Wallonia. `Epex 15'` consumption + injection formulas, spaced DSO labels. |
| `octaplus_dynamic_v_jan.pdf` | OCTA+ Dynamic, Flanders, **January 2026**. Both formulas name the index `Belpex 15'`, followed by the AMR clause the open injection search used to run into. |
| `octaplus_dynamic_v_dec2025.pdf` | OCTA+ Dynamic, Flanders, **December 2025**, from the archive endpoint. Both formulas name `Belpex Hourly`, the index every dynamic card printed from 2023 to 2025. |
| `octaplus_dynamic_v_feb2025.pdf` | OCTA+ Dynamic, Flanders, **February 2025**, from the archive endpoint. The aligned text smears the analog prosumer column (`566665768,43`, `5,46`), so no rate is stored. |
| `octaplus_ecodynamic_v_feb2025.pdf` | OCTA+ Eco Dynamic, Flanders, **February 2025**, from the archive endpoint. The analog rows print one dash cell where the first prints two, and every rate reads. |
| `octaplus_fixed_w_nov2025.pdf` | OCTA+ Fixed, Wallonia, **November 2025**, from the archive endpoint. The seven-column network table before the Impact tariff, damaged in the aligned text so that no row of it reads: the archive path reads it from pypdf's render of the same bytes, the live fetch refuses the card. With its AIESH row relabelled it is the past card short of an area that keeps its energy, and the running month's that is refused. |
| `octaplus_ecofixed_w_dec2025.pdf` | OCTA+ Eco Fixed, Wallonia, **December 2025**, from the archive endpoint. The same seven-column table, whole in the aligned text, so every row reads. |
| `octaplus_fixed_v_mar.pdf` | OCTA+ Fixed, Flanders, **March 2026**, the card the archive lists as `FIXEDD`. Fetched from the archive endpoint. |
| `octaplus_fixed_v_jan.pdf` | OCTA+ Fixed, Flanders, **January 2026**. The monthly feed-in formula reads `Belpex SPP x 0,852 - 13,39`. The same bytes as the card archive's row for the month. |
| `octaplus_fixed_w_nov2023.pdf` | OCTA+ Fixed, Wallonia, **November 2023**, from the card archive. Feed-in on `Belpex * 0,915 – 19,83`, its estimate on October's 86,4, and the AMR clause's `Belpex * 1,02 + 9,21`. |
| `octaplus_fixed_w_mar2025.pdf` | OCTA+ Fixed, Wallonia, **March 2025**, from the card archive, the last card on `Belpex M * 0,915 – 19,83` before the SPP formulas. |
| `octaplus_smartvariable_w_jul2024.pdf` | OCTA+ Smart Variable, Wallonia, **July 2024**, from the card archive. Feed-in on `Belpex M * 0,915 – 19,83`. |
| `octaplus_flux_w_jul2025.pdf` | OCTA+ Flux, Wallonia, **July 2025**, from the card archive. Meter line `8,07 11,14 1,92`: consumption twice, injection once. |
| `octaplus_smartvariable_w_may2025.pdf` | OCTA+ Smart Variable, Wallonia, **May 2025**, from the card archive. Meter line `10,23 11,89 -0,99 1,23`, a negative injection figure. |
| `octaplus_boostfix_w_2027-01.pdf` | OCTA+ Boost Fix, Wallonia, **January 2027**. Green cost in the price, one excise column, no feed-in price. Also parsed as Boost Fix Impact. |
| `octaplus_boostflex_w_2027-01.pdf` | OCTA+ Boost Flex, Wallonia, **January 2027**. Meter and Impact formulas on `Epex M`, the plain monthly mean. |
| `octaplus_dynamic_v_2027-01.pdf` | OCTA+ Dynamic, Flanders, **January 2027**. `Epex 15' * 1,020 + 2,1370` with both Flemish green costs inside. |
| `octaplus_boostfixplus_w_2027-01.pdf` | OCTA+ Boost Fix Plus, Wallonia, **January 2027**. Also parsed as Boost Fix Plus Impact. |
| `octaplus_boostflexplus_v_2027-01.pdf` | OCTA+ Boost Flex Plus, Flanders, **January 2027**. |
| `octaplus_boostfix_w_oct.pdf` | OCTA+ Boost Fix, Wallonia, **October 2026**, the first card of the Boost range. Also parsed as Boost Fix Impact. |
| `octaplus_boostflex_w_oct.pdf` | OCTA+ Boost Flex, Wallonia, **October 2026**. Impact rows and one `Epex RLP` formula per CWaPE band beside the per-meter ones. |
| `octaplus_ecoboostflex_v_oct.pdf` | OCTA+ Eco Boost Flex, Flanders, **October 2026**. `Epex RLP M` formula per meter, `Epex SPP M * 0,8790 – 16,15` feed-in. |
| `octaplus_dynamic_v_nov.pdf` | OCTA+ Dynamic, Flanders, **November 2026**. The consumption formula in c€/kWh, the feed-in one under a misprinted €/kWh, and the first-page estimates the month's V-test values reproduce. |
| `octaplus_boostflex_w_nov.pdf` | OCTA+ Boost Flex, Wallonia, **November 2026**. Meter and Impact formulas in c€/kWh, `Epex SPP M * 0,0879 – 1,61` feed-in under €/kWh. |
| `octaplus_boostflex_w_nov_reissue.pdf` | OCTA+ Boost Flex, Wallonia, **November 2026**, the card put up again on 5 November: `Epex SPP M * 0,8790 – 1,61` under the same €/kWh, the factor for the parameter in c€/kWh. The same bytes as the card archive's row for the month. |
| `octaplus_smartvariable_w_aug2025.pdf` | OCTA+ Smart Variable, Wallonia, **August 2025**, from the archive endpoint. `Redevance fixe 65,00` with no unit and the day and night figures between the two words of their labels, as on June 2024, January and February 2025. |
| `octaplus_smartvariable_w_nov.pdf` | OCTA+ Smart Variable, Wallonia, **November 2026**, of 5 November: `Epex SPP M * 0,8520 – 1,34` under €/kWh. The same bytes as the card archive's row for the month. |
| `octaplus_dynamic_v_nov_reissue.pdf` | OCTA+ Dynamic, Flanders, **November 2026**, of 5 November: `Epex 15' * 0,9220 – 1,31` under €/kWh. The same bytes as the card archive's row for the month. |

The text of a fixture of before 2027 is read through
`extract_pdf_text_aligned(..., x_join_threshold=1.0)` in the test helper `_text` (`test_octaplus.py`), matching the production
fetch path.

## When the card changes, look here

- URL / slug / region change: `_document_url`, `_CONTRACTS`
  (`_octaplus_contracts.py`), `_REGION_TO_CODE`, and `discover` if the
  listing markup changes.
- Meter-rate rows renamed or reordered: `_meter_value` label patterns in
  `_extract_energy`.
- Dynamic formula wording / unit change: `_EPEX_FORMULA`,
  `_dynamic_consumption_formula` and `_INJECTION_LEAD` (`_octaplus_formulas.py`),
  and the VAT/unit conversion in `_extract_energy`.
- A unit statement reworded, or a new unit: `_UNIT_RE` and the scales
  `_formula_coefficients` picks from (`_octaplus_formulas.py`).
- Impact bands relabelled: `_extract_energy` Impact branch.
- Tax tier / connection fee moved: `_extract_taxes`; if the glyph
  spacing changes, revisit `x_join_threshold` in `fetch`.
- Regional renewables rows renamed: `_extract_wallonia_renewables`
  and `_extract_flanders_renewables`.
- Wallonia DSO labels/columns change: `_WALLONIA_LABELS` and the
  10-number row regex + magnitude disambiguation in `_extract_wallonia_dsos`
.
- Flanders DSO rows change: `_FLANDERS_LABELS` and the two-row
  logic in `_extract_flanders_dsos`, especially the group-index
  choice for data-management.
- Publication banner reworded: `_extract_publication_month` and
  `_FRENCH_MONTHS`, or `card_days` since January 2027.
- The sentence saying the prices hold the green cost reworded: `includes_green_cost`. Without
  it a card is read by the rules of before 2027 and refused.
- A feed-in price printed again: `states_no_feed_in` and `_SPP_FORMULA_RE`.
- PV forfait wording change: `_extract_supplier_prosumer`.


The archived card arrives base64 inside the sheet endpoint's JSON rather than through a reader, so `fetch_for_month` renders the decoded bytes through `render_pdf` (`providers/_pdf.py`), the readers' render seam: the card archiver keeps every card that passes there, and the 112 mirrored OCTA+ months that predated this had no kept PDF.
