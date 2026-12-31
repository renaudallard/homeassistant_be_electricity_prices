# Provider: engie

This document is the maintenance reference for the Engie Belgium tariff-card
extractor (`providers/engie.py`). Engie is the largest single supplier in the
registry: it publishes ten residential electricity products across all three
regions through a query-string PDF API, and one PDF card (Empower Variable)
carries three different billing modes at once. Read this before touching the
extractor, and always cross-check the test module (`tests/test_engie.py`): every
number in that file is pinned against a real April 2026 fixture and is the ground
truth for what a correct parse produces.

Related reading:

- [../provider-framework.md](../provider-framework.md): the `SupplierExtractor`
  protocol, the `Contract` / `SupplierSnapshot` / rate dataclasses, and the
  shared `_pdf` helpers this module calls.
- [../pricing-model.md](../pricing-model.md): how `compute_breakdown` consumes
  the snapshot (energy formula, DSO overlay, tax overlay, injection shapes,
  `tou_slot()` selection).

## Overview

| Property | Value |
| --- | --- |
| Extractor id | `engie` (`engie.py`) |
| Label | `Engie` (`engie.py`) |
| Regions served | Flanders, Wallonia, Brussels (union across contracts, `engie.py`) |
| Publication form | Per (contract, region) PDF behind a REST query endpoint |
| `source_url` | the document URL the card was read from, `engie.py` |
| `probe` | none declared (TTL-only, see below) |
| `fetch_for_month` | the same endpoint with `monthOffset=N`, N months back from the current card (see below) |

Engie has no single card. Each (contract, region) tuple maps to a document
slug, and the current month's PDF for that slug is served by a REST endpoint
(`engie.py`). The prices page (`/fr/energie/electricite-gaz/prix-conditions/`,
`/nl/energie/elektriciteit-gas/prijzen-voorwaarden/` in Dutch) links every
residential card through it and so names every current code; the extractor
builds the codes itself rather than reading that page:

```
https://www.engie.be/api/engie/be/ms/pricing/v1/public/pricesAndConditionsPDF
    ?document=<DOC_CODE>&monthOffset=0&segment=R&language=F
```

The `DOC_CODE` (called the "slug" in the code) is assembled from the contract
family, green/grey colour, fixed/indexed rate letter, the duration in months for
that region, and the region letter (`engie.py`):

```
E_<FAMILY>_R_<COLOR>_C_<RATE>_<MONTHS>_<REGION>_F
```

Example (illustrative, from the module docstring `engie.py`): the Dynamic
card is fetched as `E_DYNAMIC_R_GREY_C_I_12_V_F` for the Flanders variant.
`segment=R` is residential and `language=F` requests the French document (all
regex anchors in the parser are French: `Consommation`, `Injection`,
`Formule de prix hors TVA`, and so on).

Engie ships up to three regional documents per contract (V/W/B for Vlaanderen /
Wallonie / Bruxelles). The energy formula is region-uniform, but the DSO overlay
and regional levies are not, so `fetch()` downloads only the configured region's
PDF (`engie.py`). `parse_snapshot()` nonetheless accepts a multi-region map
so tests can exercise the merge path that stitches DSOs from several regions into
one snapshot (`engie.py`).

## Contracts

Nineteen products are declared in `_CONTRACTS` (`engie.py`): ten
residential, and nine professional editions of the same families. Every
`Contract` exposed to the registry (`engie.py`) sets `regions` from the
contract's `months_per_region` keys (`engie.py`) and `professional` from
its `segment`; `month_indexed_energy` is set from `_EPEXDAM_ENERGY_CONTRACTS` and `spot_indexed_injection` from `_EPEXDAM_INJECTION_CONTRACTS`,
the products whose feed-in credit is a formula on the monthly EPEXDAM that their
energy leg never fetches spots for (the EPEXDAM variable cards and both Empower
Flextime editions, whose credit is one such formula per slot). Dynamic contracts
collect the ENTSO-E key via their energy formula, so the flag stays False on
them, matching the framework note at `_rates.py`.

| contract_id | label | kind | regions | Notes |
| --- | --- | --- | --- | --- |
| `engie_easy_fixed` | Engie Easy Fixed | fixed | V, W, B | GREEN, F. Standard 12-month (V/W), 36-month (B). |
| `engie_easy_variable` | Engie Easy Variable | variable | V, W, B | GREEN, I. Indexed monthly on ENDEX101, printed in advance. |
| `engie_direct_online` | Engie Direct Online | variable | V, W, B | GREEN, I. Online-only variable. Called Direct up to November 2025, GREY before October 2025 (see `renamed` and `recoloured` below). |
| `engie_basic_online` | Engie Basic Online | variable | V, W | GREY, I. No Brussels document (`months_per_region` has no `_B`). Called Basic up to November 2025, first card January 2025 (see `renamed` below). |
| `engie_dynamic` | Engie Dynamic | dynamic | V, W, B | GREY, I. `quarter_hourly` from the index the card names (see below). |
| `engie_empower_fixed` | Engie Empower Fixed | fixed | V, W, B | GREEN, F. Duration slug `00`. |
| `engie_empower_variable` | Engie Empower Variable | variable | V, W, B | GREEN, I. 7-price Consommation row (bi-horaire + Flextime triplet + excl. night). |
| `engie_empower_flextime` | Engie Empower Flextime | tou | V, W, B | GREEN, I. SMR3-only TOU billing of the Empower Variable card (same PDF). Month-indexed on EPEXDAM per Flextime band, energy and feed-in alike, hence `spot_indexed_injection=True`. |
| `engie_flow` | Engie Flow | variable | V, W, B | GREEN, I. 24-month (V/W), 48-month (B) since January 2025, 12 and 36 before (see `renumbered` below). |
| `engie_empty_house` | Engie Empty House | variable | V, W, B | GREY, I. Mono-only card for vacant homes; bills the `sans domicile` energy fund. Duration slug `36` since November 2026, `00` before (see `renumbered` below). |
| `engie_pro_easy_fixed` | Engie Easy Fixed (pro) | fixed | V, W, B | GREEN, F, `segment=P`. 12-month in every region, including Brussels. |
| `engie_pro_easy_variable` | Engie Easy Variable (pro) | variable | V, W, B | GREEN, I, `segment=P`. GREY before October 2025 (see `recoloured` below). |
| `engie_pro_direct_online` | Engie Direct Online (pro) | variable | V, W, B | GREY, I, `segment=P`, where the residential card is GREEN. 12-month in every region. Called Direct up to November 2025 (see `renamed` below). Prices the green option (`green_option`). |
| `engie_pro_dynamic` | Engie Dynamic (pro) | dynamic | V, W, B | GREY, I, `segment=P`. Formula not grossed at parse time (the card is ex-VAT throughout). |
| `engie_pro_empower_fixed` | Engie Empower Fixed (pro) | fixed | V, W, B | GREEN, F, `segment=P`. |
| `engie_pro_empower_variable` | Engie Empower Variable (pro) | variable | V, W, B | GREEN, I, `segment=P`. |
| `engie_pro_empower_flextime` | Engie Empower Flextime (pro) | tou | V, W, B | GREEN, I, `segment=P`. Same PDF as the pro Empower Variable; month-indexed like the residential edition. |
| `engie_pro_flow` | Engie Flow (pro) | variable | V, W, B | GREEN, I, `segment=P`. 24-month in every region, including Brussels, since January 2025, 12 before (see `renumbered` below). GREY before October 2025 (see `recoloured` below). |
| `engie_pro_empty_house` | Engie Empty House (pro) | variable | V, W, B | GREY, I, `segment=P`. Bills the professional energy-fund row, not `sans domicile`. Duration slug `36` since November 2026, `00` before, like the residential card. |

Region availability is expressed only through the presence of a region letter in
`months_per_region`. Basic Online omits `_B` (`engie.py`), so
`fetch()` raises `ExtractorError("... not available in region ...")` if Brussels
is requested for it (`engie.py`).

