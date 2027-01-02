# Provider: eneco

This document is the maintenance reference for the Eneco extractor
(`providers/eneco.py`, its network and tax readers in `providers/_eneco_overlays.py`,
the indices a month settles on in `providers/_eneco_index.py`, its feed-in reader in
`providers/_eneco_feed_in.py`, the units it holds a formula to in `providers/_eneco_units.py`,
the cards of one region in `providers/_eneco_sheets.py`).
Eneco publishes one VAT-inclusive PDF tariff card per
electricity contract on its own CDN, with the current URL advertised on a public
listing page whose issue number rotates monthly. The extractor scrapes that
listing to resolve the live PDF, downloads it, and parses the energy formula, the
Flanders (Fluvius) and Wallonia DSO overlays, the federal and regional tax block,
and the injection block into a `SupplierSnapshot`. This page maps every parse
helper to the card region it reads, and flags the historical bugs whose fixes the
code still guards against. Read the source alongside it: the test module
(`tests/test_eneco.py`) pins the expected parse output against real fixtures and is
the ground truth for what the extractor must produce.

Related reading:

- [../provider-framework.md](../provider-framework.md): the `SupplierExtractor`
  protocol, the shared dataclasses (`FixedRates`, `VariableRates`, `DynamicRates`,
  `DsoOverlay`, `TaxOverlay`, `InjectionRates`), and the PDF helpers in `_pdf.py`.
- [../pricing-model.md](../pricing-model.md): how `compute_breakdown` consumes the
  snapshot (energy formula, network overlay, taxes, injection credit).

## Overview

| Field | Value | Source |
| --- | --- | --- |
| Extractor id | `eneco` | `eneco.py` |
| Label | `Eneco` | `eneco.py` |
| Regions served | Flanders and Wallonia (no Brussels) | `eneco.py`, module docstring `eneco.py` |
| Publication | one PDF per contract on the Eneco CDN; since January 2027 one per region, and one for its feed-in | `eneco.py`, `_eneco_sheets.py` |
| VAT convention | prices are VAT-inclusive (6 %), so `TaxOverlay.vat_rate = 0.0` | `eneco.py` |
| Probe | listing scrape returning the resolved PDF URL | `eneco.py` |
| Archive | per-month issues kept on the CDN, resolved by volume walk | `eneco.py` |

### Cards from January 2027

Each region has its own card, and each card a feed-in card beside it:

| Issue | Card |
| --- | --- |
| `112701` | consumption in Flanders |
| `112701i` | feed-in in Flanders |
| `212701` | consumption in Wallonia |
| `212701i` | feed-in in Wallonia |

The first digit, 0 until then, is the region's. `_resolve_url` takes the region's two
links off the listing and `_archived_card` builds the two names. `require_sheet`
refuses a card that is not the region's or not the right one of the two, and
`sheet_injection` a feed-in card of another product or month.

- **The green cost is inside the price**, and no sentence says so. Every product costs
  1,15 c/kWh more in Wallonia (21,29 against 20,14 on Flex, 1,085 before VAT in its
  formula), which is the 2,66 the Walloon card prints among its levies less the 1,51
  December's card printed for Flanders. In Wallonia the 2,66 is taken out of the price
  and billed beside it (`renewables_signed`). The Flemish card prints no figure, so
  the price keeps it (`renewables_in_energy`), and a contract signed before pays
  December's 1,51 beside its own price.
- **The index is Belpex-AVG-M**, the plain mean of the month's day-ahead prices, for the
  consumption of Flex and Flex One and for every monthly feed-in credit. A contract
  signed before keeps its formula on Belpex-RLP-M.
- **The card's own value of it is not what the month closed at.** January's cards name
  236,21 €/MWh for December 2026, the mean of its first 18 days: the month closed at
  183,41. They no longer name Belpex-RLP-M at all. So from December 2026 on a closed
  month settles on Eneco's list of its indices instead of the next card
  (`settle_on_document`, `_eneco_index.py`): Belpex-RLP-M for a price on it, and the
  plain mean, its "Belpex - Injectie" column, for the rest. Until the month is listed
  it stays on the printed estimate, `provisional`.
- **The Walloon card prints replaced network prices** for ORES (12,33 c/kWh single, 89,58
  EUR/kVA for a prosumer) and AIEG (11,10, 82,43 and 20,43 a year of data management):
  the 2027 grids the CWaPE published in 2025. Those of 10 December 2026, which replace
  them, come to 13,41 and 98,78, and 11,60, 87,09 and 18,39 with VAT. Its other three
  areas match. So a Walloon card from 2027 on names the year before's network
  (`network_year`) and a home there is billed the grid once it is read, the card's row
  until then (`network_year.py`).
- The Flemish card prints no Walloon row and the Walloon one no Flemish row. The
  standing charge is owed by the day, with no minimum.

`tests/test_eneco_2027.py` holds them to the real cards.

`EXTRACTOR.regions()` (the union over its contracts, `base.py`) is
`{flanders, wallonia}`, and every contract covers both regions (see the contracts table).
Brussels (Sibelga) is never served, so
`TaxOverlay.brussels_renewables` stays 0 and no Sibelga overlay is emitted.

### Source URL pattern

Cards live under a fixed CDN base with a rotating 6-digit issue number
(`eneco.py`):

```
https://cdn.eneco.be/downloads/nl/general/tk/BC_032_<ISSUE>_NL_ENECO_POWER_<NAME>.pdf
```

`<NAME>` is the product slug (`FIX`, `FIX_ONE`, `FLEX`, `FLEX_ONE`, `DYNAMIC`,
`eneco.py`).
`<ISSUE>` is `<VOL><YY><MM>`: a 2-digit volume (usually `01`, higher on re-issues)
followed by the 2-digit year and month. Stale issues stay served, so the live URL
is never hardcoded; it is resolved from the listing page (`eneco.py`):

```
https://eneco.be/nl/elektriciteit-gas/tariefkaarten
```

## Contracts

| id | label | kind | regions | source line |
| --- | --- | --- | --- | --- |
| `power_fix` | Eneco Zon & Wind Vast (withdrawn 2026-10-30) | `fixed` | flanders, wallonia | `eneco.py` |
| `power_fix_one` | Eneco Zon & Wind Fix One | `fixed` | flanders, wallonia | `eneco.py` |
| `power_flex` | Eneco Zon & Wind Flex | `variable` | flanders, wallonia | `eneco.py` |
| `power_flex_one` | Eneco Zon & Wind Flex One | `variable` | flanders, wallonia | `eneco.py` |
| `power_dynamic` | Eneco Zon & Wind Dynamisch | `dynamic` | flanders, wallonia | `eneco.py` |

Flex and Flex One carry `month_indexed_energy`, the registry twin of the parsed
`month_indexed`, which offers the optional ENTSO-E key on every solar regime.

Notes:

- **Power Fix** is a fixed contract with a single rate plus a bi-hourly (day /
  night) split and a dedicated exclusive-night circuit rate (`_extract_fixed`,
  `eneco.py`).
- **Power Fix One** is the one-year fixed card, first listed in October 2026
  ("een contract van bepaalde duur met een looptijd van 1 jaar"). Same layout and
  the same 65,00 EUR yearly fee as Fix, priced apart from it (21,69 against
  22,10 c/kWh mono on the October cards), and the same monthly Belpex-injectie
  credit. It parses on `_extract_fixed`; `_resolve_url` anchors each slug on
  `.pdf`, so `FIX` never resolves to `FIX_ONE`.
