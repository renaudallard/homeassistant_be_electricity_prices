# Provider: ebem

This document is the maintainer reference for the EBEM tariff-card extractor
(`providers/ebem.py`, with the readers of its energy and feed-in legs in
`providers/_ebem_cards.py`, and the cards from January 2027 in
`providers/_ebem_sheets.py`). EBEM (Ebem bvba, Merksplas) is a small Flemish supplier
serving the Mol / Geel area. It publishes monthly PDF tariff cards behind
opaque Umbraco CMS media URLs, keeps a public archive of past months on the
same listing page, and sells three residential electricity products, across two
distinct PDF cards up to December 2026 and on one each since, with the feed-in on
another ([the cards from January 2027](#the-cards-from-january-2027-_ebem_sheetspy)).
Read this alongside the framework and pricing references:

- [../provider-framework.md](../provider-framework.md): the `SupplierExtractor`
  protocol, the `SupplierSnapshot` / `*Rates` dataclasses, the shared `_pdf`
  helpers, and the fetch / probe / `fetch_for_month` contracts.
- [../pricing-model.md](../pricing-model.md): how `compute_breakdown` consumes
  the energy, DSO, tax, and injection overlays this extractor produces.

## Overview

| Property | Value | Source |
| --- | --- | --- |
| Extractor id | `ebem` | `ebem.py` |
| Label | `EBEM` | `ebem.py` |
| Region(s) served | Flanders only | `_EBEM_REGIONS`, `ebem.py` |
| Publication form | Monthly PDF cards linked from one HTML listing page | `ebem.py` |
| Listing URL | `https://www.ebem.be/tarieven/` | `_LISTING_URL`, `ebem.py` |
| PDF base | `https://www.ebem.be` | `_PDF_BASE`, `ebem.py` |
| Archive | Yes, on the listing page (back to July 2023 on 8 December 2026) | `ebem.py` |
| Probe | The card URL `_find_latest` resolves for the contract | `probe`, `ebem.py` |

Every contract's `regions` is `frozenset({REGION_FLANDERS})`, so
`EXTRACTOR.regions()` is `{"flanders"}`. The `region` argument to `fetch`,
`fetch_for_month`, and `probe` is accepted but ignored (marked `# noqa: ARG001`)
because EBEM never sells outside Flanders. The registry must not advertise the
other regions, or the config flow would offer EBEM to households where every
fetch would 404 (`tests/test_ebem.py`).

Prices are published as PDF cards whose URLs are opaque Umbraco media-folder
hashes that change per file, so the URL cannot be constructed directly. Every
fetch scrapes the listing page and resolves the hash from the `<a href>`
(`ebem.py`). The link filename pattern is:

```
/media/<hash>/ebem_tariefkaart-<kind>-MM-YYYY.pdf
```

captured by `_PDF_RE` (`ebem.py`):

```python
r'href="(/media/[^"]+/ebem_tariefkaart-([a-z]+)[-_](\d{2})-(\d{4})(?:_web\d*)?\.pdf)"'
```

Groups are `(path, kind, MM, YYYY)`. Note `[-_]` between kind and MM: the
2026-01 dynamic file is named `ebem_tariefkaart-dynamic_01-2026.pdf` with an
underscore instead of a dash, so the regex accepts either separator or that
month would silently fall through to the coordinator proxy (`ebem.py`,
`tests/test_ebem.py`). The cards of July 2023 to December 2024 end in
`_web.pdf` (`ebem_tariefkaart-elek-08-2024_web.pdf`), the October 2024 `elek`
card in `_web2.pdf`; the optional `_web\d*` reads them, where a pattern ending
on the year left those months on the current card. The suffix is not
captured, so the groups stay as they were. The `kind` group is open-ended
(`[a-z]+`) so a future PDF kind surfaces in `discover()` even though only
`elek` and `dynamic` map to contract ids.

From January 2027 the names carry an edition and a customer, `hh` for a
household and `kz` for a business, and the month the other way round:

```
/media/<hash>/ebem_tariefkaart-<kind>-27_01-hh-2027-01.pdf
```

`_SHEET_RE` captures them, and `_linked_cards` (`ebem.py`) puts the cards of both
names in one list per contract, oldest first, the later edition of one month
last, each new one with the feed-in card of its own month. A business's card is
passed over.

## Contracts

| Contract id | Label | Kind | PDF kind | Injection shape | quarter_hourly |
| --- | --- | --- | --- | --- | --- |
| `ebem_variable` | EBEM Groen Variabel | `variable` | `elek` | monthly indicative plus the SPP0 pair (`spp_indexed`) | n/a |
| `ebem_basic_plus` | EBEM Groen B@sic+ | `variable` | `elek` | monthly indicative plus the SPP0 pair (`spp_indexed`) | n/a |
| `ebem_dynamic` | EBEM Groen Dyn@mic | `dynamic` | `dynamic` | hourly factor*spot+base | True (15-min) |

From January 2027 the kinds are `groen-variabel`, `groen-basic` and
`groen-dynamic` (`sheet_kind`), with the feed-in on `injectie` for the first two
and `injectie-dynamic` for the third (`feed_in_kind`).

Declared in `_CONTRACTS` (`ebem.py`) and turned into `Contract` objects in
the registry (`ebem.py`). Two of the three set `spot_indexed_injection`,
Groen Variabel and B@sic+, whose credit indexes on the monthly SPP0 the energy
leg never fetches; only the dynamic product leaves it `False`.

- **Groen Variabel**: monthly RLP-weighted Belpex variable with a full
  per-meter-type energy split (mono, bi-hourly peak / off-peak, exclusive
  night). Injection settles at a monthly indicative.
- **Groen B@sic+**: an online-only, single-rate variant of the variable product
  living in the *same* `elek` PDF as Groen Variabel. One energy rate for all
  hours (no peak / off-peak / excl-night energy split), but an exclusive-night
  meter still bills the shared card's dedicated night fixed fee
  (`_ebem_cards.py`).
- **Groen Dyn@mic**: 15-minute Belpex spot dynamic, SMR3 (smart meter) only,
  with its own `dynamic` card. `quarter_hourly=True` (`_ebem_cards.py`) keeps the
  native 15-minute slots like Engie / Cociter rather than aggregating to hourly;
  see the `DynamicRates.quarter_hourly` docstring (`providers/_rates.py`).

Retired products: the variable card explicitly notes EBEM stopped selling fixed
contracts for now (`ebem.py`). No fixed contract is declared.
If EBEM revives one, its PDF kind (e.g. `fix`) surfaces verbatim from
`discover()` so live_check files a tracking issue (`ebem.py`).

## Fetch strategy

### `fetch` (`ebem.py`)

1. Look up the `_ContractDef` by id, raising `ExtractorError` on an unknown id.
2. `_find_latest(session, contract)` (`ebem.py`) GETs the listing and returns
   the last of the contract's `_linked_cards`: its address, its "YYYY-MM" and
   the address of its feed-in card, if any. It raises `ExtractorError` when no
   card of the contract is linked. EBEM puts a month's card up on the last
   day of the month before: `snapshot_store._not_begun` keeps that month on its
   own.
3. `fetch_pdf_text_layout` (`_pdf.py`) downloads the PDF, and the feed-in card
   beside it, and extracts layout-preserving text. This variant rejects CDNs that return HTTP 200 with
   `text/html` for a missing PDF (`_pdf.py`).
4. `parse_snapshot` (`ebem.py`) does the parsing.

Two of the three contracts (`ebem_variable`, `ebem_basic_plus`) share the same
`elek` PDF; the parser branches on `contract_id` when extracting the energy
block (`_ebem_cards.py`).

### `probe` (`ebem.py`)

Returns the card URL `_find_latest` resolves for the contract, the same one
`fetch` downloads, and the feed-in card's after it where there is one. The listing sends neither `Last-Modified` nor
`ETag`, so a `HEAD` probe always answered `None` and a new card waited on the
24 h TTL. The URL is the signal instead: its opaque media hash changes with
every upload (`/media/c1bb5li4/ebem_tariefkaart-elek-10-2026.pdf`), and the two
contracts on the `elek` card share one key. It returns `None` when the listing
cannot be read or links no card, in which case the coordinator's time-based TTL
takes over. `test_probe_keys_on_the_card_the_fetcher_resolves`
(`tests/test_ebem.py`) pins it.

### `fetch_for_month` (`ebem.py`)

EBEM keeps an accessible public archive on the listing page, so past months can
be billed at their own rates instead of the current-snapshot proxy.

1. Look up the contract; return `None` on an unknown id.
2. GET the listing (`fetch_text`); return `None` on `ExtractorError`, except a
   transient one (`is_transient_fetch_error`), which is raised so the month cache
   retries the month instead of caching it as absent.
3. Take the last of the contract's `_linked_cards` labelled with the month, as
   "YYYY-MM"; return `None` when the month is not published.
4. Download + parse it; return `None` on `ExtractorError`, again raising a
   transient one.
5. Pass the result through `archive_validity_check` (`_validity.py`).

`archive_validity_check` is called with `month_names=None`. When
`snap.valid_until` parsed, it rejects the snapshot if that date does not fall in
the requested month (a defence against a CDN-substituted current card
mis-billing past consumption). When `valid_until` is `None` and `month_names` is
`None` (the EBEM case), the textual fallback is skipped and the snapshot is
accepted on the strength of the URL resolver alone (`_validity.py`). This is why
`_extract_validity` failing silently degrades the safety check, not the fetch.

That is the case of the 2024 `..._web.pdf` cards: the year in their title is garbled in
the text layer (`Augustus (cid:19)(cid:17)(cid:19)4`), so `valid_until` reads
`None` on every 2024 card that parses but September's, and the month their
address names is their only check. On 8 December 2026 all 36 electricity cards
of July 2023 to December 2024 were read against their address: each title names
the address's month, and the year, where the title's reads or a
`VERSIE 2024 E08` stamp gives it, is the address's too. Not all of them parse:
the 18 dynamic cards predate the current dynamic layout, and the `elek` cards of
July, August, September and December 2023 are refused, so
those months stay on the proxy as before. A month whose following card is refused cannot be settled and
stays `provisional` (2023-11), asked again on the month cache's TTL
when a walk reaches it. `test_a_2024_month_is_billed_on_its_own_card`
(`tests/test_ebem.py`) reads August 2024 off its real card, settled on the 67,08
EUR/MWh September's card prints.

`test_fetch_for_month_handles_underscore_separator` (`tests/test_ebem.py`)
documents the interaction: the 2026-01 dynamic URL resolves via the underscore
branch, but the mocked PDF text says `mei 2026`, so the cross-check returns
`None`. That is correct safety behaviour, not a bug.

### `discover` (`ebem.py`)

Returns the contract ids visible on the listing:

- any `elek` PDF surfaces both `ebem_variable` and `ebem_basic_plus` (same
  card),
- any `dynamic` PDF surfaces `ebem_dynamic`,
- `gas` / `aardgas` kinds (`_NON_ELEC_KINDS`, `ebem.py`) are dropped
  silently (electricity-only integration),
- any other kind is returned verbatim so live_check's catalog-drift alert
  files a tracking issue,
- a household's card of January 2027 on surfaces its own contract, or its kind
  where no contract has it; the feed-in cards, a business's and the gas ones
  (`aardgas-variabel`) none,
- the file name of a tariff card neither pattern reads is returned whole, for
  the same alert, unless one of its words says gas. `fetch` goes on with the last
  card it can read, so nothing else would say that a newer one is up.

## Parsing

`parse_snapshot` (`ebem.py`) assembles a `SupplierSnapshot` from six
sub-parsers over the layout text. All rates are read from the card, never
hardcoded; the VAT multiplier is read from the card header too so a
regulator-driven rate change propagates without a code change (`_ebem_cards.py`).

| Field | Parser | Notes |
| --- | --- | --- |
| `energy` | `_extract_energy` (`_ebem_cards.py`) | branches on `contract_id` |
| `injection` | `_extract_injection` (`_ebem_cards.py`) | branches dynamic vs variable |
| `dsos` | `_extract_dsos` (`ebem.py`) | digital-meter table, optional analog prosumer |
| `taxes.federal_excise` + `energy_contribution` | `_extract_federal_taxes` (`ebem.py`) | |
| `taxes.flanders_renewables` | `_extract_flanders_renewables` (`ebem.py`) | |
| `valid_until` | `_extract_validity` (`ebem.py`) | printed Dutch month + year |

A card whose title is the one of January 2027 (`is_sheet`) goes to the
`sheet_*` readers of `_ebem_sheets.py` instead, but for the network table and the
validity, which read as before.

### Validity: `_extract_validity` (`ebem.py`)

EBEM cards have no `geldig` / `valable` validity keyword that the shared
`_validity.parse_valid_until` would anchor on, so that helper returns `None`. The
card title ends with `<maand> <jaar>` (Dutch month name plus year), parsed
directly via `_DUTCH_MONTHS` (`ebem.py`) and returned as the last day of
that month (`calendar.monthrange`). Two hurdles:

- It matches case-insensitively (`mei 2026` and `Mei 2026`), because a future
  drift to title case would otherwise silently miss.
- It scans the first 600 chars for the first `word + year` token that is
  *actually a month*, rather than aborting on the first `word + 20\d\d`
  token: the dynamic card header carries a colliding `VERSIE 2026` token, and
  the month line's position after it is what keeps the parse working
  (`ebem.py`, `tests/test_ebem.py`).

### VAT convention

The registry convention is that stored snapshot values are VAT-inclusive
(`TaxOverlay.vat_rate=0.0` means "already VAT-incl"; `providers/base.py`).
EBEM cards print both ex-VAT and incl-VAT columns:

- `_vat_multiplier` (`_ebem_cards.py`) reads the percentage from the card header
  (`INCL. BTW N%` or `BTW N%`) via the shared `vat_multiplier` helper
  (`_pdf.py`), defaulting to 1.06.
- Dynamic energy factor / base are converted from the ex-VAT formula:
  `_formula_to_dynamic` (`_ebem_cards.py`) does `factor * vat * 10` and
  `base_cents * vat / 100`, identical to `cociter.py`'s dynamic conversion.
- Variable indicative rates, yearly fees, and the Flanders renewables total are
  read from the *incl-VAT* column directly so VAT is not double-applied.
- Injection is VAT-exempt (Belgian residential injection is never VAT-incl,
  `providers/_rates.py`), so injection factor / base skip the VAT multiplier.

## Energy formula per TariffKind

### Groen Dyn@mic (`DynamicRates`, `_ebem_cards.py`)

The dynamic card prints, for consumption:

```
alle uren 0,108 Belpex15' + 1,625
```

(offset illustrative, from the card / test at `_ebem_cards.py`,
`tests/test_ebem.py`). The regex anchors on a line starting with
`alle uren` that is NOT preceded by `injectie` (`(?<!injectie\s)`) so it does
not pick the injection row, and accepts any `SIGN_CHARS` between factor and base
so a re-render to a Unicode minus or a negative offset does not dead-end the
parser. The quote after `Belpex15` and the blanks after it are one optional
piece, here and on the injection row: as runs of blanks either side of an
optional quote, a long run of blanks was split between the two in every way.
Factor / base go through `_formula_to_dynamic` with the card VAT.
`quarter_hourly=True`. Illustrative from the test: `0.108 * 1.06 * 10 = 1.1448`
and `1.625 * 1.06 / 100 = 0.017225` (`tests/test_ebem.py`).

Yearly fee: `_extract_yearly_fee_abonnement` (`_ebem_cards.py`), the
`Abonnement ... €/jaar ... €/jaar` row (incl-VAT second column). Illustrative
`70` (`tests/test_ebem.py`).

### Groen B@sic+ (`VariableRates`, `_ebem_cards.py`)

Single rate for all hours. The formula row is
`Verbruik alle uren <factor> Belpex <sign> <base>` (`_ebem_cards.py`). The stored
`current` is the printed indicative from `_indicative_from_row`, not a
recomputed value. `yearly_fixed_fee` is the `Abonnement` row (illustrative `70`,
`tests/test_ebem.py`); `yearly_fixed_fee_exclusive_night` still comes from
the shared card's dedicated night fee (illustrative `35.04`) because an
exclusive-night meter bills that even though the energy is single-rate
(`_ebem_cards.py`). `peak` / `offpeak` / `exclusive_night` energy are left `None`.

### Groen Variabel (`VariableRates`, `_ebem_cards.py`)

Parses four meter-type formula rows into `parsed` (only used to build the
diagnostic `formula` string):

| Meter type | Row label |
| --- | --- |
| mono | `Enkelvoudige teller` |
| bi-hourly peak | `Dubbele teller piek` |
| bi-hourly off-peak | `Dubbele teller dal` |
| exclusive night | `Exclusief nacht` |

Each row is `<label> <factor> Belpex <sign> <base>`. A missing row raises
`ExtractorError` per label (`_ebem_cards.py`). The stored rates (`current`, `peak`,
`offpeak`, `exclusive_night`) are each the printed incl-VAT indicative from
`_indicative_from_row`, not recomputed. `yearly_fixed_fee` is the
`Vaste vergoeding (jaarlijkse ...)` row; `yearly_fixed_fee_exclusive_night` is
the `Vaste vergoeding exclusief nacht` row.

### `_indicative_from_row` (`_ebem_cards.py`)

EBEM variable cards print four numeric columns per row after the formula:
`EXCL.BTW`, `INCL.BTW 6%`, `GESCHATTE JAARPRIJS EXCL.BTW`, and
`GESCHATTE JAARPRIJS INCL.BTW 6%`. Columns 1 + 2 are the per-kWh indicative at
last month's Belpex; columns 3 + 4 use the VNR yearly-forecast Belpex. The
extractor surfaces column 2 (incl-VAT per-kWh at last month's Belpex) as
`current`, which is what the live card can honestly say: EBEM states that the
delivery month's index is not known while the month runs.

For the RUNNING month that is the best the card offers, but not the best that
exists: the delivery month's own load-weighted mean is 1,61 EUR/MWh from what
the month settles at on average, where the printed figure is 15,62, about 7 EUR
a year at 3.500 kWh against 64. So both contracts carry `month_indexed` and
`rlp_indexed` and the running month resolves against the Fluvius blend, with the
printed figure kept as the fallback for an entry with no ENTSO-E key. That blend
is a FIT, not a settlement: no blend reproduces EBEM's published index and every
one under-states it (see
[../pricing-model.md](../pricing-model.md#spot-monthly-factor--monthly_meanspot--base)).

It is not what a CLOSED month up to November 2026 is billed at. The card of the following month
names what the month just closed settled at ("vorige maand bedroeg deze index
135,84"), and `_settle_on_published_index` (`ebem.py`) rebuilds every register
of an archived month from its own coefficients at that figure, recording it in
`index_realised`. Until that card exists the month keeps the estimate and the
snapshot is flagged `provisional`, so the monthly cache re-asks rather than
filing a forecast as a historical fact, exactly as Eneco's cards are handled.
Measured over the nine archived 2026 cards, the printed rate for a month was
the settled rate of the month BEFORE it to within 5e-7 every time, and a
3.500 kWh year-to-date ran 16,55 EUR under after eight months because the index
trended up across them.

The row is found by
counting figures rather than by spelling the formula out, so the sign between
`Belpex` and the offset never enters into it: some months EBEM prints a U+2212
minus / negative offset, which a literal `+` missed and failed the whole
snapshot on an otherwise valid card (`_ebem_cards.py`).

Illustrative indicatives from the test (`tests/test_ebem.py`): mono
`0.123363`, peak `0.132458`, off-peak / excl-night `0.113359` EUR/kWh; B@sic+
`0.121243`.

### The price each formula gives (`_ebem_cards.py`)

No EBEM card states the unit of its formulas or of the index they multiply.
The formula column is headed "TARIEFFORMULE (variabel tarief)" alone, and
"vorige maand bedroeg deze index 182,45" and "De SPP0 vorige maand bedroeg
141,52" carry none, on every card from January 2025 (the dynamic one from
October 2025) to November 2026. The readers take the formulas as c€/kWh
excluding VAT on an index in EUR/MWh.

What each card does print, beside every formula, is the price it gives at that
index excluding VAT: 0,110 x 182,45 + 2,2 is the 22,2695 of the November 2026
mono row, 0,0925 x 141,52 - 1,25 the 11,8406 of its feed-in. So each formula is
worked out again at the index the card names (`formula_gives`, `_parse.py`):
the four Groen Variabel rows, the B@sic+ row and the feed-in row at last
month's indices, and the dynamic card's two formulas at the regulator's monthly
means it prints instead ("maandrekenkundig gemiddeldes: 173,23014 voor de
afname en 145,61121 voor de injectie"), against the prices printed after each
formula on its line or alone on the line above it. A price has to be its
formula at an index within `_INDEX_SLACK` (0,25 EUR/MWh) of the one printed:
every price on file comes back within its rounding to four decimals but April
2025's, worked out at 94,69 where the card names 94,61. Held on the index, that
slip passes a feed-in price near or under zero as it passes a large one, which
is why the feed-in price is read with its sign: 0,0925 x SPP0 - 1,25 is zero at
13,5 EUR/MWh. A base read ten times out, as zero or flipped, moves the index by
10 EUR/MWh or more.

February 2026's dynamic card kept January's prices beside February's means,
about a tenth off on both legs. A dynamic card missing on both legs therefore
stands while each price is its formula at an index within `_STALE_RATIO` (twice
or half) of the printed mean, the means having moved by 1,43 times at most
between two months on file, and while both legs are worked out off their means
by the same amount, within `_STALE_SPREAD` (12 EUR/MWh): prices kept from one
earlier month sit 7,90 and 7,75 under February's means, and the consumption
and injection means moved 5,48 EUR/MWh apart at most between two months on
file. Both bases read wrong move the two legs opposite ways, 24 EUR/MWh apart
or more when read ten times out, as zero or flipped, and are refused. One leg
missing alone is a slip in that formula or that mean, and is refused too.

The only unit printed near the formulas is the `(c€/kWh)` heading over the
price columns, 9 to 349 characters ahead of the rows, the same on every card.
`_require_price_unit` reads it through `stated_unit` (`_parse.py`), so a card
restating a formula together with its prices, which would still give them
back, is refused when its heading moves with them. A card failing any of these
is refused with an `ExtractorError`, like one whose formula row does not read,
and so is a card that no longer prints the index. What no check can see is a
formula restated with its prices under the old heading.

### The cards from January 2027 (`_ebem_sheets.py`)

"Sinds 1/01/2027 zijn tariefkaarten voor afname en injectie verplicht
gescheiden": a product's card and the feed-in card of the same month are read
together, and a contract whose feed-in card is missing or names another month is
refused, so December's card stands until both are up. Each card has to be titled
as the product read and for "particulieren" (`_require_title`): the row of
B@sic+, of the dynamic product and of both feed-in cards is labelled alike, "Alle
tellers – alle uren".

A row is a formula, then four prices: at last month's index excluding and
including VAT, and at the regulator's estimate for the year likewise, `n.v.t.`
for one that does not apply:

```
Enkelvoudige teller 1,100 * Index + 3,720 23,8949 25,3286 18,7263 19,8499
```

- **Unit.** The index is in c€/kWh, as the price is, where the cards before take
  it in EUR/MWh: 1,100 x 18,3408 is the 0,110 x 183,408 of December. Each formula
  is held to the prices beside it at the two indices the card prints
  (`_row`), so one restated in another unit is refused.
- **Green certificates and WKK.** "De prijsformule is sinds 1/01/2027 inclusief de
  kost van de GSC en WKK-verplichting, resp. 1,10c€/kWh en 0,42c€/kWh excl. BTW".
  Those 1,52 are taken out of the formulas and the prices and stored in
  `flanders_renewables`, with `TaxOverlay.renewables_signed` set, so the two add up
  to the price printed and the breakdown keeps its line. Without them the
  formulas are December's: 2,2, 2,0 and 1,625. A card not saying what its formula
  includes is refused.
- **Fees.** The subscription and a night circuit's, including VAT, of the two
  pairs under "VASTE VERGOEDING" (`_FEES_RE`). The dynamic card's third pair,
  "ENERGIEDELEN", is owed for sharing energy and not modelled. The feed-in
  card's 85,00 is owed only "wanneer niet in combinatie met een afnamecontract voor
  hetzelfde aansluitpunt", so no contract here owes it; a card without that
  sentence is refused.
- **Feed-in.** 0,925 x the index less 1,25 (1,10 dynamic), free of VAT. The price
  standing in without a day-ahead price is the year's estimate, on the regulator's
  index for the feed-in, 12,531897: last month's 15,7152 is worked out on the same
  18,3408 as the consumption's.
- **Settlement.** The index printed is "de rekenkundig gemiddelde waarde van de
  index voor de voorbije maand", of a "vlak verbruiksprofiel" by the consumption
  cards, and the feed-in cards print the same figure. December 2026 printed November's weighted by each profile instead, 237,78
  for the consumption and 229,7 for the feed-in. So no month is settled on a card
  of 2027 (`_SHEETS_FROM`): December 2026 and the months after it are billed on the
  means the integration weights itself, and are not provisional. An entry with no
  day-ahead source keeps the printed estimate, worked out on the month before.
- **Taxes.** The energy contribution is printed as 0,00, and the excise as
  4,47320 c€/kWh including VAT, still 2026's; the law's rate is billed wherever it
  was read ([../data-sources.md](../data-sources.md)).

## DSO overlay: `_extract_dsos` (`ebem.py`)

Maps the eight Fluvius sub-areas via `_FLANDERS_LABELS` (`ebem.py`). Note
the card label to canonical DSO key mapping is not one-to-one on names:

| Card label | Canonical key |
| --- | --- |
| Fluvius Antwerpen | `DSO_FLUVIUS_ANTWERPEN` |
| Fluvius Halle Vilvoorde | `DSO_FLUVIUS_HALLE_VILVOORDE` |
| Fluvius Imewo | `DSO_FLUVIUS_IMEWO` |
| Fluvius Kempen | `DSO_FLUVIUS_IVEKA` |
| Fluvius Limburg | `DSO_FLUVIUS_LIMBURG` |
| Fluvius Midden-Vlaanderen | `DSO_FLUVIUS_INTERGEM` |
| Fluvius West | `DSO_FLUVIUS_WEST` |
| Fluvius Zenne-Dijle | `DSO_FLUVIUS_ZENNE_DIJLE` |

`Fluvius Kempen` maps to `fluvius_iveka` and `Fluvius Midden-Vlaanderen` maps
to `fluvius_intergem`; these are the two renames a future card drift is most
likely to break.

The parser anchors on the `DIGITALE METER` heading (`ebem.py`) and reads
each DSO row's four numbers into a `DsoOverlay`:

```
capacity (EUR/kW/jaar) | netkosten (c€/kWh) |
netkosten excl. nacht (c€/kWh) | tarief databeheer (EUR/jaar)
```

mapped to `capacity_eur_per_kw_year`, `distribution_single`,
`distribution_exclusive_night`, and `data_management_per_year` respectively
(the c€/kWh columns are divided by 100). `transport` is `0.0`.

The variable (`elek`) card additionally carries an `ANALOGE METER` table; when
present, the parser walks it to attach the fifth column as
`prosumer_eur_per_kva_year` (`ebem.py`). The table runs from the first
`ANALOGE METER` to the first `DIGITALE METER` past it, found in two passes: as
one pattern, a card without the second heading was read to its end again from
every first one. The dynamic card is SMR3-only, so
it has no analog table and the prosumer column stays `None`
(`tests/test_ebem.py`). `fetch` refuses a live card whose table misses any of
the eight Fluvius areas rather than adopt it with a hole in it, since an entry
on the missing area would fail every tick until the next good card
(`require_every_area`, `_parse.py`). A past month's card keeps its short
table: its energy is what the month and a contract signed then are billed on,
and the month cache bills the missing area on the nearest card of the same
calendar year that prints it (`_with_nearest_area`, `snapshot_areas.py`). The running month's card is refused the same way where `fetch_for_month`
reads it (`running_month_short_of_an_area`, `_parse.py`), so the last good
card stands in rather than the month walk dropping the running month.
(`test_a_live_card_missing_an_area_is_refused`, `tests/test_ebem.py`).

The dynamic card prints Fluvius Antwerpen's `netkosten` as 5,24 c/kWh where
EBEM's own variable and B@sic+ cards, and every other supplier's, print 5,35:
about 3,85 EUR/yr at 3500 kWh. It is billed as printed, since no EUR value
may live in Python source and a figure copied from another card would
contradict this one. `_check_network_consensus` (`scripts/live_check.py`)
reports it, allowed on the exact figure in `_KNOWN_NETWORK_FIGURES` until
2027-01-01, so a card that changes it is reported again. Illustrative for `fluvius_iveka`: capacity `59.58`,
`distribution_single 0.0634`, `distribution_exclusive_night 0.0566`,
`data_management_per_year 18.92`, prosumer `67.79` (`tests/test_ebem.py`).

## Tax overlay

`_extract_federal_taxes` (`ebem.py`) returns
`(federal_excise, federal_excise_bands, energy_contribution)` in EUR/kWh:

- Federal excise: the residential `0-3 MWH` band (note the capital `MWH` on this
  row only, the other bands print lowercase `MWh`). Illustrative `0.050329`.
- Its bands: the four residential rows from that one (`excise_tier_bands`,
  `_parse.py`), 5,0329 / 5,0329 / 4,8188 / 4,7569 on the May 2026 variable card,
  whose last row differs from the 4,7467 the other cards print.
- Energy contribution: the value next to the `Beschermende klanten ... €0`
  residential energy-fund row, the first `€0` figure past the label, found in
  a pass of its own (as one pattern, a card without it was read to its end
  again from every label). Illustrative `0.0020417`.

Both raise `ExtractorError` when the anchor row is missing.

`_extract_flanders_renewables` (`ebem.py`) combines
`Bijdrage groene stroom` + `Bijdrage WKK` into `flanders_renewables`. The card
prints both an ex-VAT total and an incl-VAT total; the parser anchors on
`Totale bijdrage` and reads the `<value> c€/kWh incl. BTW N%` figure (any 1-2
digit VAT percentage) so VAT is not double-applied and a future VAT change does
not fail the fetch. Anchoring on `Totale bijdrage` prevents a future footnote
printing another `incl. BTW N%` line from shadowing the value. Illustrative
`0.016112`. A layout drift that wipes the `incl. BTW N%` row is fatal
(`tests/test_ebem.py`), guarding against silently zeroing ~1.6 c€/kWh of
every bill.

The remaining `TaxOverlay` fields are zeroed because EBEM is Flanders-only:
`wallonia_renewables`, `brussels_renewables`, `region_connection_fee`,
`energy_fund_eur_per_month`, and `vat_rate` are all `0.0` (`ebem.py`,
`tests/test_ebem.py`). The residential energy-fund tariff is EUR 0; the
non-residential EUR 10.07/month tier is not modelled (`tests/test_ebem.py`).

## Injection: `_extract_injection` (`_ebem_cards.py`)

EBEM spans two of the three injection shapes in the taxonomy (see
[../pricing-model.md](../pricing-model.md)):

### Dynamic: hourly factor*spot+base (`_ebem_cards.py`)

`Belpex 15'` is a true hourly-spot formula. The row is
`injectie alle uren <factor> Belpex15' <sign> <base>`. It emits an
`InjectionRates` with `current=None`, `factor = factor_pdf * 10`, and
`base = base_cents / 100` (VAT-exempt, so no VAT multiplier). Illustrative from
the test: `0,0925 Belpex15' - 1,10` gives `factor 0.925`, `base -0.011`
(`tests/test_ebem.py`). Negative base is expected: a low spot can make a
producer pay to inject, and the pricing engine respects that.

### Variable / B@sic+: month-indexed on Belpex-SPP0 (`_ebem_cards.py`)

Both `Variabel` and `B@sic+` settle injection at a MONTHLY rate: the factor and
base weight the monthly Belpex-SPP0 average, not the hourly spot. The card
prints a figure right after the formula (illustrative `... Belpex - 1,25 1,3354
4,3252`, where `4,3252` is the VNR yearly forecast) and says which month it
came from: *"de SPP0 vorige maand bedroeg 27,95"*. So `1,3354` is
`factor * SPP0(PREVIOUS month) + base`, and crediting it bills last month's
index. May 2026 settled at SPP0 42,37 and 2,6692 c/kWh, so the printed figure
paid half what the contract owed.

The extractor surfaces the coefficients WITH `spp_indexed=True`
(`tests/test_ebem.py`), which is what makes that safe: the engine resolves
them against the delivery month's own solar-weighted mean, and
`_injection_is_spot_formula` never hands month coefficients an hourly spot.
`current` stays as the fallback for an entry without the Synergrid profile, so
a missing indicative is still fatal (`_ebem_cards.py`, `tests/test_ebem.py`).

There is no supplier-side PV forfait: `SupplierSnapshot.supplier_prosumer_eur_per_kva_year`
is left at its `None` default. The only prosumer figure is the DSO-side analog
rate on the variable card.

Every card carries an injection row, so a fully-absent row (e.g. a
capitalization re-render) raises `ExtractorError` for both the dynamic and the
variable branch rather than returning `None` and silently zeroing a prosumer's
feed-in credit (`_ebem_cards.py`, `tests/test_ebem.py`).

## Quirks and historical bugs

- **Two products, one PDF**: `ebem_variable` and `ebem_basic_plus` share the
  `elek` card; `parse_snapshot` branches by id and gives each its own energy
  rate and yearly fee, but their DSO and tax overlays are byte-identical
  (`tests/test_ebem.py`).
- **Underscore separator**: the 2026-01 dynamic file uses `dynamic_01-2026`
  (underscore), so `_PDF_RE` accepts `[-_]` between kind and MM (`ebem.py`).
- **`..._web.pdf` names**: the cards of July 2023 to December 2024 end in `_web.pdf`,
  October 2024's `elek` card in `_web2.pdf`, so `_PDF_RE` takes an optional
  `_web\d*` before `.pdf`; ending on the year, it left 2024 billed on the
  current card (`ebem.py`, `tests/test_ebem.py`).
- **Colliding `VERSIE 2026` token**: `_extract_validity` scans for the first
  real Dutch month rather than aborting on the first `word + year`
  (`ebem.py`).
- **VAT columns**: cards print both ex-VAT and incl-VAT; the extractor stores
  incl-VAT for consumption, ex-VAT-based factors are VAT-scaled, injection is
  never VAT-scaled (`providers/_rates.py`).
- **`MWH` vs `MWh` casing**: the residential federal-excise band is the only row
  with capital `MWH` (`ebem.py`).
- **Sign flexibility everywhere**: every formula regex accepts `SIGN_CHARS`
  (plus, hyphen, figure/en/em dash, U+2212) because supplier PDFs flip silently
  between them on re-render (`_parse.py`). `_indicative_from_row` does not
  read the sign at all any more: it counts the row's figures, after a literal
  `+` there failed valid cards that printed a negative offset (`_ebem_cards.py`).
- **Exclusive-night yearly fee**: both variable products surface a dedicated
  `yearly_fixed_fee_exclusive_night` billed instead of the standard fee on an
  exclusive-night meter, even B@sic+ which has no energy split (`_ebem_cards.py`).
- **Fixed contracts retired**: EBEM stopped selling fixed contracts; a revived
  `fix` PDF kind would surface from `discover()` for a tracking issue
  (`ebem.py`).
- **`fetch_for_month` validity cross-check**: a resolved past-month URL whose
  served PDF is actually the current card is rejected by `archive_validity_check`
  and falls back to the coordinator proxy (`ebem.py`).
- **Loud-fail policy**: missing renewables total, missing injection row, and
  missing monthly injection indicative all raise rather than silently zeroing a
  material part of the bill.

## Test fixtures

| Fixture | Variant | Used by |
| --- | --- | --- |
| `tests/fixtures/ebem_variable_2026-05.pdf` | `elek` card (Groen Variabel + B@sic+), May 2026 | most parse tests |
| `tests/fixtures/ebem_dynamic_2026-05.pdf` | `dynamic` card (Groen Dyn@mic), May 2026 | dynamic energy / injection / no-prosumer tests |
| `tests/fixtures/ebem_variable_2024-08.pdf`, `ebem_variable_2024-09.pdf` | `elek` cards of August and September 2024 (`..._web.pdf`), garbled title year | `test_a_2024_month_is_billed_on_its_own_card` |
| `tests/fixtures/ebem_groen_variabel_2027-01.pdf`, `ebem_groen_basic_2027-01.pdf`, `ebem_groen_dynamic_2027-01.pdf` | the three products' cards of January 2027 | `tests/test_ebem_2027.py` |
| `tests/fixtures/ebem_injectie_2027-01.pdf`, `ebem_injectie_dynamic_2027-01.pdf` | their two feed-in cards | `tests/test_ebem_2027.py` |
| `tests/fixtures/discover/ebem.html` | listing page snapshot | `fetch_for_month` + `discover` tests |

Test constants `_VARIABLE` / `_DYNAMIC` (`tests/test_ebem.py`); the listing
HTML is read at `tests/test_ebem.py`. Fixture text is loaded with
`layout=True` (`tests/test_ebem.py`) so it matches the production
`fetch_pdf_text_layout` extraction.
`test_a_crafted_card_is_read_in_time_linear_in_its_length` hands the dynamic
formulas, the contribution and the analog table about 100,000 characters each
of blanks, labels or headings a pattern used to read again from each place it
could start.

## When the card changes, look here

| Symptom | Function | Why it breaks |
| --- | --- | --- |
| Wrong / missing month, or archive proxy silently used | `_extract_validity` (`ebem.py`) | title format or a new colliding `word + year` token |
| Every fetch 404s or picks wrong month | `_PDF_RE` / `_SHEET_RE` (`ebem.py`) / `_find_latest` (`ebem.py`) | filename pattern, separator, or kind token changed; `discover()` names the files not read |
| Dynamic energy / injection missing | `_extract_energy` dynamic branch (`_ebem_cards.py`) / `_extract_injection` dynamic (`_ebem_cards.py`) | `alle uren` / `Belpex15'` label or spacing drift |
| Variable rate / indicative wrong | `_indicative_from_row` (`_ebem_cards.py`) | column order / count or sign changed |
| Variable formula row not found | row regexes (`_ebem_cards.py`) | meter-type label wording changed |
| Yearly fees wrong | `_extract_yearly_fee_variable` / `_extract_excl_night_fee_variable` / `_extract_yearly_fee_abonnement` (`_ebem_cards.py`) | `Vaste vergoeding` / `Abonnement` label changed |
| A DSO drops out or a rate shifts | `_extract_dsos` (`ebem.py`) / `_FLANDERS_LABELS` (`ebem.py`) | Fluvius label rename, table heading, or column order |
| Taxes zeroed or wrong | `_extract_federal_taxes` (`ebem.py`) / `_extract_flanders_renewables` (`ebem.py`) | `0-3 MWH` casing, `Beschermende klanten`, or `Totale bijdrage` row drift |
| Monthly injection indicative missing (fatal) | `_extract_injection` variable branch (`_ebem_cards.py`) | card stopped printing the realized indicative column |
| "the ... formula gives X at the printed index Y, the card prints Z" (fatal) | `_require_price` / `_require_dynamic_prices` (`_ebem_cards.py`) | a formula, an index or a price restated on another scale, or one leg's prices left stale |
| "its prices are worked out X and Y EUR/MWh off the printed means, not at one month's" (fatal) | `_require_one_month` (`_ebem_cards.py`) | both dynamic bases restated or read wrong |
| "no feed-in card for the month of its card" (fatal) | `parse_snapshot` (`ebem.py`) | the feed-in card is not up yet, was renamed or names another month |
| "the card is titled ..." (fatal) | `_require_title` (`_ebem_sheets.py`) | a link led to another product's or a business's card, or the title was reworded |
| "... gives X at the printed index Y, the card prints Z" (fatal) | `_row` (`_ebem_sheets.py`) | a formula or an index of a 2027 card restated in another unit |
| "the green certificate and WKK costs the formula includes are not printed" (fatal) | `_GREEN_RE` (`_ebem_sheets.py`) | the sentence naming them was reworded, or they are billed beside the price again |
| "prices headed in ..., expected c€/kWh" (fatal) | `_require_price_unit` (`_ebem_cards.py`) | the price columns restated in another unit |

Regenerate the fixtures from the current card before adjusting a regex, and keep
the test-encoded illustrative values in sync with the new card.