Not in the catalogue: Engie's Tarif Social (`E_SOCIAL_R_GREY_C_F_00_<region>_F`).
The social tariff is the CREG's, the same at every supplier, so the social
tariff supplier prices it from the CREG's quarterly card and reads this card
only for the feed-in Engie pays a protected customer
([social.md](social.md)).

### The professional editions

Engie publishes a professional card for every family except Basic Online, at
the same endpoint with `segment=P` and `_P_` in the document
slug (`_slug`, `engie.py`). `_ContractDef.segment` carries it and
`_ContractDef.professional` is derived from it (`engie.py`).

The layout is the residential one; four things differ, and the parser branches
on `professional` for each:

| | residential | professional |
| --- | --- | --- |
| VAT basis | `Prix, 6% de tva comprise`, values VAT-incl, `vat_rate=0.0` | `Prix tva exclue`, values as printed, `vat_rate=0.21` |
| Federal excise | one `Toutes consommations` rate since August 2026 | still a degressive schedule: 0-20.000 / 20.000-50.000 / 50.000-1.000.000 kWh, read into `federal_excise_bands` |
| Energy contribution | folded into the excise, absent from the card | printed (`0,19261` c€/kWh) up to the November 2026 card, absent from December 2026 |
| Flemish energy fund | `Résidentiel (avec domicile)` / `(sans domicile)` | one `Professionnel (basse tension)` row, used by every pro product |
| Injection | `n'est pas soumis à la TVA` | `est soumis à la TVA (21%), sauf si votre entreprise n'est pas assujettie TVA, ou bien si elle en est exemptée`, so `vat_applies=True`, credited as printed |

The dynamic formula is printed *hors TVA* on both. The residential parser
therefore scales it by the parsed 6% multiplier so it matches the rest of that
card; the professional parser leaves it as printed and lets `vat_rate` carry
the 21%, since nothing else on that card is grossed either
(`_vat_multiplier`, `_engie_cards.py`). A professional card that stops printing
`Prix tva exclue` raises rather than silently under-pricing by 21%.

Tier bounds are parsed with `_parse.tier_bound_kwh` rather than `to_float`: the dot in
`20.000` is a thousands separator, and reading it as a decimal point would band
every site into the top tranche.

### Dynamic billing grid

`engie_dynamic` sets `quarter_hourly` on its `DynamicRates` from the index the
card's formula names (`_engie_cards.py`). From the October 2025 card on, Engie
bills the dynamic consumer formula against `eSpot_15`, the Belgian day-ahead EPEX
price for that specific quarter-hour, so the flag is `True` and the integration
keeps the native 15-minute slots rather than aggregating to hourly (`engie.py`,
framework note `_rates.py`). The cards up to September 2025 name the hourly
`eSpot` and carry `False`. A signing-month leg read off one of those still takes
the grid of the card it is spliced onto (`_CohortLegs.energy_on`, `cohort.py`),
so a contract signed before October 2025 keeps its own coefficients and settles
per quarter-hour today. Billing of long-term YTD statistics still collapses to
hourly because Home Assistant only retains hourly long-term statistics.

## Fetch strategy

### `fetch(session, contract_id, region)` (`engie.py`)

1. Look up the contract def by id, raise `unknown Engie contract` on miss
   (`engie.py`).
2. Map `region` to its V/W/B code (`_REGION_TO_CODE`, `engie.py`); raise
   `unknown region` on miss (`engie.py`).
3. Reject regions the contract has no document for (`engie.py`).
4. Build the slug and query URL (`_document_url`, `engie.py`), download and
   extract the PDF text with `fetch_pdf_text` (`_pdf.py`), and delegate to
   `parse_snapshot` with a single-region text map (`engie.py`).

### `probe`: none

`EXTRACTOR` declares no `probe` (`engie.py` has no `probe=` argument, so it
defaults to `None`, `base.py`). Engie's tariff API has no cheap freshness
key: the endpoint always serves "the current month" for a slug with no ETag or
listing to diff. Per the framework contract (`base.py`), a `None` probe means
the coordinator's time-based TTL governs refresh instead.

### `fetch_for_month`: the same endpoint, `monthOffset` months back

The document API's `monthOffset` parameter, which `fetch` pins at 0, counts
months back from the current card, and Engie keeps the run well past two years:
measured on 11 September 2026, offsets 1, 3, 12 and 24 answered the August 2026,
June 2026, September 2025 and September 2024 cards, each parsing whole with this
parser (the September 2024 card carries the old three-area Fluvius table); offset
36 (September 2023) predates the layout and fails, and a negative offset is a 404.
`fetch_for_month` (`engie.py`) therefore addresses a month by its calendar
distance from today, refuses a month ahead of today before sending anything, and
cross-checks the month the card names (`contrats conclus en <mois> <annee>`, the
`FR_MONTHS` tier of `archive_validity_check`; the cards also print a validity
date, which is the authoritative tier). Every failure but a transient one comes back
as `None`, the one-month answer the month cache expects; a timeout, a reset or a
5xx (`is_transient_fetch_error`) is raised, so the month is asked again rather
than cached as absent.

This is what makes a contract start date work on an Engie entry. Until it was
wired the signing-cohort splice had no card to read, so the entry stayed on the
current card whatever date was set, and every past month of the year-to-date was
billed on today's card as a proxy. The docs used to say the API had no accessible
archive; it had one all along, one parameter away.

An EPEXDAM card prints its rates at the PREVIOUS month's index ("la valeur du
EPEXDAM du mois en cours ne sera connue qu'en fin de mois"), and the card after
it names what the month closed at: "derniere valeur du EPEXDAM connue (Septembre
2026: 156,41 EUR/MWh)". So `fetch_for_month` settles a month on that card
(`_settle_on_published_index`, `engie.py`): it reads the next card one offset
closer to today, checks it names the month asked for (`published_index`,
`_engie_cards.py`), and rebuilds every rate with a formula behind it at that index
(`settled_energy` and `settled_injection`, `_settle.py`): mono, bi-hourly, night
circuit, the three Flextime bands and the feed-in credit, with `index_realised`
on the variable and feed-in legs. A keyless entry billed every closed month a
month behind before this, between 3,4 c/kWh under and 2,9 over on Empower
Variable in 2026; the settled rates match the plain monthly mean of the day-ahead
prices to 0,01 c/kWh. The running month has no next card and comes back
`provisional`, and so does a month whose "next card" names an earlier month than
it: that is the month's own card still served, as on the 1st before Engie puts
the new month's card out, so the month is asked again rather than stored as
settled on its estimate. A "next card" naming a later month is not the next card
either and is asked again the same way: filed as settled on their own estimate, 29
August 2026 rows of the card archive took October's card as the next one and kept July's index (15,29
against 17,73 c/kWh on Empower Variable in Wallonia). An ENDEX101 card has nothing
to settle and costs no download.
`EXTRACTOR.settles_on_next_card` is set, so a closed month the card archive caught
live is asked again until it is settled.

Every card is asked under the code of its own month (`_slug`, `engie.py`). Engie
renumbers a product's duration slug when it changes the term, and the document
API files each card under the code it carried that month only. Empty House
became a three-year product in November 2026 ("durée de 3 ans") and moved from
`00` to `36`, residential and pro: on 3 November 2026 the `36` code answered
November at offset 0 and 404 at offsets 1, 2, 3 and 12, while the `00` code
answered 404 at offset 0, October at 1 and November 2025 at 12. A contract that
was renumbered carries `renumbered`, the first month under the new code and the
code each region had before, so `fetch` (today's month), `fetch_for_month` (the
month asked) and the settlement read (the month after it) each pick their own.
October 2026 settles on November's card under `36`. Flow was "FLOW Variable 1 an"
in 2024: on 9 December 2026 its cards from January to December 2024 (offsets 35
to 24) answered under `12` (`36` in Brussels) and 404 under `24` (`48`), and from
January 2025 the other way round, with no month served under both. Flow carries
`renumbered` from January 2025, and December 2024 settles on January's card under
`24`. The pro edition was "FLOW pro Variable 1 an" in 2024 too, served under `12`
in every region, Brussels included, and 404 under `24`, so `engie_pro_flow` carries
`renumbered` from January 2025 as well.