- **Power Flex** is a variable (monthly-indexed) contract: the card prints the
  current month's effective rate and a monthly Belpex indexation formula
  (`_extract_variable`, `eneco.py`).
- **Power Flex One** is the second variable card, and a distinct SKU rather
  than a relabel: its own text sells a "contract van 1 jaar" against Flex's
  "contract van onbepaalde duur". Same layout and the same 0,102 factor; its
  base and yearly fee are its own and are read off each card. On the September
  2026 cards it had the same 65,00 EUR fee on a lower base (1,462 against
  3,001), pricing 15,98 c/kWh against Flex's 17,61, so a Flex One household
  billed on Flex overpaid 57,05 EUR a year at 3500 kWh; the October cards print
  a 50,00 EUR fee on a 0,371 base against Flex's 65,00 and 2,986. It parses on
  Flex's own energy block, so only the dispatch in `_extract_energy` knows the
  difference.
- **Power Dynamic** is an hourly dynamic contract indexed on the hourly spot
  (Belpex-H). Until September 2026 it was sold in Flanders only (*"beschikbaar in
  Vlaanderen"*) and its Walloon DSO rows were reference only. The October 2026 card
  sells it in both regions, *"enkel beschikbaar in Vlaanderen en Wallonië, en enkel
  indien u beschikt over een digitale meter en meetregime SMR3"*, and the French card
  says the same (*"uniquement disponible en Flandre et en Wallonie"*), so it is offered
  in Wallonia too (`test_every_contract_is_offered_in_both_regions`,
  `tests/test_eneco.py`). Its Walloon rows print seven figures with no Tarif Impact
  triplet, so a Walloon entry on the Impact network mode is billed the bi-horaire
  distribution rates, and the `impact_rates_missing` repair says so. From January 2027
  on it is billed the three bands of the CWaPE's grid once that is read, and the repair
  clears.
- `DynamicRates.quarter_hourly` is left at its default `False` (`_extract_dynamic`
  returns a `DynamicRates` without setting it, `eneco.py`). Eneco Dynamic
  bills per clock hour, so the integration aggregates the ENTSO-E 15-minute curve
  to hourly (`_rates.py`).
- Fix, Fix One, Flex and Flex One all set `spot_indexed_injection` (`_rates.py`), so the
  flow offers them the ENTSO-E key their month-indexed credit needs; Power
  Dynamic leaves it `False` because its energy leg collects the key already.
  This bullet claimed the opposite ("it stays `False` on all three") for as long
  as the flag had been set, which is the same false claim the closing paragraph
  of the injection section carried.

## Fetch strategy

### `fetch` (current card)

`fetch` (`eneco.py`) validates the contract id, scrapes the listing,
resolves the live PDF URL, downloads and extracts its text, then delegates to
`parse_snapshot`. One PDF per contract still covers every region the contract is
sold in up to December 2026, so `region` did not select the card; it is forwarded into the parse
(`eneco.py`) and reaches the tax overlay alone (`eneco.py`), where it
gates the Flemish energy fund out of Wallonia (`eneco.py`).

```
fetch(session, contract_id, region)
  |-> _fetch_listing            GET the tariefkaarten HTML  (eneco.py)
  |-> _resolve_url              regex the live PDF URL      (eneco.py)
  |-> fetch_pdf_text            download + pypdf text       (_pdf.py)
  '-> parse_snapshot            build the SupplierSnapshot  (eneco.py)
```

`_resolve_url` (`eneco.py`) accepts either a full href
(`https://.../BC_..._NL_ENECO_POWER_FLEX.pdf`) or a bare filename in the listing
HTML, reconstructing the absolute URL from `_BASE_URL` when only the filename is
present. It keeps the first match: the listing only advertises one issue at a
time, but the single-shot search defends against a future duplicate silently
selecting a stale revision. A full href is looked for one run of the page at a
time, a run being what lies between blanks, quotes and angle brackets, and from
that run's first scheme only, which reaches every file a later scheme could: a
page of schemes with no file after them is read once rather than to its end from
each. A full href off `_CARD_HOSTS` (`eneco.py`) is passed over (`on_hosts`,
`_links.py`), so a card name only it carries is read as a bare filename, on
`_BASE_URL`: every card in the archive and on the listing on 2026-11-06 came
from `cdn.eneco.be`.

Zon & Wind Vast left the listing on 30 October 2026, Fix One being the fixed
product sold since, and is withdrawn from that day (`_WITHDRAWN`,
`Contract.withdrawn`): the picker still offers it, marked †, to a household
whose contract runs on it, and the catalog baseline leaves it out, which reads
its return as new. Off the listing, `fetch` asks for this month's first issue by
name: the October card until October ends, then the CDN's 404, which the
coordinator takes for the end of a withdrawn product's cards and keeps the last
one rather than reporting a broken layout. Its past issues are built off the CDN
as for any product. Its October card is the last, so no card of its own names
the Belpex-injectie October settles at: that month's feed-in is settled on
Fix One's November card instead (`_SUCCESSORS`, see `fetch_for_month` below).

### `probe` (freshness)

`probe` (`eneco.py`) returns the resolved current PDF URL as the freshness
key. A header-only (HEAD) probe is unusable here because the listing returns a
per-request ETag under `Cache-Control: no-store` (`eneco.py`). Because the
issue number is embedded in the filename and rotates monthly, the URL itself is
the freshness signal: when it changes, the coordinator refetches. Any
`ExtractorError` while scraping the listing is swallowed and returns `None`, in
which case the coordinator's time-based TTL takes over.

### `fetch_for_month` (historical billing)

`fetch_for_month` (`eneco.py`) supports the time-correct yearly-cost flow
by fetching the card that was in force for a past `(year, month)`. The CDN keeps
every monthly issue indefinitely, so the archive is real (not overwrite-in-place).
The URL is reconstructed directly from the pattern rather than scraped:

```
BC_032_<VOL><YY><MM>_NL_ENECO_POWER_<slug>.pdf
```

For the requested month it walks volumes `01`..`05` (`eneco.py`). For each
candidate:

1. `head_or_raise` HEAD-probes the URL first (`eneco.py`). A missing
   volume returns inside the 10 s HEAD budget instead of stalling on the 30 s GET
   timeout, dropping worst-case missing-month latency from `5 x 30s` to about
   `5 x 10s` under sustained CDN issues. A 404 skips the volume; a timeout, a
   reset or a 5xx is raised, since it says nothing about the volume and the
   month cache would otherwise hold the month as one with no archive. The probe
   used to go through `head_freshness_key`, which folds both into `None`.
2. `fetch_pdf_text` downloads and extracts; an `ExtractorError` skips the volume
   under the same rule (`eneco.py`).
3. `parse_snapshot` parses; an `ExtractorError` skips the volume
   (`eneco.py`).
4. `archive_validity_check` (`_validity.py`) confirms the snapshot actually
   covers `year_month`, passing the Dutch month names (`month_names=NL_MONTHS`,
   `_pdf.py`). This
   guards against the CDN silently substituting the current card at a historical
   URL: when `valid_until` parses, it must fall in the requested month; when it is
   missing, a textual mention of the month is required.

Returns `None` when no volume in the range yields a covering snapshot
(`eneco.py`) or when the contract id is unknown (`eneco.py`); the
coordinator then falls back to the current snapshot as a proxy. This behaviour is
pinned by `test_fetch_for_month_*` (`tests/test_eneco.py`): a match
returns the snapshot, a validity mismatch returns `None`, a 404 for every volume
returns `None`, an unknown contract returns `None` rather than raising, and a
Walloon caller gets the Flemish energy fund zeroed on the archived card too.

5. For a Flex or Flex One month, `_settle_on_published_index` then fetches the
   card of the month AFTER through the same walk and reads `published_index` off
   it: the footnote "laatst gekende waarde van Belpex-RLP-M (08/2026:
   €133,4366/MWh)" names the requested month and the value it settled at. The
   archived month's `current` becomes its own formula at that value and
   `VariableRates.index_realised` records it, since the figure the card itself
   printed is the formula at the month BEFORE (measured in 2026: 1,50 c/kWh over
   in April, 2,50 under in June). The feed-in leg of every card but Dynamic,
   Fix and Fix One included, settles from the same next card on its own
   footnote, "Belpex-injectie (08/2026: €129,3186/MWh)", and plain "Belpex
   (12/2023: €69,4009/MWh)" up to the April 2024 card, which is the
   indexation document's Belpex - Injectie (69,40, where its Belpex column
   holds 82,33): `published_injection_index` (`_eneco_index.py`) reads either
   on the feed-in page alone, after its `AFNAME EN INJECTIE` heading, so the
   consumption page's Belpex-RLP-M is never taken for it. Read as
   `Belpex-injectie` only, no month's feed-in up to March 2024 settled, the
   card archive's December 2023 to March 2024 among them: December credited
   the printed 4,77 c/kWh where it settles at 3,14.
   `settled_injection` rebuilds `current` from the month's own coefficients
   and records `InjectionRates.index_realised` (measured in 2026: 1,87 c/kWh
   over to 2,28 under the printed credit). When the next card is not published yet
   the estimates stand and the snapshot is returned `provisional=True`, so the
   monthly cache re-asks after its TTL. So it is while either footnote on the
   next card names an earlier month than the one settled, the leg whose
   footnote names it settling all the same: such a card was printed before
   the month closed and can be uploaded again under its name. November 2026's
   was, on September's figures on 1 November and on October's by the next
   day, and settled on the first upload October was filed in the card
   archive as printed, 20,78 against 22,76 c/kWh on Flex and a 9,04 against
   10,41 c/kWh credit. Provisional, the month is filed nowhere as settled: the
   card archive keeps what it holds for it, if anything, and asks again on its
   next run. A footnote naming a later month settles nothing and is not asked
   again, as one naming no month: that card was printed once that month had
   closed as well and will not name the one settled, and asked for good the
   month would never be filed. Dynamic asks for no next card: its energy and
   feed-in both follow the hourly Belpex-H. A withdrawn product's last month
   has no next card of its own, and is settled on the card of the product
   sold in its place (`_SUCCESSORS`): Zon & Wind Vast's October 2026 on Fix
   One's November card. Every card of a month names the same Belpex-injectie,
   on all 37 months the card archive held on 7 December 2026, and Eneco's
   indexation document lists one (174,19 for October 2026, which the November
   cards print as 174,1942). The month is still credited at the Vast card's
   own formula, 0,077 x 174,1942 - 3 = 10,41 c/kWh where it printed 9,04;
   left waiting for a Vast card of November that never came, it was asked
   again every day and never settled.
   `test_published_index_is_the_index_the_printed_price_was_computed_at` proves
   the footnote on five cards, `test_fetch_for_month_settles_a_closed_month_on_the_next_cards_index`
   the settlement of August 2026 on the September card,
   `test_fetch_for_month_settles_a_fixed_cards_feed_in_on_the_next_card` a
   Fix month's credit,
   `test_a_next_card_printed_before_the_month_closed_leaves_it_provisional`
   October 2026 on both uploads, and
   `test_a_withdrawn_products_last_month_settles_on_its_successors_card`
   Vast's October 2026.

6. A quarterly card (before April 2023, see Energy formula per kind) is
   settled on no month's footnote. Eneco still bills a contract signed on one
   on that card's formula at the delivery quarter's Belpex-RLP, which no later
   card prints. Its indexation document lists it, one row per month beside
   Belpex-RLP-M and Belpex - Injectie, left out until the quarter is over
   (`indexatieparameters-elek.pdf`, with the months before 2024 in
   `indexatieparameters-elek-oud.pdf`). `published_quarters`
   (`_eneco_index.py`) reads both, only rows with a figure in every column,
   and is the extractor's `quarter_indices`. The cohort takes each month's
   value off it (`quarter_indices.py`) where the month's own Belpex-RLP-M on
   the list lies within 5 % of the one the month's card footnotes, which ties
   the list to the card's "€/MWh". The January 2026 card footnotes December
   2025's Belpex-RLP-M and Belpex-injectie the other way round from the
   document (85,3520 and 87,1650 against 87,16 and 85,35); the other 34
   months archived from November 2023 to September 2026 agree to the
   rounding. A quarter not listed yet bills as any running quarter: with a
   key on its RLP-weighted mean to date, without one on the month card's
   printed rate with the signing card's standing charge.
   `test_a_contract_on_a_quarterly_card_bills_each_month_on_its_quarter`
   reproduces a 2025 bill on the October 2022 card month by month.

### `discover`

`discover` (`eneco.py`) returns the set of `power_<name>` slugs advertised
on the listing, extracted from every `BC_..._NL_ENECO_POWER_<NAME>.pdf` link and
lower-cased to match the registry contract ids. The product token stops at the
next file name it runs into, so names glued together with no `.pdf` after them
are read once.

## Parsing

`parse_snapshot` (`eneco.py`) assembles the snapshot from six extractors.
It is exposed at module level so the tests can drive it with fixture text without
touching the network.

```python
SupplierSnapshot(
    supplier="eneco",
    contract=contract_id,
    energy=_extract_energy(text, contract_id),      # eneco.py
    dsos=_extract_dsos(text),                        # _eneco_overlays.py
    taxes=_extract_taxes(text, region),              # _eneco_overlays.py
    source_url=source_url,
    publication_label=_extract_publication_month(text),  # eneco.py
    valid_until=parse_valid_until(text),             # _pdf.py
    injection=_extract_injection(text, contract_id), # eneco.py
)
```

### The `_NUM` numeric token

The shared numeric token (`_eneco_overlays.py`) is the parsing linchpin. It matches
either a thousands-grouped Belgian number using a non-breaking / thin /
narrow-no-break space (`\xa0`, ` `, ` `), or an ungrouped run of digits
with an optional comma-decimal:

```
_NUM = r"(\d{1,3}(?:[\xa0  ]\d{3})+(?:,\d{1,4})?|\d+(?:[\.,]\d{1,4})?)"
```