The colour in the code moves the same way. The pro Easy Variable and Flow were grey
products with a green option ("Optez pour une électricité 100 % verte et belge", the
`Option énergie verte(4)` column of the column counts below) up to September 2025, and
green from October 2025. On 9 December 2026 GREY answered every month from December 2023
to September 2025 for both, `12` for Easy Variable and Flow, and `24` for Flow from January 2025 ("FLOW pro
Variable 2 ans", the same prices as "1 an"); GREEN answered 2024 with the same text as
GREY, and none of January to September 2025. Both carry `recoloured`, the first month
under their colour and the colour before it, so a month before October 2025 is asked
under GREY: December 2024 of pro Flow settles on January's card under GREY `24`, and
September 2025 on October's under GREEN `24`. The pro Easy Fixed is GREEN from January
2024 and GREY before it, where GREEN answered 404 for November and December 2023 (checked
9 December 2026); the pro Dynamic,
GREY throughout, answers before October 2025 in Flanders only.

The name moves too. Basic Online and Direct Online were "BASIC Variable 2 ans" and
"DIRECT Variable 1 an" ("3 ans" in Brussels) up to November 2025, the pro Direct Online
as well, and their family in the code was `BASIC` and `DIRECT`. On 31 December 2026 `BASIC` answered January
to November 2025 (offsets 23 to 13) in Flanders and Wallonia and 404 before that, and
`DIRECT` answered back to November 2023 (offset 37, the oldest asked) in every region.
Both gave 404 for December 2025, where the names with "Online" start. The three carry
`renamed`, the first month under their family and the family before it, so November 2025
is asked under the old name and settles on December's card under the new one (issue
#242). The residential Direct carries `recoloured` too, on the dates of the pro cards
above: GREY answers up to September 2025, November in Brussels, and GREEN from February
2024, on the same formulas in every month both serve. The GREEN card of April 2024 names
February's EPEXDAM where the GREY one names March's, which left March 2024 unsettled.
Engie's Basic cards of January to May 2025 leave the "Cotisation sur l'énergie" blank
where its other cards of those months print 0,20417 c€/kWh. They carry
`federal_levies_unread`, so those five months take it from the law and keep the excise they print.

`fetch` takes Home Assistant's date for the same reason the archive does: the card
archive replays a row with the clock on the day it was read, and a card read before the
change is found again at the address it was read from.

### `discover(session)` (`engie.py`)

A best-effort, informational family-level catalog check, not part of the fetch
path. Engie has no list endpoint, so this scrapes `sitemap.xml`
(`_SITEMAP_URL`, `engie.py`) for `/(fr|nl)/<token>-(tarief|faq|contract|...)`
product-page URLs (`_PRODUCT_PAGE_RE`, `engie.py`), maps each token to a
registry family via `_URL_TOKEN_TO_FAMILY` (`engie.py`), and surfaces
unmapped tokens as possible new families. It filters `_NOISE_TOKENS`
(`engie.py`): NL/FR common words like `uw` ("your") and `vragen`
("questions") that match the product-page pattern in non-product marketing pages.
A sitemap fetch failure returns an empty set (`engie.py`); false positives are
tolerated because the output is a catalog hint only.

## Parsing

`parse_snapshot(contract_id, region_texts, source_url)` (`engie.py`) is the pure
parser used by both `fetch()` and the tests. Because the energy formula, injection,
federal excise, and energy contribution are supplier-set or federal and identical
across regions, it reads them from any one region's PDF (`engie.py`). It then
loops over the region texts to gather each region's DSO rows and regional levies
(`engie.py`).

Fields pulled from the card:

| Field | Helper | Notes |
| --- | --- | --- |
| Energy rates | `_extract_energy` (`_engie_cards.py`) | Branches on `TariffKind`; returns Fixed/Variable/Dynamic/TOU rates. |
| Injection | `_extract_injection` (`_engie_cards.py`) | See taxonomy below. |
| Publication month label | `_extract_publication_month` (`_engie_cards.py`) | Anchored on `contrats conclus en <Month> <Year>`. |
| Federal excise | `_extract_federal_excise` (`_engie_overlays.py`) | Flat "Toutes consommations" row when present, else the whole tier table, returned as `federal_excise_bands` beside the 0-3000 kWh rate and blended over the household's volume (a single tier row is one rate); a professional card's three bands are always read whole. The federal scheme folded the energy contribution into the special excise and flattened it on 2026-08-01, so the August card dropped the four-tier table. The energy contribution row went with it and now defaults to 0 rather than raising. |
| Energy contribution | `_extract_energy_contribution` (`_engie_overlays.py`) | Comma-stripped digits reconstructed. `None` where the row is headed without a figure, which sets `federal_levies_unread` on a residential card. |
| Regional renewables | `_extract_consumption_renewables` (`_engie_overlays.py`) | Trailing column of the Consommation row, or its own heading on a card stating the unit on that row. |
| Flemish energy fund | `_extract_energy_fund` (`_engie_overlays.py`) | `avec`/`sans domicile` cases. |
| Walloon connection fee | `_extract_connection_fee` (`engie.py`) | Wallonia only. |
| Flanders DSOs | `_extract_flanders_dsos` (`_engie_overlays.py`) | Digital-meter Fluvius table. |
| Wallonia DSOs | `_extract_wallonia_dsos` (`_engie_overlays.py`) | 9/10-number rows, ORES divergence guard. |
| Brussels DSO | `_extract_brussels_dsos` (`_engie_overlays.py`) | Sibelga row + Brugel OSP table. |
| `valid_until` | `parse_valid_until` (`_validity.py`) | Best-effort validity date. |

### The yearly-fee three-layout problem

Engie prints the yearly subscription fee in three different places
(`_engie_cards.py`):

- Standard cards (Easy / Dynamic / Empty House): the fee sits on the same logical
  row as `Type d'usage`, e.g. `65,00 €/an Type d'usage` (`_engie_cards.py`).
- Empower variants (Variable / Flextime): the fee is the first number on the
  `Prix mensuels` row, just before `Consommation(2)`, and there is no
  `Type d'usage` anchor at all (`_engie_cards.py`).
- The Flemish Empower cards of June 2025, residential and pro, the first with Flextime
  prices: beside its heading, `Redevance fixe(1) 85,00 €/an`.

The parser tries the standard anchor, falls back to the Empower layouts, and
raises `yearly fee row not found` if none matches (`_engie_cards.py`): every
residential Engie card carries a fee, so a miss is layout drift, not a fee-free
product. The standard anchor reads the fee with its `€/an`; the Empower row's fee is
held to the heading over it, `Redevance fixe(1) €/an` (`_FEE_HEADER_RE`, 237
characters ahead of the row at the farthest on the archived cards), and one headed
in another unit, or not at all, is refused: a fee restated a month would read a
twelfth of itself. The apostrophe in `d'usage` is matched as `[©']` because pypdf sometimes
renders the typographic apostrophe as a copyright glyph.

### Consumption row and price-column counts

`_extract_energy` captures the whole `Consommation(2)` row and reads its numbers
(`_engie_cards.py`). The last column is always the regional renewables levy and is
dropped (`_engie_cards.py`); the remaining numbers are the price columns, and their
count selects the layout (`_engie_cards.py`). The row's unit is stated only in the
heading over it, "Prix par kWh (€cent/kWh)" up to December 2025 and "(c€/kWh)" since,
"Prix de consommation par kWh (c€/kWh)" on Empower Flextime (`_ROW_HEADER_RE`), which
every archived card prints within 216 characters ahead of the row. A row headed in
another unit, or not at all, is refused: a price restated in €/kWh would read a
hundredth of itself.

The Flemish Empower cards of June 2025 alone state the unit on the row itself,
`Consommation(2) (c€/kWh) 9,936 11,222 7,812 11,660 8,868 6,657 8,667`, and print the
green energy cost under a heading of its own below the table (`_row_unit`,
`_GREEN_COST_BLOCK_RE`, `_engie_overlays.py`). Such a row holds prices alone, so its last
figure is the exclusive night price, and one that still ends on the green energy cost, or
has none under that heading, is refused. Until these cards were read, June 2025 was priced
on the current card in Flanders (`test_the_first_flemish_empower_card_prices_its_month`).

| Column count | Layout | Meaning |
| --- | --- | --- |
| 4 | `mono | bi-pleines | bi-creuses | excl-nuit` | Standard bi-hourly card. |
| 7 | `mono | bi-pleines | bi-creuses | Flextime pleines | Flextime creuses | Flextime super-creuses | excl-nuit` | Empower Variable card (carries Flextime). |
| 1 | `mono` | Mono-only card (Empty House). |

Prices are divided by 100 (the card prints c€/kWh). Any other count raises
`unexpected price column count` (`_engie_cards.py`).

The pro Easy (fixed and variable) and Flow cards up to September 2025 print one more
column before the renewables one, headed `Option énergie verte(4)`: an optional 100%
Belgian green supply, 1,000 c€/kWh ex VAT from January 2024, 0,500 in December 2023. Those
products were grey then, "Optez pour une électricité 100 % verte et belge", and became
green in October 2025, when the column went. The residential Direct Online did the same,
with the column at 1,060 with VAT, 0,530 in December 2023. The pro Direct Online, grey
throughout, prints it to this day at 1,000. Where that head is printed over the row
(`_GREEN_OPTION_HEAD_RE`, 186 characters ahead at the farthest, within `_HEADER_REACH`),
the column is dropped before counting, so the four tariffs read as on any other card.
Only the pro Direct Online asks the household for it (`resolve_green_option`), so the
others bill without it, as a Dynamic card does for a household that did not take it. Until the reader
dropped it, every one of those cards failed on `unexpected price column count for Engie
variable: 5` (or `fixed: 5`), and the month billed the current card. A head printed over
a row that lost its figure leaves three prices, which is refused
(`test_a_green_option_head_without_its_figure_is_refused`).

On the 7-column Empower card the pricing model only carries mono + bi-horaire +
exclusive-night, so the three Flextime middle columns are skipped for the
non-Flextime variants, and exclusive-night is taken from index 6, not from the
visually-cheapest Flextime super-creuses column (`_engie_cards.py`, test
`test_empower_variable_skips_flextime_tiers` `tests/test_engie.py`).

### Dynamic formula parsing and unit conversion

Dynamic cards print `Formule de prix hors TVA <base> + (<factor> x eSpot_15)`,
and `x eSpot)` up to the September 2025 card, which indexes on the hourly price.
`_FORMULA_RE` takes both and its fifth group records which one the card names.
Before it took the hourly spelling every card up to September 2025 failed with
`could not parse Engie dynamic consumption formula`, so a contract signed then
was priced on the current card's coefficients
(`test_dynamic_card_before_october_2025_reads_hourly_espot`).
`_FORMULA_RE` (`_engie_cards.py`) accepts the full sign class `[SIGN_CHARS]` on both
the base and the factor and routes each through `parse_sign` (`_parse.py`) so a
re-render that swaps a hyphen-minus for a Unicode minus or en-dash does not
silently miss (`_engie_cards.py`). The formula is printed pre-VAT, so factor and
base are scaled by the parsed VAT multiplier (`_engie_cards.py`). The conversion
(`_engie_cards.py`), converting c€/kWh-hors-TVA over EUR/MWh spot into EUR/kWh over
EUR/kWh spot:

```
factor_eur_kwh = factor_pdf * vat * 1000 / 100 = factor_pdf * vat * 10
base_eur_kwh   = base_cents  * vat / 100
```

`test_dynamic_extracts_consumption_formula` (`tests/test_engie.py`) pins the
result (illustrative, April 2026 card printing `0,8702 + (0,1039 x eSpot_15)` at
6% VAT): `factor == 1.10134`, `base == 0.00922412`, `yearly_fixed_fee == 100.7`.
The pinned literal deliberately guards a `1.06` vs `10` unit-swap bug that would
otherwise cancel out (`0.1039 * 10.6 == 0.1039 * 1.06 * 10`).

### Stated units

The conversions hold only on a formula in c€/kWh over an index in €/MWh, which the
formula itself does not say, so the readers check what the card states around it
(`stated_unit`, `_parse.py`) against the spellings the archived cards print:

- Dynamic, both formulas (`_dynamic_unit_problem`): the heading of the column they are
  printed in, "Prix par kWh (€cent/kWh)" up to December 2025 and "(c€/kWh)" from
  January 2026; the sentence under the footnote's copy of each, "Le résultat de cette
  formule est un montant exprimé en c€/kWh"; and "Les cotations eSpot_15 sont exprimées
  en €/MWh" ("eSpot" before October 2025). Another unit, or no heading or index
  sentence, fails the fetch on the consumption formula and leaves the feed-in one out,
  crediting the printed Injection(3) rate.
- EPEXDAM and ENDEX101 formulas (`_index_formulas`): the sentence under each block,
  "Le résultat de ces formules est un montant exprimé en c€/kWh". A block naming
  another unit is not bound, and its leg keeps the printed price, as when no block
  reproduces it. The index needs no sentence of its own: its value is only read with
  "€/MWh" after it (`_INDEX_VALUE_RES`).
  The January 2024 cards write the index "EPEX DAM", with a space, in the formulas
  and in the sentence naming its value; every card since writes "EPEXDAM", and the
  readers take both (`_EPEXDAM`). Read as EPEXDAM only, that month kept the printed
  figures, on December's 69,40 EUR/MWh, rather than settling at January's 78,56.

The result sentence is the only statement of the formula's own unit: the heading gives
the printed prices' unit, which a formula restated in €/MWh would leave true. Every card
for October 2025 on prints it under each formula and block, and none for an earlier
month does, so a missing one is taken only on a card whose month (`contrats conclus en
<mois> <année>`) is before October 2025 (`_result_holds`). On a later card, or one
naming no month, a missing sentence counts as another unit.

### Tax-block parse hurdles

- `_extract_energy_contribution` (`_engie_overlays.py`): Engie's PDF strips the comma,
  so `0,20417` renders as `020417`. The regex matches an optional separator and
  reconstructs the value as `0.<digits>` with a `\d{4,6}` quantifier
  (illustrative parsed value `0.0020417`, test `tests/test_engie.py`).
- `_extract_federal_excise` (`_engie_overlays.py`): the flat `Toutes consommations`
  row, else every `Consommation entre ... kWh` tier row, read as bands; mandatory
  across regions, raises when neither shape is there.
- `_extract_consumption_renewables` (`_engie_overlays.py`): takes the last number on
  the Consommation row as the regional renewable surcharge (Flanders cogen +
  green, Wallonia green contribution, or Brussels green levy). Mandatory in every
  region (source comment `~1.5-3 c€/kWh`); raises on miss so a levy is never
  silently dropped.
- `_extract_green_option` (`_engie_overlays.py`): the Consommation row's last
  number but one under the `Option énergie verte(4)` head (its line broken inside
  the head up to 2025, its words joined by pypdf 6.20), the optional 100% Belgian
  green electricity priced per kWh: on the Dynamic cards 1,060 c€/kWh with VAT
  since January 2024, 0,530 in December 2023, and 1,000 / 0,500 without VAT on the
  pro card; on the pro Direct Online cards 1,000 without VAT. None on a card
  without the head; raises when the row then holds another count than three on a
  Dynamic card, or three, six or nine on a variable one. Read only on the
  contracts flagged `green_option`: the pro Easy and Flow cards up to September
  2025 print the same head, and their option column is only dropped (see the
  column counts above). The household answers whether it took it
  (`CONF_GREEN_OPTION`) and `resolve_green_option` adds it to the base, or to
  every rate and formula base of a variable leg (see `docs/pricing-model.md`).

## Energy formula by TariffKind

| kind | Returned dataclass | How the rates map |
| --- | --- | --- |
| fixed | `FixedRates` via `fixed_or_variable_rates` (`_engie_cards.py`) | `single/peak/offpeak/exclusive_night` from the 4- or 7-column row + `yearly_fixed_fee`. |
| variable | `VariableRates` via `fixed_or_variable_rates` (`_engie_cards.py`) | `current/peak/offpeak/exclusive_night`; monthly-indexed. Reads the `Prix mensuels` row, not the `Prix annuels estimés` row (see quirks). |
| dynamic | `DynamicRates` (`_engie_cards.py`) | `factor * eSpot_15 + base`, VAT-scaled, `quarter_hourly=True`; `eSpot` and `False` on the cards up to September 2025. |
| tou | `TimeOfUseRates` (`_engie_cards.py`) | Flextime triplet from columns 4/5/6, `weekend_rule="weekend_no_peak"`, plus `month_indexed` and one `formula_factor_*` / `formula_base_*` pair per band from the `Flextime Heures ...` EPEXDAM rows, bound by the Normal row and held to reproduce each printed slot figure at the card's index (`_band_coefficients`). |

Empower Flextime (`kind="tou"`) is the SMR3-only TOU billing mode of the Empower
Variable product, sharing the same PDF (`engie.py`). It requires the 7-price
Empower row; the parser raises if it is asked for Flextime on a card that does
not carry the triplet (a 4-price row, `_engie_cards.py`). Its weekend rule is
`weekend_no_peak` (peak never applies at weekends; transition/offpeak split is
kept), distinct from the generic CWaPE `weekend_offpeak` default, per the CWaPE
Engie publication (`engie.py`, framework schedule `pricing.py`). A weekday
public holiday bills on the weekday bands: footnote 18 of the card defines the
slots only "du lundi au vendredi" and "du samedi au dimanche", and neither the
card nor the product page names a holiday.

The Walloon cards head the day/night pair, beside "Normal", "Bihoraire / IMPACT
(19) Heures pleines / PIC-MEDIUM | Heures creuses / ECO", and the Empower card
"Bihoraire(17) / Impact(19)" over the same two: an Impact connection pays that
pair by band. Every card with a day/night pair prints it from April 2026, the
professional twins alike; an archived March row of a month-indexed product
reads April's card too, but only to settle March on its index. `_extract_energy`
reads the head (`_IMPACT_PAIR_RE`, `_engie_cards.py`) into
`day_night_under_impact` on the fixed or variable leg,
so a Walloon entry on Tarif Impact is billed the night rate in ECO and the day
rate in PIC and MEDIUM whatever its meter answer, the mono one included
(`_bills_pair`, `pricing.py`). The mono answer used to keep "Normal" in every
band: on the October 2026 cards that billed an evening-weighted 3500 kWh 7 to
11 EUR a year short (Easy Fixed 8,54, Easy Variable 7,92, Direct Online 8,19,
Flow 11,25). The pattern needs the slash, since the Dynamic and Empty House
cards print "(Normal, Bihoraire ou IMPACT)" over their one formula
(`test_the_walloon_column_head_bands_the_pair_whatever_the_meter`,
`tests/test_engie.py`).

The Walloon cards state the same rule in a footnote from November 2024, kept
under the head from April 2026, residential and professional alike: "Si vous
optez pour la structure tarifaire incitative du gestionnaire de réseau, à
partir du 1er janvier 2026, [...] le prix de l'énergie pour l'électricité
consommée pendant les 2 plages horaires les plus chères [...] est égal à celui
du tarif bihoraire heures pleines. Et le prix de l'énergie pour l'électricité
consommée pendant la plage horaire la moins chère [...] est égal à celui du
tarif bihoraire heures creuses." `_extract_energy` reads it too
(`_IMPACT_FOOTNOTE_RE`, `_engie_cards.py`), on a card with a day/night pair
only: Empty House prints it over its one price from October 2024, and Dynamic
over its one formula, a `DynamicRates` with no such flag. The pattern needs
the whole sentence, since the Brussels cards print it from late 2025 for
the "structure tarifaire évoluée" of 2028, which is not Impact. Read on the head
alone, a mono entry was billed "Normal" in every band from January to March
2026, and a contract signed on one of those cards in any month whose own card
did not state the rule either.
The footnote names consumption only, so the feed-in pair of the cards up to
February 2025 keeps its registers
(`test_the_walloon_footnote_bands_the_pair_before_the_head`,
`tests/test_engie.py`). The Walloon cards before November 2024, and every
Flemish and Brussels one, say nothing about Impact and keep the meter's
routing. A contract
signed on one of those Walloon cards is banded from January 2026 all the same,
because the rule is the billed month's card's as much as the signing card's
(`_with_billed_impact_rule`, `cohort_legs.py`).

## DSO overlay coverage

### Flanders (`_extract_flanders_dsos`, `_engie_overlays.py`)

Reads the `Compteur digital` Fluvius table only (the analog table is ignored,
`_engie_overlays.py`). Fluvius distribution rates already include Elia transport
(`incluant déjà les coûts de transport`), so the parser sets `transport=0` and
rolls the full c€/kWh into `distribution_single` (`_engie_overlays.py`, test
`test_dynamic_flanders_dso_includes_transport_in_distribution`
`tests/test_engie.py`). The eight Fluvius sub-areas are mapped through
`_FLANDERS_LABELS` (`_engie_overlays.py`); note the card labels do not match the
canonical keys one-to-one:

| Card label | Canonical key |
| --- | --- |
| FLUVIUS ANTWERPEN | `fluvius_antwerpen` |
| FLUVIUS HALLE-VILVOORDE | `fluvius_halle_vilvoorde` |
| FLUVIUS IMEWO | `fluvius_imewo` |
| FLUVIUS KEMPEN | `fluvius_iveka` |
| FLUVIUS LIMBURG | `fluvius_limburg` |
| FLUVIUS MIDDEN-VLAANDEREN | `fluvius_intergem` |
| FLUVIUS WEST | `fluvius_west` |
| FLUVIUS ZENNE-DIJLE | `fluvius_zenne_dijle` |

Each row yields capacity (`capacity_eur_per_kw_year`), distribution single,
distribution exclusive-night (a lower dedicated night-meter rate), and the
data-management fee (`_engie_overlays.py`). The table prints that fee for the
quarter-hour reading and for the monthly or yearly one (15,14 and 13,95 in 2024,
one figure from 2025): the dynamic and Flextime contracts, which need the
quarter-hour reading, take the first, every other contract the second.

### Wallonia (`_extract_wallonia_dsos`, `_engie_overlays.py`)

Five DSOs mapped via `_WALLONIA_LABELS` (`_engie_overlays.py`): AIEG, AIESH,
`ORES (Brab. Wal.)` -> `ores`, `REGIE DE WAVRE` -> `rew`, `TECTEO - RESA` ->
`resa`. Rows carry 10 numbers on static contracts (with a prosumer column) and 9
on dynamic contracts (the prosumer column is replaced by nothing, since dynamic
SMR3 contracts have no compensation regime; `_engie_overlays.py`, test
`test_dynamic_wallonia_dso_has_separate_transport_no_prosumer`
`tests/test_engie.py`). The last column is always the c€/kWh transport rate,
so it is billed separately (unlike Flanders).

Two gotchas guard this parser:

- Horizontal-whitespace-only matching (`[^\S\n]`, `_engie_overlays.py`): a fix for a
  bug where a greedy match spanned a blank line and pulled the next row's or a
  footnote's leading number into this row, shifting every column right and
  billing transport at a stray value.
- ORES sub-area divergence guard (`_engie_overlays.py`): the card lists ~7 ORES
  sub-areas that are numerically identical today, and only the `Brab. Wal.` row
  is mapped into the single `ores` key. The parser asserts every other ORES
  sub-area row equals the first and raises `ORES sub-area tariffs diverged`
  otherwise, so a future tariff split is caught rather than silently billing
  every ORES customer the Brab. Wal. rate. Test
  `test_wallonia_ores_subarea_divergence_is_fatal` (`tests/test_engie.py`).

A card where no row of that layout reads is read as the one printed before the
Impact bands, up to December 2025 (`_extract_wallonia_2025_dsos`,
`_engie_overlays.py`): seven figures under "Normal | Bihoraire heures pleines |
heures creuses | Exclusif nuit | Activité de mesure (€/an) | Tarif prosumer
(€/kWe/an) | Transport", the dynamic cards six, without the prosumer tariff their
header does not name either. The labels are those cards' own
(`_WALLONIA_2025_LABELS`, `ORES (Brabant Wallon)` for ORES). Each figure is read
as the card prints it, the professional cards' being the residential ones ex VAT.
They mostly agree with Eneco's and OCTA+'s cards of the same month, but not
always: the November and December 2023 cards print AIEG at 7,15 c/kWh and AIESH
at 11,74 where Eneco and OCTA+ print 6,17 and 10,44, and the January 2024 card is
on the 2024 tariffs while theirs are still on 2023's. ORES's sub-areas printed
distribution tariffs of their own until the end of 2023, which one `ores` area
cannot tell apart, so the cards of November and December 2023 leave ORES out
(`ores_sub_areas_split`, `_parse.py`) rather than raise: their energy is what a
contract signed then is billed on
(`test_wallonia_card_before_the_impact_bands_reads_seven_columns`,
`test_dynamic_wallonia_card_before_the_impact_bands_reads_six_columns`,
`test_wallonia_card_with_split_ores_sub_areas_leaves_ores_out`).

### Brussels (`_extract_brussels_dsos`, `_engie_overlays.py`)

Reads the single Sibelga row (`_engie_overlays.py`). Brussels has no separate capacity
charge (capacity is Flanders-only), so the parser folds two flat annual euros,
the metering fee (`Activité de mesure`, column 5) and the Sibelga <=13kVA power
term (column 6), into `data_management_per_year` (`_engie_overlays.py`, test
`test_dynamic_brussels_extracts_sibelga` `tests/test_engie.py`, illustrative
`14.73 + 50.07`). It also parses the Brugel OSP annual-fee table via the shared
`parse_brussels_osp` (`_parse.py`) into `brussels_osp_by_tier`.

## Tax overlay

`parse_snapshot` builds one `TaxOverlay` (`engie.py`):

| Field | Source helper | Region gating |
| --- | --- | --- |
| `federal_excise` | `_extract_federal_excise` | Any PDF (federal). |
| `energy_contribution` | `_extract_energy_contribution` | Any PDF (federal). |
| `flanders_renewables` | `_extract_consumption_renewables` | Flanders text only (`_engie_overlays.py`). |
| `wallonia_renewables` | `_extract_consumption_renewables` | Wallonia text only (`_engie_overlays.py`). |
| `brussels_renewables` | `_extract_consumption_renewables` | Brussels text only (`_engie_overlays.py`). |
| `region_connection_fee` | `_extract_connection_fee` | Wallonia only (`engie.py`). |
| `energy_fund_eur_per_month` | `_extract_energy_fund` | Flanders only (`_engie_overlays.py`). |
| `vat_rate` | hardcoded `0.0` (`engie.py`) | Card is 6% VAT inclusive. |

`vat_rate=0.0` is the "prices are already VAT-incl" convention (`base.py`).
Engie's cards print 6% VAT inclusive (`engie.py`), so the extracted energy /
network / tax numbers are post-VAT and must not be re-scaled; the one exception is
the dynamic formula, which is printed pre-VAT and is scaled locally in
`_extract_energy` (see above). Test `test_dynamic_extracts_taxes_for_every_region`
(`tests/test_engie.py`) asserts `vat_rate == 0.0`.

The Flemish energy fund has two sub-cases (`_extract_energy_fund`,
`_engie_overlays.py`): `Résidentiel (avec domicile)` (0 for most products) and
`Résidentiel (sans domicile)` (a positive fee). The Empty House product is for
vacant homes with no registered domicile, so `parse_snapshot` passes
`sans_domicile=True` for it (`engie.py`) and it bills the `sans domicile`
rate (illustrative `10,07/mo`, tests `test_empty_house_is_mono_only`
`tests/test_engie.py` and `test_energy_fund_selects_domicile_case`
`tests/test_engie.py`). A miss legitimately means "no fund on this card"
outside Flanders, so this helper keeps a silent `0.0` default (`engie.py`),
unlike the mandatory levies which raise.

## Injection

`_extract_injection` (`_engie_cards.py`) produces six shapes of the injection
taxonomy (see [../pricing-model.md](../pricing-model.md)) depending on the
contract:

- Monthly-indicative-only (`current`): the first `Injection(3)` row's first
  column (`_engie_cards.py`, divided by 100). The second `Injection(3)` row is the
  annual estimate ("Prix annuels estimés", the same formulas on the VREG's
  estimated annual index) and is ignored. The fixed contracts carry only this,
  and a register pair up to February 2025 (see below; test
  `test_easy_fixed_extracts_bihourly_rates` `tests/test_engie.py`: `current`
  set, `factor`/`base` None). On those it is the contract's price for the term
  (`fixed_for_term`, issue #177): the card prints no such sentence, but Engie's
  injection conditions (version 202510, art. 7.1) say "Le prix d'injection de
  votre Contrat est toujours du même type (variable ou fixe) que le prix
  d'électricité de votre contrat de fourniture", and art. 7.3.4 moves a
  fixed-term contract's prices only at the end of its term. The flag is read
  off the heading every fixed card prints, Easy and Empower, residential and
  pro, on every archived month since November 2023 ("Prix fixes électricité
  pour les contrats conclus en"), so a signing cohort keeps its own card's
  figure: an Easy Fixed contract signed in August 2026 is credited 3,190
  c€/kWh for the term, not November's 4,635. Empower Fixed is open-ended, so
  Engie may change its prices with two months' notice (art. 7.3.3), which the
  integration does not see, as for its energy price. Tests
  `test_a_fixed_card_fixes_its_feed_in_price_for_the_term`,
  `test_a_fixed_card_without_its_heading_tracks_each_month` and
  `test_a_fixed_cohort_keeps_its_signing_cards_feed_in_price`.
- Forward-indexed (`current` plus `factor` / `base`, `forward_indexed`): both Easy
  Variable editions. Their energy and feed-in formulas read ENDEX101, the ICE Endex
  month-ahead base-load futures averaged over the month BEFORE delivery, and the
  card names its own month's value ("calcule sur la base du parametre ENDEX101 du
  mois = 118,12 EUR/MWh, d'application pour Aout 2026"), so the printed figures
  are the month's own and are billed as printed. The formulas are "valables pour
  tous les contrats conclus en <mois>", so `_extract_energy` and
  `_extract_injection` keep the pairs (`_index_formulas` over ENDEX101, each bound
  by reproducing the printed figure) with the value as `index_realised` on the
  energy leg, and a signing cohort bills its own pairs at each later month's
  value (`_at_forward_index`, `cohort_legs.py`): a static rate, keyed or not, on
  the live tick and every walk. Held on all 147 archived cards from November 2023
  to October 2026, residential and professional, where each pair reproduces its
  printed band at the card's own ENDEX101. A January 2026 signer was otherwise
  billed each month's new-customer price, up to 1,28 c/kWh under its contract
  (`test_easy_variable_carries_its_endex101_formulas`,
  `test_easy_variable_cohort_bills_its_signing_formulas_at_each_months_endex101`,
  `test_an_easy_variable_cohort_is_billed_without_a_key`).
  The cards up to February 2025 carry a register pair as well (below).
- Register pair (`peak` / `offpeak`, `bi_hourly`): the Easy Fixed, Easy Variable
  and Flow cards up to February 2025, residential and pro, print one feed-in
  rate per register under Normal, Bihoraire heures pleines and Bihoraire heures
  creuses: "Injection(3) 6,654 8,059 3,167" on Flow in December 2024, 5,652 /
  6,887 / 2,564 on the pro Easy Variable card of that month. From March 2025 the
  three are equal and the leg is one rate as before. Where the three columns
  differ, columns 2 and 3 become `peak` and `offpeak` and the leg is flagged
  `bi_hourly`, so a two-register meter is credited each register at its own
  rate and a single-register one at the Normal rate; the Normal rate alone used
  to be credited on both registers. The variable cards print a formula per
  register beside the Normal one ("Tarif bihoraire heures pleines = 0,0300 +
  (0,0737 x EPEXDAM)"), bound the way the Flextime pairs are
  (`_band_coefficients`: same block as the Normal row, each pair reproducing its
  register's printed figure at the card's index) onto `factor_peak` /
  `base_peak` and `factor_offpeak` / `base_offpeak`. On EPEXDAM they settle at
  the delivery month's index like the Normal pair (`settled_injection`) and a
  signing cohort keeps them (`_cohort_injection_from_archived`); on ENDEX101 a
  cohort is credited its pairs at each month's printed index. A pair whose
  formulas do not bind is credited as printed. The Easy Variable card of
  October 2024 prints the off-peak figure above the peak one (3,775 / 3,334 /
  4,866) and is read as printed. Every variable residential archive row of
  December 2023 to February 2025 (Easy Variable, Flow) and every variable pro
  card fetched for those months binds its pairs (tests
  `test_cards_up_to_february_2025_credit_each_register_its_own_feed_in`,
  `test_a_card_printing_one_feed_in_rate_three_times_stays_one_rate`,
  `test_a_bi_hourly_meter_is_credited_each_register_on_its_formula`,
  `test_a_cohort_signed_before_march_2025_keeps_its_register_formulas`).
- Month-indexed single band (`current` plus `factor` / `base`, `month_indexed`):
  the other variable products in `_EPEXDAM_INJECTION_CONTRACTS` (Empower
  Variable, Flow, Direct Online, Basic Online, Empty House and their
  professional editions) print one feed-in formula on the monthly EPEXDAM, so
  `current` is last month's figure and the pair re-prices each delivery month on
  its own mean. The coefficients are not VAT-grossed: the formula reproduces the
  printed figure with no 1,06 (test
  `test_empower_variable_injection_is_single_band_but_month_indexed`
  `tests/test_engie.py`).
- Per-slot TOU triplet (`peak`/`transition`/`offpeak`): only for `kind == "tou"`
  when the row has >=6 numbers (`_engie_cards.py`), reading columns 4/5/6. Engie
  Empower Flextime's feed-in tariff varies by slot, so the pricing engine selects
  the slot with the same `tou_slot()` rule as consumption (`pricing.py`). Issue
  #34; test `test_empower_flextime_injection_varies_by_slot`
  (`tests/test_engie.py`). Each slot is also its own EPEXDAM formula
  ("Flextime Heures pleines = 0,0300 + (0,1001 x EPEXDAM)" and siblings), so the
  triplet is last month's figure and the three pairs ride on `factor_peak` /
  `base_peak`, `factor_transition` / `base_transition`, `factor_offpeak` /
  `base_offpeak` with `month_indexed`; `_bake_monthly_injection` resolves them
  on the delivery month's mean each tick and the historical walks do the same
  per month. The single `factor` / `base` stay empty: the Normal pair would be a
  fourth formula nothing reads (`test_flextime_injection_is_a_month_indexed_triplet`).
- Hourly `factor * spot + base`: only for `kind == "dynamic"` when the card
  carries a second BELPEX formula (`_engie_cards.py`). The second `_FORMULA_RE`
  match is the injection formula. Residential injection is VAT-exempt
  (`_rates.py`), so it is not VAT-scaled: `factor = factor_pdf * 10` and
  `base = base_pdf_cents / 100` (`_engie_cards.py`, no `vat` multiplier, contrast the
  consumption path). Test `test_dynamic_extracts_injection_formula`
  (`tests/test_engie.py`): illustrative `-1,3135 + (0,1000 x eSpot_15)` gives
  `factor == 1.0`, `base == -0.013135`, and the indicative `current == 0.09136`
  from the row.

The dynamic injection formula path is deliberately gated on `kind == "dynamic"`
(`_engie_cards.py`): a future indexed or variable card that happens to print a price
formula must not flip the injection taxonomy into a spot factor/base shape. If
none of `current`, `factor`, or `peak` is set, injection is `None`
(`_engie_cards.py`).

No supplier-side PV / prosumer forfait: Engie does not populate
`supplier_prosumer_eur_per_kva_year` (the field stays at its `None` default,
`base.py`). The Wallonia DSO overlay carries the DSO-side
`prosumer_eur_per_kva_year` on static contracts only.

## Quirks and historical bugs (land mines)

- 6% VAT-inclusive convention with a pre-VAT dynamic formula. Everything on the
  card is VAT-incl (`vat_rate=0.0`), except the dynamic formula which is pre-VAT
  and scaled by the parsed multiplier (`engie.py`, `_engie_cards.py`).
- Missing-VAT-phrase fail-loud. `_vat_multiplier` (`_engie_cards.py`) requires the
  `<N>% de tva comprise` phrase and raises `could not parse Engie dynamic VAT
  multiplier` if absent, rather than falling back to the shared helper's 6%
  default and masking a rate/wording change. Test
  `test_dynamic_missing_vat_phrase_is_fatal` (`tests/test_engie.py`).
- Yearly-fee three-layout fallback (standard `Type d'usage`, Empower
  `Prix mensuels`, beside its heading in June 2025), `_engie_cards.py`.
- One PDF, three billing modes. Empower Variable and Empower Flextime share the
  same 7-column card; the parser returns bi-horaire rates for `variable` and the
  Flextime triplet for `tou` from the same row (`_engie_cards.py`).
- `Prix mensuels` vs `Prix annuels estimés`. The variable card prints two
  Consommation rows; the extractor must take the monthly one (the first match),
  because the annual estimate over-bills by ~7% in a falling-price month (test
  `test_easy_variable_uses_monthly_not_annual_estimate` `tests/test_engie.py`).
- Comma-stripped energy contribution (`020417` for `0,20417`), `_engie_overlays.py`.
- Apostrophe glyph drift: `d'usage` matched as `d[©']usage`, `Cotisation sur
  l['©]énergie` (`_engie_cards.py`, `_engie_overlays.py`).
- Flanders distribution includes transport, so `transport=0` there
  (`_engie_overlays.py`); Wallonia and Brussels bill transport as a separate column.
- Wallonia whitespace-only row matching to avoid a column-shift bug
  (`_engie_overlays.py`).
- ORES sub-area divergence guard raises on a future tariff split (`_engie_overlays.py`).
- Brussels folds metering + <=13kVA power term into the DSO fee (`parse_sibelga_row`, `_parse.py`).
- Dynamic Wallonia rows have no prosumer column (9 numbers, not 10),
  `_engie_overlays.py`.
- Tarif Social is priced by the social tariff supplier, which reads Engie's
  social card for its feed-in only ([social.md](social.md)).
- Partial-region resilience: `parse_snapshot` accepts a single-region map so a
  snapshot still builds if Engie's API is down for one region (test
  `test_parse_snapshot_with_partial_regions_still_works` `tests/test_engie.py`).
- A card costs its length. The index formulas (`_INDEX_FORMULA_RES`), the VAT
  phrase (`_VAT_RE`) and the yearly fee are read from where a row, a number or
  a label can start, never from inside a run of blanks or digits, where each
  place of the run was a start of its own and read the rest of it again. The
  dynamic formula's sign (`_FORMULA_RE`), the index values (`_INDEX_VALUE_RES`,
  `_EPEXDAM_NAMED_RE`) and the energy contribution read the blanks around an
  optional sign or separator as one run, and the Empower fee row its line
  break one way. The EPEXDAM value's bracket stops at the next "EPEXDAM
  connue (", the flat excise row at the next heading on its line,
  the digital meter's table runs from its heading to the first end past it
  (`_DIGITAL_HEADING_RE`, `_DIGITAL_END_RE`), and an ORES sub-area's bracket
  stops at the next row's. A crafted card of 100,000 characters takes
  milliseconds where it took seconds to minutes
  (`test_a_crafted_card_is_read_in_time_linear_in_its_length`,
  `test_a_crafted_fee_row_is_read_in_time_linear_in_its_length`,
  `test_a_crafted_row_is_read_in_time_linear_in_its_length`).

## Test fixtures

All fixtures live under `tests/fixtures/` and are April 2026 cards unless the
row names another month (test module docstring `tests/test_engie.py`). The pinned numeric literals in the tests
re-index monthly, so they are frozen snapshots, not forever-facts.

| Fixture | Card variant exercised |
| --- | --- |
| `engie_dynamic_v.pdf` | Dynamic, Flanders (Fluvius DSO table, formula, taxes). |
| `engie_dynamic_w.pdf` | Dynamic, Wallonia (5 DSOs, ORES divergence guard, connection fee). |
| `engie_dynamic_b.pdf` | Dynamic, Brussels (Sibelga row, Brugel OSP, brussels renewables). |
| `engie_dynamic_v_2025-09.pdf` | Dynamic, Flanders, **September 2025**, from `monthOffset`. Both formulas name the hourly `eSpot`, as every card before October 2025 does. |
| `engie_easy_fixed_v.pdf` | Easy Fixed, Flanders (bi-hourly + excl-night, indicative injection). |
| `engie_easy_indexed_v.pdf` | Easy Variable, Flanders (`Prix mensuels` vs annual estimate, ENDEX101 formulas). |
| `engie_easy_indexed_v_2026-08.pdf` | Easy Variable, Flanders, **August 2026**: the month an April 2026 cohort is billed at on April's formulas. |
| `engie_empower_flextime_w.pdf` | Empower Flextime, Wallonia (7-price TOU triplet, per-slot injection). |
| `engie_empower_variable_v.pdf` | Empower Variable, Flanders (7-price row, Flextime columns skipped). |
| `engie_empower_variable_v_2025-06.pdf` | Empower Variable, Flanders, **June 2025**, the first card with Flextime prices, on a layout of its own. |
| `engie_pro_empower_variable_v_2025-06.pdf` | The same card, pro. |
| `engie_basic_v_2025-04.pdf` | Basic Online, Flanders, **April 2025**, under its earlier name ("BASIC Variable 2 ans"), printed at March's EPEXDAM (91,10): the signing card of issue #242. |
| `engie_empty_house_v.pdf` | Empty House, Flanders (mono-only, `sans domicile` energy fund). |
| `engie_empty_house_v_2024-01.pdf` | Empty House, Flanders, **January 2024**, the one card that spells the index "EPEX DAM" (`test_the_january_2024_card_spells_the_index_epex_dam`). |
| `engie_empty_house_w_2026-10.pdf` | Empty House, Wallonia, **October 2026**, the last card under the `00` slug, printed at September's EPEXDAM (156,41). |
| `engie_empty_house_w_2026-11.pdf` | Empty House, Wallonia, **November 2026**, the first under `36` ("durée de 3 ans"), naming October's EPEXDAM (174,40). |
| `engie_flow_w_2024-12.pdf` | Flow, Wallonia, **December 2024**, the last under `12` ("FLOW Variable 1 an"), printed at November's EPEXDAM (108,94). |
| `engie_flow_w_2025-01.pdf` | Flow, Wallonia, **January 2025**, the first under `24`, naming December's EPEXDAM (105,22). |
| `engie_easy_fixed_w_2025-11.pdf` | Easy Fixed, Wallonia, **November 2025**. The seven-column Walloon table printed before the Impact bands. |
| `engie_dynamic_w_2025-12.pdf` | Dynamic, Wallonia, **December 2025**. The same table in six columns, without the prosumer tariff. |
| `engie_easy_fixed_w_2026-08.pdf` | Easy Fixed, Wallonia, **August 2026**: the signing card of issue #177, feed-in 3,190 c€/kWh. |
| `engie_easy_fixed_w_2026-11.pdf` | Easy Fixed, Wallonia, **November 2026**: the card that issue's cohort was wrongly credited on, feed-in 4,635 c€/kWh. |
| `engie_empower_fixed_w_2026-11.pdf` | Empower Fixed, Wallonia, **November 2026** ("durée indéterminée"). |
| `engie_pro_easy_fixed_w_2026-11.pdf` | Easy Fixed pro, Wallonia, **November 2026**. |
| `engie_pro_easy_fixed_b_2025-01.pdf` | Easy Fixed pro, Brussels, **January 2025**, with the `Option énergie verte(4)` column the pro Easy and Flow cards print up to September 2025. |
| `engie_pro_easy_variable_w_2024-12.pdf` | Easy Variable pro, Wallonia, **December 2024**, the same column, ENDEX101 at 99,61. |
| `engie_pro_direct_online_w_2025-12.pdf` | Direct Online pro, Wallonia, **December 2025**, the first under this name ("Direct Online pro Variable 1 an"), printed at November's EPEXDAM (86,19). |
| `engie_pro_direct_online_w_2026-12.pdf` | Direct Online pro, Wallonia, **December 2026**, printed at November's EPEXDAM (232,86), with the `Option énergie verte(4)` column. |
| `engie_pro_flow_w_2024-11.pdf` | Flow pro, Wallonia, **November 2024**, under `12` ("FLOW pro Variable 1 an"), printed at October's EPEXDAM (77,89). |
| `engie_pro_flow_w_2024-12.pdf` | Flow pro, Wallonia, **December 2024**, under `12`, naming November's EPEXDAM (108,94). |
| `engie_pro_flow_w_2025-01.pdf` | Flow pro, Wallonia, **January 2025**, under GREY `24` ("FLOW pro Variable 2 ans"), naming December's EPEXDAM (105,22). |

## When the card changes, look here

If Engie re-renders its cards and the extractor breaks, inspect these functions in
likely-to-break order:

1. `_extract_energy` (`_engie_cards.py`): the yearly-fee anchors, the
   `Consommation(2)` column-count branches (4 / 7 / 1, after a green option
   column is dropped), and the c€/kWh division.
   Most layout drift surfaces here first (`yearly fee row not found`,
   `unexpected price column count`, `could not parse ... consumption block`).
   A Walloon mono entry on Tarif Impact billed "Normal" in every band means
   `_IMPACT_PAIR_RE` no longer reads the pair's head, or on a card before
   April 2026 `_IMPACT_FOOTNOTE_RE` its footnote.
2. `_FORMULA_RE` and `_vat_multiplier` (`_engie_cards.py`): dynamic
   formula punctuation (sign chars, `eSpot_15` / `eSpot` token) and the mandatory VAT
   phrase. "dynamic consumption formula priced in", "stated to give" or "on eSpot in"
   comes from `_dynamic_unit_problem`: the card restated a unit or reworded one of the
   statements in [Stated units](#stated-units). The same change leaves a Dynamic
   feed-in, or an EPEXDAM or ENDEX101 leg, on its printed rate.
3. `_extract_injection` (`_engie_cards.py`): the `Injection(3)` row column order,
   the register pair of the cards up to February 2025 and the second-formula gate
   for dynamic.
4. DSO row parsers (`_extract_flanders_dsos` `_engie_overlays.py`,
   `_extract_wallonia_dsos` `_engie_overlays.py`, `_extract_brussels_dsos`
   `_engie_overlays.py`): the DSO-label-to-key maps, the digital-meter block boundary,
   the Wallonia 9/10-number split and ORES guard, and the Sibelga column order.
5. The tax helpers (`_extract_federal_excise`, `_extract_energy_contribution`,
   `_extract_consumption_renewables`, `_extract_energy_fund`,
   `_extract_connection_fee`): if a levy anchor phrase is reworded, the mandatory
   ones raise and the optional energy fund silently defaults.
6. The slug builder / URL (`_slug` `engie.py`, `_document_url`
   `engie.py`): if Engie changes its `DOC_CODE` scheme or API path, `fetch()`
   404s before parsing ever runs; `discover()` / `_URL_TOKEN_TO_FAMILY`
   (`engie.py`) will flag a new product family.