Column separators in the PDF are ordinary ASCII spaces, so grouping on the special
spaces is unambiguous. The comment records a historical bug: the previous
`\d{1,3}...` form capped the integer part at three digits, so any value of 1000 or
more (for example a four-digit yearly fee) was truncated to its first `1.xxx` and
mis-parsed. `test_num_parses_thousands_grouped_and_four_digit_values`
(`tests/test_eneco.py`) locks both the NBSP-grouped and ungrouped
four-digit round-trips. In a priced row (`_FIGURE`, `eneco.py`) each figure is
taken whole with the blanks after it, and the row starts at the start of a
number's digits, never inside a run of digits or after the separator of a grouped
number (`_ROW_START`). `_WS` (`_eneco_overlays.py`) matches ASCII whitespace or NBSP
and is used to span line wraps in the tax block. All numeric values are parsed via
`to_float` (`_parse.py`), which strips every Unicode space variant before
swapping comma for dot.

### Publication label and validity

`_extract_publication_month` (`eneco.py`) captures `Tariefkaart <month>
<year>` (for example `mei 2026`). `valid_until` comes from the shared
`parse_valid_until` (`_validity.py`), which reads the "Geldig van ... t.e.m. ..."
line. `test_extracts_valid_until_from_geldig_line` (`tests/test_eneco.py`)
pins April 30 2026 on all three fixtures so the `tomorrow_prices_available` binary
sensor flips off at month end.

### Energy formula per kind

`_extract_energy` (`eneco.py`) dispatches on the contract id.

| kind | helper | fields returned | key anchors |
| --- | --- | --- | --- |
| fixed | `_extract_fixed` (`eneco.py`) | `single`, `peak` (day), `offpeak` (night), `exclusive_night`, `yearly_fixed_fee` | `DAG NACHT` header then five `_NUM` |
| variable | `_extract_variable` (`eneco.py`) | `current`, `yearly_fixed_fee`, `formula`, `formula_factor` / `formula_base`, `month_indexed`, `rlp_indexed` | `(€/jaar)` + `Geschatte jaarprijs`; `Maandprijs`; Belpex formula |
| dynamic | `_extract_dynamic` (`eneco.py`) | `factor`, `base`, `yearly_fixed_fee` | `Enkelvoudige meter`; `(f X BELPEX-H +- base) X vat` |

Fixed (`_extract_fixed`) reads a five-number row (yearly fee, single, day, night,
exclusive-night) after the `DAG NACHT` header, converting the four rates from
cents to EUR/kWh (`/ 100.0`) and keeping the yearly fee in EUR. Illustrative pinned
values from `test_fix_extracts_energy_block` (`tests/test_eneco.py`):
`single = 0.1865`, `peak = 0.2055`, `offpeak = 0.1699`, `exclusive_night = 0.1699`,
`yearly_fixed_fee = 65.0`.

Every card says of the yearly fee that it is "forfaitair en integraal verschuldigd vanaf
levering tenzij de wetgeving beperkingen oplegt", and names no term. `_minimum_fee`
(`eneco.py`) reads it as Eneco's page on its prices explains it: a new customer who leaves
owes the first year of a fixed product and six months of any other, the most the law lets a
variable contract charge (`minimum_fee`, [the pricing
model](../pricing-model.md#the-standing-charge-of-a-contract-left-early)).

Variable (`_extract_variable`) anchors the yearly fee on the `(€/jaar)` header and
the `Geschatte jaarprijs` row rather than counting newlines. The comment records
the reason (`eneco.py`): a single extra header line on a future card broke
the earlier rigid four-newline skip and took Power Flex offline.
`test_flex_yearly_fee_survives_extra_header_line` (`tests/test_eneco.py`)
injects an extra header line to guard the anchor. The current rate is the first of
four numbers before `Maandprijs`; the formula string accepts any sign character
between the Belpex factor and the base (`SIGN_CHARS`, `_parse.py`) so a polarity
flip does not drop the display string. Illustrative:
`current = 0.1390`, `yearly_fixed_fee = 65.0`
(`test_flex_extracts_current_monthly_rate`, `tests/test_eneco.py`).

The formula's coefficients are parsed to the EUR/kWh basis (`x 10` on the
factor, `/ 100` on the base, both times the card's VAT multiplier) and the card
is flagged `month_indexed` and `rlp_indexed`: Belpex-RLP-M is, in Eneco's own
words, the RLP-weighted mean of the DELIVERY month's Belpex quotations, known
only at month end, and the printed Maandprijs is the formula at the PREVIOUS
month's value. With an ENTSO-E key the coordinator therefore re-prices the
running month on its RLP-weighted mean to date (Synergrid's profile,
`synergrid_rlp.fetch_rlp_blends`), which is also how Eneco settles a bill that
falls inside a month, and each closed month on the value the next card publishes
(see `fetch_for_month` above). The injection leg stays on the plain mean:
Belpex-injectie is the arithmetic one. `test_flex_is_month_indexed_on_the_rlp_weighted_mean`
pins the flags and the re-price.

Until March 2023 Flex was indexed per quarter, "driemaandelijks ...
geïndexeerd op basis van de indexatieparameter Belpex-RLP", and those cards
print a `Kwartaalprijs` row in place of `Maandprijs` and one formula per meter
register, "(0,1 X BELPEX-RLP + 5,966) X 1,06" single, 6,109 day and 5,849
night and exclusive night on the October 2022 card. When the `Maandprijs` row
is missing, `_extract_quarterly` (`eneco.py`) reads that block: the four
printed rates, the four pairs (each grossed by the multiplier it prints, which
has to be the footer's), the fee on the first line holding a lone figure after
`(€/jaar)`, and the index footnote "Belpex-RLP (3de kwartaal 2022:
€375,9488/MWh)" for its unit (`_QUARTER_UNITS`). The leg is flagged
`quarter_indexed` and `rlp_indexed`, not `month_indexed`, so
`_settle_on_published_index` leaves its energy alone: the next card's footnote
is a month's Belpex-RLP-M, which is not the quarter's Belpex-RLP. The cards of
February 2022 to March 2023 read so (`tests/fixtures/eneco_flex_oct22.pdf`,
`eneco_flex_mar23.pdf`), February's at 21% VAT. January 2022 wraps its
connection fee's label, and the cards before it are on Belpex-S21: all of them
stay unread, so `fetch_for_month` returns None for them.

Every card but Dynamic footnotes its consumption prices since January 2026:
"(*) In het geval u kiest voor het tarief IMPACT (MEDIUM, PIC, ECO) in
Wallonië, wat betreft de prijs van energie, zullen de “ECO”-uren overeenkomen
met de nachturen. De “MEDIUM”- en “PIC”-uren worden beschouwd als daguren."
The rule names no meter, so `parse_snapshot` reads it (`_IMPACT_PAIR_RE`,
`eneco.py`) into `day_night_under_impact` on the Fix and Flex legs, and a
Walloon entry on Tarif Impact is billed the night rate in ECO and the day rate
in PIC and MEDIUM whatever its meter answer, the mono one included
(`_bills_pair`, `pricing.py`). The mono answer used to keep the single rate in
every band: on the October 2026 Fix card, 22,10 against 25,10 and 19,49 c/kWh,
that billed an evening-weighted 3500 kWh 35,88 EUR a year short (from 91,35
over with every kWh in ECO to 105,00 short with none). Flex and Flex One print
one price in every column, so the flag moves nothing there, and a card from
before 2026 says nothing and keeps the meter's routing
(`test_the_impact_footnote_bands_the_pair_whatever_the_meter`,
`tests/test_eneco.py`). A contract signed on such a card is still banded from
January 2026, because the rule is the billed month's card's as much as the
signing card's (`_with_billed_impact_rule`, `cohort_legs.py`): left on the
signing card's silence, a Zon & Wind Vast signed in October 2025 was billed
27,20 EUR a year short at 3500 kWh with a third of it in ECO.

Dynamic (`_extract_dynamic`) captures the full PDF formula including the VAT
multiplier the card actually prints (`eneco.py`): `(f X BELPEX-H +- base)
X vat`. It reads the multiplier from the card (for example `1,06` for 6 % VAT,
`1,21` if Belgium reverts to 21 %) rather than assuming a constant. The unit
conversion (`eneco.py`) turns the PDF's cents-per-kWh-from-EUR-per-MWh form
into the integration's `energy_eur_per_kwh = factor * spot_eur_per_kwh + base`:

```
factor = factor_pdf * vat_mult * 1000 / 100 = factor_pdf * vat_mult * 10
base   = base_cents * vat_mult / 100
```

Illustrative, from `test_dynamic_extracts_factor_and_base`
(`tests/test_eneco.py`): PDF `(0.102 X BELPEX-H + 1) X 1.06` yields
`factor = 1.0812` (`0.102 * 10.6`), `base = 0.0106`, `yearly_fixed_fee = 100.0`.
The literal `1.0812` is pinned deliberately to catch a unit-conversion bug that
would otherwise cancel.

### DSO overlay

`_extract_dsos` (`_eneco_overlays.py`) walks two label maps and emits a `DsoOverlay`
per matched row. Every card prints both regions' tables whichever region it is
read for, and `fetch` refuses a live one missing any of the thirteen areas
rather than adopt it with a hole in it, since an entry on the missing area would
fail every tick until the next good card (`require_every_area`, `_parse.py`).
A past month's card keeps its short table: its energy is what the month and a
contract signed then are billed on, and the month cache bills the missing area
on the nearest card of the same calendar year that prints it (`_with_nearest_area`,
`snapshot_areas.py`).
The running month's card is refused the same way where `fetch_for_month`
reads it (`running_month_short_of_an_area`, `_parse.py`), so the last good
card stands in rather than the month walk dropping the running month.
(`test_a_live_card_missing_an_area_is_refused`, `tests/test_eneco.py`).

Wallonia (`_WALLONIA_LABELS`, `_eneco_overlays.py`), via `_find_wallonia_row`
(`eneco.py`):

| PDF label | canonical key |
| --- | --- |
| AIEG | `aieg` |
| AIESH | `aiesh` |
| ORES (Brabant Wallon) | `ores` |
| REGIE DE WAVRE | `rew` |
| TECTEO RESA | `resa` |
| TECTEO | `resa` |

The cards up to May 2025 print RESA's row as a bare `TECTEO`, too far from
`TECTEO RESA` for the similarity match (`numeric_row`, `_parse.py`), so both
spellings are listed; the figures did not move when the label did.
ORES sub-zones share one rate since 2024, so only the first ORES row encountered
is kept as the canonical `ores` (`eneco.py`, dedup guard at `eneco.py`). The cards
of October 2023 to January 2024 print each sub-zone on a distribution tariff of
its own (Brabant Wallon 8,63 c/kWh, Est 11,46), which one `ores` area cannot tell
apart, so a card whose ORES rows disagree leaves ORES out (`ores_sub_areas_split`,
`_parse.py`) rather than bill every sub-zone on the Brabant Wallon row
(`test_a_card_splitting_the_ores_sub_areas_leaves_ores_out`).
A Wallonia row carries 7 numbers on Power Dynamic or 10 on Power Fix. The optional
middle triplet is the Tarif Impact (CWaPE 3-band) set, and Eneco's column order is
`MEDIUM | PIC | ECO`, which differs from OCTA+ / Bolt (`PIC | MEDIUM | ECO`); the
code maps groups 4/5/6 to `medium`/`pic`/`eco` accordingly (`eneco.py`).
Layout: Enkelvoudig, Dag, Nacht, Uitsl. nacht, `[MEDIUM PIC ECO]`, Transport,
Databeheer (EUR/year), Prosument (EUR/kVA/year). The trailing three columns are
read positionally from the end (`groups[-3:]`), so the optional Impact triplet does
not shift them. Illustrative AIEG values from `test_fix_extracts_dso_overlay`
(`tests/test_eneco.py`): `distribution_single = 0.1087`,
`distribution_peak = 0.1205`, `distribution_offpeak = 0.0666`,
`distribution_exclusive_night = 0.0666`, `transport = 0.0274`,
`data_management_per_year = 19.49`, `prosumer_eur_per_kva_year = 81.04`.

Flanders (`_FLUVIUS_LABELS`, `_eneco_overlays.py`), via `_find_fluvius_row`
(`eneco.py`):

| PDF label | canonical key |
| --- | --- |
| FLUVIUS HALLE VILVOORDE | `fluvius_halle_vilvoorde` |
| FLUVIUS ANTWERPEN | `fluvius_antwerpen` |
| FLUVIUS IMEWO | `fluvius_imewo` |
| FLUVIUS LIMBURG | `fluvius_limburg` |
| FLUVIUS WEST | `fluvius_west` |
| FLUVIUS MIDDEN VLAANDEREN (INTERGEM) | `fluvius_intergem` |
| FLUVIUS KEMPEN (IVEKA) | `fluvius_iveka` |
| FLUVIUS ZENNE DIJLE | `fluvius_zenne_dijle` |

Fluvius rows carry 5 numbers plus two `-` placeholders: Normaal, Uitsl. nacht,
SMR1 databeheer (EUR/year), SMR3 databeheer (EUR/year), Capaciteitstarief
(EUR/kW/year). The lookup is bounded at both ends of the `DIGITALE METER`
section (`eneco.py`): the analogue-meter table below repeats every label
and is the same five figures wide, so nothing else tells the two apart.
Key modelling decisions (`eneco.py`):

- `transport = 0.0`: the Flemish Afnametarief already bundles Elia transmission, so
  no separate transport applies here (same convention as Engie and Luminus
  Flanders rows). The Walloon Transport-kosten column does not apply.
- `distribution_peak` / `distribution_offpeak` are `None`: post-capacity-tariff
  Flemish digital meters bill at a single rate, so no day / night split.
- `distribution_exclusive_night` is column 2 (Uitsl. nacht), the dedicated
  night-circuit rate, distinct from the single day rate.
- `data_management_per_year` is the SMR3 column (the fourth) on Power Dynamic,
  which needs the quarter-hour reading, and the SMR1 column (the third, monthly
  or yearly reading) on every other contract: 15,14 and 13,95 in 2024, one
  figure from 2025. `capacity_eur_per_kw_year` is the fifth.
- `prosumer_eur_per_kva_year` stays `None`: SMR3 connections do not sit under the
  compensation regime (`test_fix_fluvius_has_no_prosumer_rate`,
  `tests/test_eneco.py`).

`test_fix_extracts_all_fluvius_sub_areas` and
`test_fix_fluvius_sub_areas_have_distinct_rates` (`tests/test_eneco.py`)
assert all eight sub-areas are present with materially different rates.
Illustrative Antwerpen values: `distribution_single = 0.0535`,
`distribution_exclusive_night = 0.0481`, `data_management_per_year = 18.92`,
`capacity_eur_per_kw_year = 52.37`.

### Tax overlay

`_extract_taxes` (`_eneco_overlays.py`) builds a `TaxOverlay` with
`vat_rate = 0.0` (prices are already VAT-incl, `eneco.py`). Fields:

| field | source token | line |
| --- | --- | --- |
| `federal_excise` | first number in the "Verbruik tussen 0 en 3.000 kWh" (0 en 20.000 kWh before April 2023, any bound is read) or "Alle verbruik" tier (Tiers are abolished 2026-08-01) | `eneco.py` |
| `federal_excise_bands` | the four "Verbruik tussen" tiers from that one, while they fall by volume (`excise_tier_bands`, `_parse.py`) | `eneco.py` |
| `energy_contribution` | second number in that tier (0.0 default, abolished 2026-08-01) | `eneco.py` |
| `flanders_renewables` | "Bijdrage groene stroom en WKK ... (€cent/kWh)" | `eneco.py` |
| `wallonia_renewables` | "Bijdrage groene stroom Wallonie ... (€cent/kWh)" | `eneco.py` |
| `region_connection_fee` | "Aansluitingsvergoeding elektriciteit ... (€cent/kWh)" | `eneco.py` |
| `energy_fund_eur_per_month` | "Standaard tarief (domicilieadres)", read for Flanders only (0.0 in Wallonia) | `eneco.py` |

The renewables and connection-fee matches anchor on the `(€cent/kWh)` unit token
rather than the first number after the label, because sibling rows carry `(2)(4)`
footnote markers that a lazy `_NUM` would otherwise capture (`_eneco_overlays.py`).
Both regional renewables are populated from every card; the pricing engine selects
the right one per region (`tests/test_eneco.py`). Illustrative values from
`test_fix_extracts_taxes` (`tests/test_eneco.py`):
`federal_excise = 0.050329`, `energy_contribution = 0.002042`,
`flanders_renewables = 0.0152`, `wallonia_renewables = 0.0313`,
`region_connection_fee = 0.00075`.

The excise tier and the Walloon connection fee are the two **fail-loud** anchors: a
regex miss raises `ExtractorError` rather than defaulting to `0.0`
(`eneco.py`). The connection fee is a mandatory all-in
component for Walloon customers with no `live_check` gate, so a silent zero would
under-bill; the renewables, by contrast, are gated in `live_check` and default to
`0.0` when absent. `test_missing_connection_fee_is_fatal`
(`tests/test_eneco.py`) removes the label and asserts the raise.

### Injection

`_extract_injection` (`eneco.py`) is the most delicate block. Layout on
every contract:

```
AFNAME EN INJECTIE [/ VALORISATIE]
 ... [optional 'Zie afname' recap block on Power Dynamic] ...
 INJECTIE
  <c/kWh value(s)> Geschatte jaarprijs
  [<c/kWh value(s)> Maandprijs]           (Fix / Flex only)
  <factor> X BELPEX[-H] [+-] <base> Tariefformule
```

Steps (`eneco.py`):

1. Anchor on the stable `AFNAME EN INJECTIE` prefix (`eneco.py`), then cut the
   section at the next ALL-CAPS heading (`ENERGIEDELEN`, `BELASTINGEN`, ...) so
   unrelated blocks do not pollute the matches (`eneco.py`).
2. Read the monthly indicative (`Maandprijs`), falling back to the yearly estimate
   (`Geschatte jaarprijs`) when no `Maandprijs` prints (`eneco.py`). Both
   patterns use a numeric-prefix-only capture to dodge the `Zie afname Geschatte
   jaarprijs` recap line on Power Dynamic.
3. Only for `power_dynamic`, parse the Belpex-H formula into hourly-spot
   coefficients (`eneco.py`): `factor = factor_pdf * 10`,
   `base = base_cents / 100` (VAT-exempt for residential, so no VAT scaling).

Injection taxonomy (the three-shape rule, `_rates.py`):

- **Power Fix and Power Flex are MONTH-indexed**: the extractor surfaces the
  `Maandprijs` as `current` AND the card's Belpex-injectie coefficients, with
  `month_indexed=True` (`eneco.py`). The flag is what makes surfacing
  them safe: the engine resolves them against the delivery month's mean and
  `_injection_is_spot_formula` refuses them to the per-hour path outright, so
  monthly coefficients can never reach the hourly spot even if the `Maandprijs`
  stops printing. Without them the credit was the printed indicative, which the
  card computes from the LAST KNOWN (previous) month's index: on the August 2026
  card, 6,38 c/kWh against the 8,0649 August settles at, a 20,9% under-credit.
  A closed month is settled on the Belpex-injectie the next card prints (see
  `fetch_for_month` above), so a keyless entry is credited that figure rather
  than the lagged one.
  Illustrative: `current = 0.0476`, `factor = 0.8`, `base = -0.0265`
  (`tests/test_eneco.py`).
- **Power Dynamic is hourly `factor * spot + base`**: it indexes on Belpex-H, so it
  is the only contract that surfaces spot coefficients. Illustrative, from
  `test_dynamic_extracts_injection_rates` (`tests/test_eneco.py`): formula
  `0,1 X BELPEX-H -1,188` yields `factor = 1.0`, `base = -0.01188`, and (no
  `Maandprijs`) `current = 0.0592` from the yearly estimate. The negative base is a
  real Belgian outcome (the producer can pay to inject at low spot), preserved via
  `parse_sign` (`_parse.py`).

No Eneco contract is the spot-indexed-variable shape (Cociter Variable), but
that is not what the flag means: Fix, Fix One, Flex and Flex One all set
`spot_indexed_injection` so the flow offers the key their MONTH-indexed credit
resolves against. Only Power Dynamic leaves it `False`, and only because its
energy leg already makes the key mandatory.

There is no supplier-side prosumer / PV forfait on Eneco cards: the prosumer term
lives only on the Wallonia DSO overlay (`prosumer_eur_per_kva_year`), and
`SupplierSnapshot.supplier_prosumer_eur_per_kva_year` is left `None`.

### Units

Every formula is read as c€/kWh on an index in €/MWh, and the card states
both. The column heading over it states the unit it gives: `VERBRUIK(*)` or
`VERBRUIK` over `(€cent/kWh)` on the first page, on one line as `VASTE
VERGOEDING + VERBRUIK (€cent/kWh)` until June 2025, and `INJECTIE` over
`(€cent/kWh)` on the feed-in page. The footnote naming the index states its
unit with its figure: `Belpex-RLP-M (10/2026: €181,2137/MWh)` for Flex and
Flex One, `Belpex-H (€180,0312/MWh)` for Dynamic, and `Belpex-injectie` (plain
`Belpex` on the Fix and Flex cards up to April 2024's) or Dynamic's second
`Belpex-H` for the feed-in. Every issue from November 2023 to November 2026
spells them `€cent/kWh` and `€<figure>/MWh`, the only spellings accepted
(`_unit_mismatch`, `eneco.py`). The heading alone is not enough: an index
restated in c€/kWh leaves it true, and a feed-in formula such as `0,76 X
BELPEX -3` on it would be read at ten times the credit.

A formula is checked against its own heading rather than the nearest unit,
since until June 2025 the fixed fee's `(€/jaar)` sits between the consumption
heading and the formulas, and against the first footnote naming its index
after it, which for Dynamic's consumption formula never reaches the feed-in's
`Belpex-H`. Under any other unit, or none, the reader does what it does with
a formula that does not match: Flex and Flex One drop the formula and bill the
printed Maandprijs unindexed, Dynamic refuses the card, and every feed-in leg
drops its formula and keeps the printed credit. The footnoted indices a closed
month settles on already require `/MWh` after the figure
(`_INDEX_FOOTNOTE_RE`, `_INJECTION_FOOTNOTE_RE`, `_eneco_index.py`).

## Quirks and historical bugs

- **VAT-inclusive cards**: all prices are 6 % VAT-incl, so `vat_rate = 0.0` and the
  pricing engine does not rescale (`eneco.py`, `base.py`).
  Dynamic is the exception where a VAT multiplier is read from the card and folded
  into `factor` / `base` (`eneco.py`).
- **`AFNAME EN INJECTIE / VALORISATIE` rename (issue #35)**: the July 2026 cards
  dropped the `/ VALORISATIE` suffix from the injection heading. The old anchor
  keyed off that suffix, which zeroed every Eneco injection credit. The anchor now
  keys off the stable `AFNAME EN INJECTIE` prefix (`eneco.py`), guarded by
  `test_injection_survives_valorisatie_suffix_drop` (`tests/test_eneco.py`).
- **`>` bullet before every row label until June 2025**: the cards printed
  `10,67 10,67 10,67 10,67 > Maandprijs`, and the July 2025 redesign dropped the
  bullet. The anchors demanded the bare label, so `fetch_for_month` rejected the
  27 Flex issues from April 2023 to June 2025 outright (their energy block never
  parsed) and `_extract_injection` returned `current=None` on 26 Fix and 23
  Dynamic issues that `archive_validity_check` accepted anyway. Both anchors now
  take the optional `_BULLET` (`eneco.py`), guarded by
  `test_flex_reads_the_bullet_prefixed_archive_card`
  (`tests/test_eneco.py`). 26 of the 27 Flex issues come back: the
  October 2023 card still stops on the federal excise anchor, because its text
  layer splits the anchor word across a line break as `V\nerbruik tussen`. Flex
  issues before April 2023 stay unreadable on purpose: they price a
  `Kwartaalprijs` off the quarterly BELPEX-RLP, not the monthly BELPEX-RLP-M the
  cohort re-price assumes. Widening the anchor also let it reach the injection
  page, which prints the same row shape: on the June 2021 Flex card the only
  four figure `> Maandprijs` row in the document is the injection one, and
  reading it would bill an injection credit as the consumption price.
  `_extract_variable` now reads the consumption side alone (`eneco.py`),
  cutting the text at whichever injection heading the card prints. Measured over
  the 143 archived cards the cut moves no match and drops only that one. It is
  guarded by `test_energy_anchor_does_not_reach_the_injection_page`, which
  reshapes the June 2025 card into the 2021 layout and asserts that
  `parse_snapshot` raises (`tests/test_eneco.py`).
- **An injection row we cannot read is fatal**: a numeric row ending in
  `Maandprijs` or `Geschatte jaarprijs` that neither anchor matched raises rather
  than storing a snapshot with an empty leg (`eneco.py`, guarded at
  `tests/test_eneco.py`). The bullet is why: the archive check passes a
  card whose credit silently went missing, and a keyless entry then credits
  nothing at all for those months. The `Zie afname` recap rows carry the same two
  labels with no figure, so the guard keys on a row that starts with a number.
- **`_NUM` four-digit truncation**: the previous integer-part cap of three digits
  silently truncated any yearly fee of 1000 or more; the token now handles grouped
  and ungrouped four-digit values (`eneco.py`, guarded at
  `tests/test_eneco.py`).
- **Rigid newline skip broke Power Flex**: the variable yearly-fee parser used to
  count a fixed number of header lines; a single extra header line on a future card
  took the product offline. It now anchors on the `(€/jaar)` and
  `Geschatte jaarprijs` tokens (`eneco.py`, guarded at
  `tests/test_eneco.py`).
- **Energiefonds is billed in Flanders only**: the table is headed "Bijdrage
  Energiefonds (Vlaanderen)" but rides on the one card Eneco serves to both
  regions, and `fees.py` bills 12 x the field with no region check of its own
  (`fees.py`). `region` is therefore forwarded to `_extract_taxes`
  (`eneco.py`), which zeroes the field outside Flanders (`eneco.py`);
  both callers pass it, the live card (`eneco.py`) and the archive walk
  (`eneco.py`). Every issue since January 2025 prints 0,00 in the domiciled
  low-voltage cell, so nothing is mis-billed today; the gate is what keeps a
  Walloon entry right the month that changes. Guarded by
  `test_energy_fund_is_flanders_only` (`tests/test_eneco.py`) on the live
  path and `test_fetch_for_month_gates_the_energy_fund_by_region`
  (`tests/test_eneco.py`) on the archive path, both of which patch a
  non-zero rate into the fixture to have anything to assert.
- **`Standaard tarief (domicilieadres)` label wrap**: the January 2026 template gave
  the Wallonia DSO table ten numeric columns instead of seven, narrowing the tax
  column until the Energiefonds label no longer fitted on one line. Only the Fix and
  Flex cards issued from January 2026 wrap there; every 2025 issue and every Power
  Dynamic issue prints the label whole. The pattern required that newline, so 45 of
  the 63 cards published since January 2025 read the `0.0` default instead, hidden
  because every one of them prints 0,00 in that cell. `_WS` already matches a
  newline, so the pattern no longer demands one (`eneco.py`), guarded by
  `test_energy_fund_is_read_on_every_card_layout` (`tests/test_eneco.py`).
- **Fail-loud excise and connection fee**: unlike the gated renewables, these two
  raise on a regex miss to avoid silent under-billing (`eneco.py`).
- **Eneco Impact column order is `MEDIUM | PIC | ECO`**, not `PIC | MEDIUM | ECO`
  like OCTA+ / Bolt; mapping the wrong order swaps the CWaPE bands
  (`eneco.py`).
- **Fluvius transport is 0**: the Flemish Afnametarief bundles Elia transmission;
  do not add a transport term (`eneco.py`).
- **Flemish digital meters have no peak / offpeak split and no prosumer rate**
  (`eneco.py`, `tests/test_eneco.py`).
- **`fetch_for_month` HEAD-before-GET budget**: HEAD-probing each volume keeps the
  missing-month path inside the 10 s probe budget instead of stalling on 30 s GET
  timeouts (`eneco.py`).
- **Archive substitution guard**: `archive_validity_check` rejects a snapshot whose
  `valid_until` does not fall in the requested month, so a CDN that overwrites a
  historical URL with the current card cannot mis-bill past consumption
  (`_validity.py`, `tests/test_eneco.py`).
- **Sign flexibility**: every Belpex formula match (consumption and injection)
  accepts the full `SIGN_CHARS` class so a card that flips to a Unicode minus does
  not silently drop the formula or the base (`eneco.py`).
- **Power Dynamic was Flanders-only until September 2026**: the October card sells it in
  Wallonia too, and its Walloon rows carry no Tarif Impact columns (`eneco.py`,
  `tests/test_eneco.py`).
- **A card costs its length**: a pattern tried from every place it could start or
  split read the rest of a long run again from each: blank lines after `DAG NACHT`,
  the variable fee's `(€/jaar)` or the dynamic fee's label, `(€/jaar)` over and
  over, digits, blanks or grouped numbers before a priced row, blank lines in the
  injection block and in the tax block, levy labels over and over, a listing of
  schemes with no card file after them and product names with no `.pdf`. Each run is
  now read once, so a crafted card of 100,000 characters takes milliseconds where it
  took seconds to hours (`test_a_crafted_card_is_read_in_time_linear_in_its_length`,
  `tests/test_eneco.py`), and a real card read after such rows still reads its own
  figures (`test_crafted_rows_before_a_real_card_leave_its_reading_alone`).

## Test fixtures

Fixtures live under `tests/fixtures/` and are loaded via `fixture_text(...)`.

| fixture | card variant it represents |
| --- | --- |
| `eneco_fix.pdf` | Power Fix, April 2026 (fixed energy, full Wallonia 10-column + Fluvius overlay, taxes, monthly injection) |
| `eneco_fix_one.pdf` | Power Fix One, October 2026 (the one-year fixed card: Fix's layout, so it pins the dispatch and the URL resolver) |
| `eneco_flex.pdf` | Power Flex, April 2026 (variable energy, monthly indexation, monthly injection) |
| `eneco_flex_one.pdf` | Power Flex One, September 2026 (the second variable card: same layout and factor as Flex on a lower base, so it pins the dispatch rather than a parser) |
| `eneco_dyn.pdf` | Power Dynamic, April 2026 (hourly Belpex-H energy and injection formulas) |
| `eneco_flex_dec25.pdf` | Power Flex, December 2025 (archive fixture for `fetch_for_month` validity checks; also the one fixture that prints the Energiefonds label on one line, so a replacement must keep that layout) |
| `eneco_flex_aug26.pdf` | Power Flex, August 2026 (archive fixture for federal tax excise update validity checks; wraps the Energiefonds label) |
| `eneco_flex_jun25.pdf` | Power Flex, June 2025 (the last card to print the `>` bullet before every row label; archive fixture for the bullet anchors, and the one card carrying both halves of that defect) |
| `eneco_flex_oct22.pdf` | Power Flex, October 2022 (quarterly Belpex-RLP, a formula per register on different bases, the 0 to 20.000 kWh excise row) |
| `eneco_flex_mar23.pdf` | Power Flex, March 2023 (the last quarterly card, one formula in every column) |
| `eneco_flex_apr23.pdf` | Power Flex, April 2023 (the first monthly card, whose footnote names March's Belpex-RLP-M) |
| `eneco_flex_w_2027-01.pdf`, `eneco_flex_w_inj_2027-01.pdf` | Power Flex in Wallonia, January 2027, and its feed-in card |
| `eneco_flex_v_2027-01.pdf`, `eneco_flex_v_inj_2027-01.pdf` | the same in Flanders, which prints no green cost |
| `eneco_fix_one_w_2027-01.pdf`, `eneco_fix_one_w_inj_2027-01.pdf` | Power Fix One in Wallonia, January 2027, its columns headed with the CWaPE bands |
| `eneco_dyn_v_2027-01.pdf`, `eneco_dyn_v_inj_2027-01.pdf` | Power Dynamic in Flanders, January 2027 |
| `tests/fixtures/eneco_flex_2026-12.pypdf74.txt` | Power Flex, December 2026, the last card of both regions, as the card archive stores its text |
| `discover/eneco_2027-01.html` | the listing of 1 January 2027, four links per product |
| `eneco_indexatieparameters_elek_2026-11.pdf` | the indexation document of November 2026, January 2024 to October 2026, the fourth quarter not yet listed |
| `eneco_indexatieparameters_elek_oud_2026-10.pdf` | the older indexation document of October 2026, from January 2023, Belpex-RLP-M from March 2023 |
| `tests/fixtures/archive_rows_eneco_power_flex_wallonia_2025_02_to_2026_11.json` | the card archive's Walloon Flex rows of February 2025 to November 2026 as held on 23 November 2026 |
| `tests/fixtures/eneco_flex_2026-10.pypdf73.txt` | Power Flex, October 2026, as the card archive stores its text (pypdf 7.3), read with `_archived_text` as the others below are |
| `tests/fixtures/eneco_flex_2026-11_a9025273.pypdf73.txt` | Power Flex, November 2026 as first uploaded on 1 November, footnoting September's indices (PDF a9025273 in the card archive) |
| `tests/fixtures/eneco_flex_2026-11_29b00bd3.pypdf73.txt` | the same card uploaded again under its name, caught from 2 November, footnoting October's (PDF 29b00bd3) |
| `tests/fixtures/eneco_flex_2023-12.pypdf73.txt` | Power Flex, December 2023 (feed-in footnoted on plain Belpex) |
| `tests/fixtures/eneco_flex_2024-01.pypdf73.txt` | Power Flex, January 2024, whose plain "Belpex (12/2023: €69,4009/MWh)" settles December's feed-in |
| `tests/fixtures/eneco_fix_2026-10.pypdf73.txt` | Zon & Wind Vast, October 2026, its last card |
| `tests/fixtures/eneco_fix_one_2026-11.pypdf73.txt` | Power Fix One, November 2026 (PDF 74c8da29), whose "Belpex-injectie (10/2026: €174,1942/MWh)" settles Vast's October feed-in |

## When the card changes, look here

| symptom | first suspect | line |
| --- | --- | --- |
| every snapshot fails to fetch | `_resolve_url` / `_fetch_listing` (listing HTML or URL pattern changed) | `eneco.py` |
| fixed energy parse error | `_extract_fixed` (`DAG NACHT` header or column count changed) | `eneco.py` |
| variable energy or yearly fee wrong | `_extract_variable` anchors (`(€/jaar)`, `Geschatte jaarprijs`, `Maandprijs`), or `_extract_quarterly` on a card before April 2023 (`Kwartaalprijs`) | `eneco.py` |
| dynamic factor / base wrong | `_extract_dynamic` formula regex or VAT multiplier | `eneco.py` |
| a DSO row missing | its label string in `_WALLONIA_LABELS` / `_FLUVIUS_LABELS`, or the row column count | `_eneco_overlays.py` |
| Impact bands swapped | column-order mapping in `_find_wallonia_row` | `_eneco_overlays.py` |
| a mono Walloon entry on Tarif Impact billed the single rate in every band | `_IMPACT_PAIR_RE` (the Impact footnote reworded) | `eneco.py` |
| tax value wrong or fatal error | `_extract_taxes` anchors (tier label, `(€cent/kWh)`, `Aansluitingsvergoeding`) | `_eneco_overlays.py` |
| injection credit zeroed | `_extract_injection` heading anchor / section cutoff | `eneco.py` |
| a Flex month no longer indexed, a feed-in credit left at its printed figure, or Dynamic refused for its unit | a column heading no longer reads `(€cent/kWh)`, or an index footnote no longer `€<figure>/MWh` (`_unit_mismatch`) | `eneco.py` |
| four-digit fee truncated | `_NUM` token | `_eneco_overlays.py` |
| historical month mis-billed | `fetch_for_month` volume walk or `archive_validity_check` | `eneco.py` |
| a closed Flex or feed-in month asked again every day | the next card footnotes an earlier month, printed before the month closed and not uploaded again yet (`_settle_on_published_index`) | `eneco.py` |
