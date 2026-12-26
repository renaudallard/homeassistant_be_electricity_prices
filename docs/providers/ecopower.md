# Provider: ecopower

This document is a maintenance reference for the Ecopower supplier extractor
(`providers/ecopower.py`, with its card readers in `providers/_ecopower_cards.py` and
`providers/_ecopower_overlays.py`). Ecopower is a Flemish citizen cooperative that sells two residential
electricity products, both published as monthly PDF tariff cards behind a rotating CDN URL and
linked from two public price pages. This doc explains what the extractor fetches, how it parses
each card, the injection and VAT conventions that make Ecopower an outlier among the suppliers,
and the historical-bug land mines a future maintainer must respect when a card layout changes.

Read alongside:

- [../provider-framework.md](../provider-framework.md): the `SupplierExtractor` protocol, the
  snapshot dataclasses (`VariableRates`, `DynamicRates`, `InjectionRates`, `DsoOverlay`,
  `TaxOverlay`), and the shared `_pdf.py` helpers.
- [../pricing-model.md](../pricing-model.md): how `compute_breakdown` consumes the snapshot,
  including the VAT scaling that Ecopower's HTVA cards depend on.

## Overview

Ecopower sells residential electricity in **Flanders only** (`_ECOPOWER_REGIONS =
frozenset({REGION_FLANDERS})`, `ecopower.py`). `fetch()` rejects any other region up front
(`ecopower.py`), and `EXTRACTOR.regions()` returns just Flanders because both contracts
declare `regions=_ECOPOWER_REGIONS` (`ecopower.py`).

The two products (module docstring, `ecopower.py`):

1. **Groene burgerstroom** (green citizen power): a half-fixed, half-indexed tariff against the
   monthly RLP-weighted Belpex Day-Ahead average. Modelled as a `variable` contract. A new card
   is published every month.
2. **Dynamische burgerstroom**: a quarter-hourly EPEX Day-Ahead dynamic tariff (quarter-hourly
   since the SDAC 15-minute market switch of 2025-10-01). Modelled as a `dynamic` contract. The
   card is republished only when the formula, DSO or tax rates change.

Both cards print all amounts **HTVA** (ex-VAT). Ecopower is the cooperative outlier here: every
other supplier publishes TVAC and sets `vat_rate=0.0`. Ecopower sets `vat_rate` to the rate its card
states for households ("Particuliere klanten betalen 6% btw", `_VAT_RE`), 0.06 today, in the tax
overlay so `compute_breakdown` scales the per-kWh energy and levies up to TVAC (module docstring
`_ecopower_overlays.py`; `_extract_taxes` `_ecopower_overlays.py`). Residential injection is VAT-exempt,
so injection formulas are stored unscaled.

That `vat_rate=0.06` also makes Ecopower the one residential card where `_resolve.apply_vat` is **not**
a no-op: it grosses every flat annual fee (the yearly fee, data management, capacity, the prosumer
forfaits) once per entry, because those never reach `compute_breakdown`'s per-kWh factor. So the
extractor must store flat fees exactly as the card prints them. It used to bake the 6% itself as
well, which billed it twice once the B2B work routed every snapshot through `apply_vat`: Fluvius
Antwerpen databeheer was served at `17,85 × 1,06² = 20,06` instead of `18,92`, overstating a 4 kW
entry by about 13,70 EUR/yr.

### Publication URLs

| Product | Price page (scraped) | Card filename pattern |
| --- | --- | --- |
| Groene burgerstroom (gbs) | `ecopower.be/groene-stroom/prijs-nieuw` (`_PRICE_PAGE`, `ecopower.py`) | `<YYYYMM|YYYYMMDD>[-MMDD]_gbs_tariefkaart.pdf` |
| Dynamische burgerstroom (dbs) | `ecopower.be/groene-stroom/dynamische-burgerstroom` (`_DBS_PAGE`, `ecopower.py`) | `<YYYYMM|YYYYMMDD>[-MMDD][a-z]?_dbs_tariefkaart*.pdf` |

Card PDFs live at a rotating `cdn.nimbu.io/.../<YYYYMM>_..._tariefkaart.pdf` URL that changes each
month, so the extractor never hardcodes a card URL. It scrapes the price page HTML to discover the
current card link, then downloads and parses that PDF. The `source_url` stored on the snapshot is
the resolved CDN URL, not the price page.

## Contracts

| id | label | kind | regions | quarter_hourly | spot_indexed_injection |
| --- | --- | --- | --- | --- | --- |
| `ecopower_burgerstroom` | Ecopower Groene Burgerstroom | `variable` | Flanders | n/a | True |
| `ecopower_dynamische_burgerstroom` | Ecopower Dynamische Burgerstroom | `dynamic` | Flanders | True | False (default) |

Constants: `_CONTRACT_ID` / `_CONTRACT_LABEL` (`ecopower.py`), `_DBS_CONTRACT_ID` /
`_DBS_CONTRACT_LABEL` (`ecopower.py`). The `EXTRACTOR` registration is at
`ecopower.py`.

Notes:

- **Groene burgerstroom** is a `variable` contract even though it is 50% fixed: `0,5 × 0,17 +
  0,5 × EPEX RLP`, the RLP-weighted EPEX DA mean of the card's own month. A definitive card is
  published only once its month is over, so the card served while a month runs is last month's
  and the rate it prints is last month's settled one. `_extract_energy` (`_ecopower_cards.py`)
  therefore keeps the printed rate as `current` and carries the formula (`formula_factor` 0,5,
  `formula_base` 0,085, both before VAT like every figure on the card) flagged `month_indexed`
  and `rlp_indexed` on the `columns` blend, and the registry sets `month_indexed_energy`, so an
  entry with an ENTSO-E key bills the running month on its own RLP mean and one without falls
  back to the printed rate. The `columns` blend reproduced Ecopower's printed EPEX RLP to within
  0,3 EUR/MWh over July to September 2026 (114,28 against 114,45, 134,93 against 135,11, 164,42
  against 164,69), where the Flemish curve alone ran 0,5 above and the distinct-curve mean 2
  below. A closed month is settled on the card's own figure: `fetch_for_month` reads the printed
  index and footnote 1's month (`printed_rlp_index`) into `index_realised`, the energy
  counterpart of the feed-in settlement below. A card resolved on the regulator's estimate
  rather than a settled month (the early June 2026 card, "Dit is de inschatting die de VNR
  maandelijks maakt") names no month and is flagged `provisional`.
- **Dynamische burgerstroom** sets `quarter_hourly=True` (`_ecopower_cards.py`). Ecopower's card
  multiplies the 15-minute EPEX DA spot, so the live price table, current / next-slot sensors and
  the cheapest-window service keep the native 15-minute slots. YTD billing stays hourly regardless
  (Home Assistant only retains hourly long-term statistics). See `DynamicRates` docstring,
  `_rates.py`. The cards up to September 2025 say "elk uur" instead: the product settled on the
  hourly EPEX DA price until the day-ahead market moved to quarter-hours, so both formula
  readers accept either word and such a card is stored with `quarter_hourly=False`, the product
  it was. Requiring "elk kwartier" left the archive unable to store September 2025. A cohort
  signed in those months locks that card's coefficients but not its grid: every month is settled
  on the grid of its own card, so today's is per quarter-hour.
- Groene Burgerstroom sets `spot_indexed_injection`; the dynamic contract does not, its
  energy formula collecting the ENTSO-E key already. The variable card's printed indicative is
  a fallback rather than a reason to skip the key: the credit resolves against a monthly mean
  that needs spots the energy leg never fetches.

No product has been retired. Both are Flanders-only by construction (there is no other region to
be limited to).

## Fetch strategy

```
fetch(session, contract_id, region)              ecopower.py
  region != Flanders                  -> ExtractorError
  ecopower_burgerstroom               -> _resolve_latest_pdf   -> parse_snapshot
  ecopower_dynamische_burgerstroom    -> _resolve_latest_dbs_pdf -> parse_dbs_snapshot
```

### Current card discovery

- **gbs** (`_resolve_latest_pdf`, `ecopower.py`): GET the price page HTML, read its card links
  with `_card_links` and `_CARD_RE` (`ecopower.py`) to collect every `(sort_key, YYYYMM, url)`
  triple, **drop any URL
  containing `inschatting`** (the next-month estimation preview), sort ascending and take the
  highest. A definitive card is published in arrears, so this is last month's card standing in
  for the running month (in October, September's). Label is `YYYY-MM`.
- **dbs** (`_resolve_latest_dbs_pdf`, `ecopower.py`): GET the dynamic product page, read its
  links with `_card_links` and `_DBS_CARD_RE` (`ecopower.py`), sort and take the highest. The
  dynamic formula is stable across months, so the newest card is the one in effect.

A link is the end of a double-quoted value from its first scheme on, stamped by the last card
name past that scheme; the dynamic name must be followed by a `.pdf` in the same value
(`_card_links`, `ecopower.py`). Each value is read on its own and once: as one pattern over the
page, a value without its closing quote, or with schemes or card names and nothing after them,
was read to its end again from every scheme and every name in it, the square of its length or
worse. A link off `_CARD_HOSTS` (`ecopower.py`) is passed over (`on_hosts`, `_links.py`): every
card in the archive and on both pages on 2026-11-06 came from `cdn.nimbu.io`, so a link to
another host, even over https, is one a changed page carries.

Both patterns accept a **six- or eight-digit** stamp. Ecopower named every card `YYYYMM_...` until
the August 2026 dynamic card arrived as `20260801_dbs_tariefkaart.pdf`; the six-digit pattern could
not match eight digits, so the resolver silently fell back to the January card and served its
pre-August tax block for eleven days. Nothing failed, because the January card is a real card that
downloads and parses. Ordering across the two widths goes through `_card_stamp_keys`
(`ecopower.py`), which pads the month-only form to `YYYYMM00` so a dated reissue outranks a
bare month card for the same month, and keys the month off the first six digits either way.

On 30 November 2026 Ecopower relinked the November dynamic card as
`20261101-1231_dbs_tariefkaart.pdf`, its first and last day ("Tariefkaart 1.11.2026 - 31.12.2026").
The patterns wanted the card name straight after the first day, so the resolver went back to the
August card, which still downloads and parses, and a January 2027 card named the same way would
never have been read. `_CARD_RE`, `_DBS_CARD_RE`, `_FAMILY_RE` and the prefix `discover` strips
from a family name now share one stamp, `_STAMP` (`ecopower.py`): six or eight digits, captured,
then an optional `-MMDD` last day, which is not captured and plays no part in ordering. Cards order by the day they start, which also
names their month. No gbs card has carried a last day so far; the price page shares the stamp so
it reads one the day it does. The card's text does not state a validity `parse_valid_until` reads,
so `valid_until` stays `None` on it, as on the August card.

`_CARD_RE` matches only the definitive `_gbs_tariefkaart.pdf` form. `_DBS_CARD_RE` additionally
allows an optional single-letter suffix after the stamp (e.g. `202501b_dbs_tariefkaart.pdf`) and
a trailing brand token (`..._dbs_tariefkaart_ecopower.pdf`); the letter is consumed but not
captured so ordering stays numeric (comment `ecopower.py`).

### Probe (freshness key)

`probe()` (`ecopower.py`) returns the card URL the fetcher would resolve:
`_resolve_latest_pdf` for the gbs contract, `_resolve_latest_dbs_pdf` for the dbs one. Both price
pages send a `Last-Modified` equal to the response's own `Date`, so a header key changed on every
call and every tick downloaded and parsed the card. The URL only moves with a publication: each
upload gets its own file id and query token, and the stamp moves with the month. On a failed
resolve the probe returns `None` and the coordinator's time-based TTL takes over.
`test_probe_keys_on_the_card_the_fetcher_resolves` (`tests/test_ecopower.py`) pins it.

### Historical fetch (`fetch_for_month`)

`fetch_for_month` (`ecopower.py`) supports the time-correct yearly-cost flow. Ecopower's
price pages retain roughly the last four months of cards, so an accessible (if shallow) archive
exists, and past months are billed at their own card rather than the current-snapshot proxy where
possible.

- **gbs** (`ecopower.py`): scrape `_PRICE_PAGE`, find the `_CARD_RE` matches whose month
  equals the requested one and whose URL is not an `inschatting` preview, take the highest stamp
  among them (a month can carry both a bare and a dated card), download and
  `parse_snapshot`. Then `archive_validity_check` (`_validity.py`) cross-checks that the parsed card
  actually covers the requested month, using Dutch month names (`_NL_MONTHS`, `_ecopower_cards.py`)
  for the textual fallback when `valid_until` is absent. This guards against the CDN serving the
  current card under a historical URL and mis-billing past consumption at current rates. Returns
  `None` when the listing lacks the month, the URL 404s, or the PDF does not parse.
- **dbs** (`_fetch_dbs_for_month`, `ecopower.py`): dynamic cards do not rotate monthly, so
  pick the most recent card whose **month** is not after the requested one (`yyyymm <= target`,
  taken from `_card_stamp_keys` rather than the raw stamp -- comparing the raw stamp excluded a
  `YYYYMMDD` card from its own month, since `"20260801" > "202608"`). That is the card that was
  billing then across a year-boundary rate change. Returns
  `None` before the earliest published card, or when the URL 404s or the PDF does not parse,
  like gbs; a transient fetch error is raised so the month is retried. There is no
  `archive_validity_check` step (the card-in-effect logic already picks the right one).

### Catalog discovery (`discover`)

`discover()` (`ecopower.py`) is a CI / live-check helper, not part of runtime pricing. It
scrapes both pages, emits `_CONTRACT_ID` when a gbs card is seen and `_DBS_DISCOVER_ID`
(`ecopower_dbs`, `ecopower.py`) when a dbs card is seen, and surfaces any **new**
`..._tariefkaart.pdf` family on either page as `ecopower_<family>` for the drift detector. The
baseline it diffs against is `DISCOVER_IDS = {_CONTRACT_ID, _DBS_DISCOVER_ID}`
(`ecopower.py`). A page that fails to fetch is logged and nothing is returned, which the live
check reports as a failed discovery: the family of the other page alone read as this one's being
withdrawn.

## Parsing

Two pure parsers, both exposed for unit tests:

- `parse_snapshot(text, source_url, publication_label)` (`ecopower.py`): gbs card.
- `parse_dbs_snapshot(text, source_url, publication_label)` (`ecopower.py`): dbs card. The
  tax block layout is identical, so it reuses `_extract_taxes`; only energy, DSO and injection
  parsers differ.

Both operate on layout-preserving pdfplumber text (`extract_pdf_text_layout`, `_pdf.py`;
fetched via `fetch_pdf_text_layout`, `_pdf.py`). pdfplumber is required because the cards use
rotated multi-column DSO and tax tables that a plain text extractor drops. Fixture tests read the
same layout text through `fixture_text(name, layout=True)` (`test_ecopower.py`).

### Fields extracted per card

| Snapshot field | gbs source | dbs source |
| --- | --- | --- |
| `energy` | `_extract_energy` (`_ecopower_cards.py`) -> `VariableRates.current` | `_extract_dbs_energy` (`_ecopower_cards.py`) -> `DynamicRates` |
| `dsos` | `_extract_dsos` (`_ecopower_overlays.py`) | `_extract_dbs_dsos` (`_ecopower_overlays.py`) |
| `taxes` | `_extract_taxes` (`_ecopower_overlays.py`) | same helper reused |
| `injection` | `_extract_injection` (`_ecopower_cards.py`) | `_extract_dbs_injection` (`_ecopower_cards.py`) |
| `valid_until` | `parse_valid_until` (`_validity.py`) | same |
| `publication_label` | passed in (`YYYY-MM`) | passed in |

### Energy parsing

**gbs** (`_extract_energy`, `_ecopower_cards.py`): the card prints a formula breakdown
`(50% vast aan 0,17 euro + 50% variabel aan 0,08472117 euro)` followed by the resolved figure
(illustrative `0,1274 euro/kWh` in the April fixture, `test_ecopower.py`). Three regexes,
tried in this order:

- `_ENERGY_RE` (`_ecopower_cards.py`): same-line `Groene burgerstroom ... <rate> euro/kWh`.
- `_ENERGY_VARIABEL_RE` (`_ecopower_cards.py`): the July 2026 layout, which broke the 50/50 split
  onto its own `VAST` and `VARIABEL` lines with the resolved rate trailing the VARIABEL half.
  It anchors on those two literal rows rather than merely skipping a line: a looser
  "label, then one or two lines" pattern matches `Kost WKK 0,00392 euro/kWh` two lines under the
  label on the same-line cards, which would bill the cogeneration levy as the commodity rate the
  moment the same-line regex missed (`test_variabel_layout_does_not_capture_the_wkk_levy`).
- `_ENERGY_SPLIT_RE` (`_ecopower_cards.py`): fallback for mid-2026 cards that moved the resolved
  rate onto the line **below** the `Afname Groene burgerstroom (...)` label.

The resolved number is used (not the formula components) because there is no live Belpex feed at
parse time, and carrying a variable cost without a live spot is what `VariableRates` is for.

The formula's own unit is the word printed straight after the fixed price and after the index,
past the index's footnote mark on the bracket cards (`vast aan 0,17 euro`, `variabel aan
0,09810780 1 euro)`, `VAST 50% × 0,17 euro`, `VARIABEL +50% × 0,18183624 euro`). Every card on
file from February to October 2026 (none of March) prints "euro" there, and `_energy_formula`
(`_ecopower_cards.py`, through `_in_euro`) accepts nothing else: a card printing "eurocent",
"euro/MWh" or no word keeps its printed rate and no formula, as when the formula does not read,
and `printed_rlp_index` settles nothing on it.

**dbs** (`_extract_dbs_energy`, `_ecopower_cards.py`): the card prints
`Dynamische burgerstroom elk kwartier 0,00102 × EPEX DA +0,004 euro/kWh` (illustrative,
`test_dbs_card_energy_is_dynamic_formula_htva`, `test_ecopower.py`). `_DBS_ENERGY_RE` (`_ecopower_cards.py`) captures factor, sign, base.

- **Factor is scaled by 1000** because the card multiplies EPEX DA in EUR/MWh while the pricing
  engine feeds the spot in EUR/kWh (`0,00102 × MWh = 1.02 × kWh`). The formula line states only
  the base's unit; EPEX DA's is on page 2, "De EPEX DA notering is de dagelijks bepaalde
  kwartierprijs voor elektriciteit in België (uitgedrukt in euro/MWh)", 3175 to 3456 characters
  after the factors, `euro/MWh` on all five cards from January 2025 to November 2026.
  `_DBS_INDEX_UNIT_RE` (`_ecopower_cards.py`) reads it, and a card stating another unit, or none,
  is refused like one whose formula does not read.
- The multiplication glyph is `×` (U+00D7); the regex accepts `[×xX*]` in case a re-render swaps
  it.
- The additive base sign is parsed through `SIGN_CHARS` / `parse_sign` (`_parse.py`)
  so a punctuation drift (hyphen vs en-dash vs U+2212) never flips the sign
  silently.
- Values stay HTVA; `vat_rate=0.06` scales them later. They are NOT pre-scaled.

The monthly subscription `Abonnementskost <n> euro/maand` (`_ABONNEMENT_RE`, `_ecopower_cards.py`)
maps to `yearly_fixed_fee` via `_extract_dbs_abonnement` (`_ecopower_cards.py`). Because
`yearly_fixed_fee` is summed as actual euros, the parser multiplies the monthly figure by 12 and
leaves it HTVA (`5 × 12 = 60,00`); `apply_vat` turns that into the `63,60` an entry is billed.

### DSO parsing

Ecopower maps all eight Fluvius sub-areas via `_DSO_LABELS` (`_ecopower_overlays.py`). Note the two
label-to-key mappings that are not literal transliterations:

| Card label | Canonical key |
| --- | --- |
| Fluvius Kempen | `DSO_FLUVIUS_IVEKA` |
| Fluvius Midden-Vlaanderen | `DSO_FLUVIUS_INTERGEM` |

The other six map by their obvious name. Tests assert all eight are present for both cards
(`test_ecopower.py`).

**gbs** (`_extract_dsos`, `_ecopower_overlays.py`): the card lists two networks per sub-area, a
DIGITAL METER block and an ANALOG METER block. The integration only models the **digital** path
(`_slice_between(text, "DIGITALE METER", "ANALOGE METER")`, `_ecopower_overlays.py`), which is where the
post-2024-mandatory-rollout majority of Flemish residential sits. Analog-meter users still get
realistic prices because Ecopower bills them the same energy rate; only network costs differ.

Digital row layout (comment `_ecopower_overlays.py`):

```
<label> | databeheer EUR/yr | capacity EUR/kW/yr | - | enkelvoudig EUR/kWh | uitsluitend_nacht EUR/kWh | [maximumtarief] | -
```

Row lookup, inside `_extract_dsos` (`_ecopower_overlays.py`). The optional `Maximumtarief` column
slides in between the exclusive-night rate and the trailing dash on rows where Fluvius publishes a
maximum (the Imewo April 2026 card has one, `test_ecopower.py`), so the row is asked for at
five figures and then at four; which one answers is what says whether the card printed a maximum.

Columns map to `DsoOverlay` (`_ecopower_overlays.py`):

- `data_management_per_year` = databeheer (as printed, HTVA; `apply_vat` grosses it)
- `capacity_eur_per_kw_year` = capacity (as printed, HTVA; `apply_vat` grosses it)
- `distribution_single` = enkelvoudig (unscaled)
- `distribution_exclusive_night` = uitsluitend-nacht (unscaled)
- `network_ceiling_eur_per_kwh` = maximumtarief (as printed, HTVA; optional, None on a row without
  one)
- `transport = 0.0` (Elia transport is rolled into distribution on Ecopower's card; there is no
  separate transport line, so it stays 0 rather than being double-counted by a guess,
  `test_ecopower.py`)

**dbs** (`_extract_dbs_dsos`, `_ecopower_overlays.py`): the dynamic card has only a digital block (a
dynamic contract requires a smart meter), sliced `_slice_between(text, "Nettarieven",
"Heffingen")` (`_ecopower_overlays.py`). The row layout differs (no separating dashes):

```
databeheer | capacity | afname enkelvoudig | afname uitsluitend-nacht | [maximumtarief] | injectietarief
```

The row is asked for at six figures and then at five (`_ecopower_overlays.py`); the four columns
read lead the row either way. The optional maximumtarief is skipped because
`resolve_vreg_network_ceiling` (`_resolve.py`) fills the VREG ceiling at read time, and the trailing
injection network tariff because `DsoOverlay` does not model it. Column mapping
(`_ecopower_overlays.py`):
`distribution_single` = column 3, `distribution_exclusive_night` = column 4,
`capacity_eur_per_kw_year` = column 2, `data_management_per_year` = column 1 (both as printed,
HTVA; `apply_vat` grosses them), `transport = 0.0`.

The dbs DSO block has a wrapped-label hurdle: on the narrower dynamic card pdfplumber wraps the
longest label `Fluvius Midden-Vlaanderen` across three lines (`Fluvius Midden-` /
`<numbers>` / `Vlaanderen`). `_DBS_WRAPPED_LABEL_RE` (`_ecopower_overlays.py`) plus the `.sub`
(`_ecopower_overlays.py`) stitches the two label fragments back around the rate row so the per-DSO
lookup sees one line. Tests assert the stitched row keeps its real rates
(`test_ecopower.py`).

Both DSO parsers leave out an area whose row does not read, and `fetch` refuses a live card
short of one of the eight Fluvius areas with `ExtractorError("Ecopower: DSO rows not found
for ...")` (`require_every_area`, `_parse.py`). A relabelled or reshaped row used to drop its
area quietly: the card was adopted with seven, and the entry on the missing area was left with
no network overlay while the last good card was gone from the cache. `fetch_for_month` refuses
the running month's card the same way on both cards (`running_month_short_of_an_area`), so the
last good card stands in. A past month's card keeps its short table: its energy is what the
month is billed on, and the month cache bills the missing area on the nearest card of the same
calendar year that prints it (`_with_nearest_area`, `snapshot_areas.py`). A table where no row
reads at all raises `no DSO row read`, since returning `{}` would let the backfill path silently
skip whole months (it swallows the resulting KeyError). `test_empty_dso_overlay_is_fatal`
renames `Fluvius` to `XXX`, and `test_a_live_card_with_one_area_unread_is_refused` and
`test_a_past_month_keeps_a_short_network_table` relabel `Fluvius West` on both cards
(`test_ecopower.py`).

### Tax parsing

`_extract_taxes` (`_ecopower_overlays.py`), shared by both cards. Regexes at `_ecopower_overlays.py`:

| TaxOverlay field | Card row | Regex | Required? |
| --- | --- | --- | --- |
| `federal_excise` | Bijzondere accijns, the row from 0 kWh (0 - 3.000 until October 2026, 0 - 20.000 from November) | `_FEDERAL_EXCISE_RE` | yes |
| `federal_excise_bands` | the "Bijzondere accijns verbruik tussen" rows (four until October 2026, three from November), in euro and excluding VAT like the excise | `excise_tier_bands` (`_parse.py`) | no |
| `energy_contribution` | Bijdrage op de energie (0,00 from August 2026, gone from the November 2026 gbs card) | `_ENERGY_CONTRIB_RE` | optional (0 if absent) |
| `flanders_renewables` | Kost GSC + Kost WKK | `_GSC_RE` + `_WKK_RE` | yes (both) |
| `energy_fund_eur_per_month` | Bijdrage Energiefonds euro/maand | `_FUND_RE` | optional (0 if absent) |
| `vat_rate` | Particuliere klanten betalen N% btw | `_VAT_RE` | yes in practice; if absent, `VAT_RATE_REDUCED` and `assumed_vat_rate` records it |

Wallonia and Brussels renewables stay 0 (Ecopower is Flanders-only, `test_ecopower.py`).

The excise is read off the row that starts at 0 kWh, whatever its upper bound. The law of
25 October 2026 flattened the household scheme, and the November cards print one rate from 0 to
20.000 kWh where the earlier ones had a row from 0 to 3.000, which a pattern pinned to that bound
refused (`test_the_november_2026_dbs_card_reads_the_flattened_excise`). Every row has carried the
same rate since August 2026, so `federal_excise_bands` is `None` and the law's excise
(`resolve_federal_excise`) bills the month.

GSC (Groenestroomcertificaten) and WKK (warmte-krachtkoppeling / cogen) certificate costs are the
Flanders renewable surcharge in disguise. They are printed in the energy block but passed straight
through per-kWh, so they belong in `flanders_renewables` rather than being baked into
`energy.current` (which would move their value silently when Fluvius changes the certificate
quota, docstring `_ecopower_overlays.py`). **Both are mandatory**: a missing GSC or WKK raises,
because treating them as optional would let a relabel silently drop a per-kWh charge
(the `ExtractorError` raise at `_ecopower_overlays.py`; `test_missing_gsc_or_wkk_surcharge_is_fatal`, `test_ecopower.py`).

### Injection parsing

**gbs** injection is a **monthly indicative** (`current`); from the July 2026 card the
credit is half fixed and half indexed on the month's SPP-weighted EPEX mean, and the two
halves are blended into one `factor`/`base` pair carrying `spp_indexed`, the printed
figure staying the fallback. `_extract_injection` (`_ecopower_cards.py`).

The card prints "euro" after both halves' values (`VAST 50% × 0,02 euro`, `VARIABEL +50% ×
0,11736873 euro`), checked like the energy formula's, and no unit at all after the SPP
formula's own figures. It does say the variable value is what that formula gives ("deze
waarde volgt de formule 0,9 × 0,14152081 [EPEX SPP 2] - 0,01"), so the formula is worked out
again at the index it prints (`formula_gives`, `_parse.py`), within `_SPP_FORMULA_FLOOR`
(2e-8 EUR/kWh) of the value: both are printed to eight decimals, and July to October 2026 land
within 9e-9. Under an SPP index of 11,1 EUR/MWh the variable value goes below zero, so it is
read with its sign. A card failing either check keeps its printed credit and no formula, as
one whose formula does not read.

A definitive card is published once its month has ended, so the SPP it prints in that
formula ("0,9 × 0,10051971 [EPEX SPP 2]") is the month's settled value, and footnote 2
names the month. `fetch_for_month` settles the closed month on it (`_settled`,
`ecopower.py`, through `printed_spp_index` and `settled_injection`): `index_realised`
carries the figure and the engine credits it instead of its own hourly SPP mean, which ran
0,04 to 0,06 c€/kWh above Ecopower's over July to September 2026. A card whose footnote
does not name the month asked for is flagged `provisional` and asked again. The live
`fetch` never settles: it serves last month's card for the running month, whose own index
is not that one. Since the archive's live capture of a month is therefore unsettled, the
extractor sets `settles_on_next_card` so such a row is asked again through
`fetch_for_month`.

The terugleververgoeding is a
feed-in credit the customer *receives*; Ecopower states it is never negative, but the card prints
it as a negative EUR/kWh figure because it sits in the energy/cost column where a credit shows as a
negative cost. The parser takes the magnitude (`abs`) so `current` holds a positive credit,
matching every other supplier's sign (`test_ecopower.py`). From July 2026, when half
the credit follows the SPP index, the card adds "De terugleververgoeding kan nooit negatief
zijn", and the parser sets `floor_at_zero` on that card (`_INJECTION_NEVER_NEGATIVE_RE`,
`_ecopower_cards.py`), so a month whose index takes the formula below zero is credited 0.

Three matching strategies, in priority order:

1. `_INJECTION_FIXED_RE` (`_ecopower_cards.py`): an authoritative `OPGELET t.e.m. <date> is de
   terugleververgoeding <value> euro/kWh en 100% vast` note. When present **and still in effect**
   (`_fixed_note_in_effect`, `_ecopower_cards.py`), this fixed value wins.
2. `_same_line_injection` (`_ecopower_cards.py`): the label line, under the post-May-2026 label
   `Injectie Groene Burgerstroom (terugleververgoeding)` (`_INJECTION_RE`) or the pre-May-2026
   label `Terugleververgoeding (digitale meter)` (`_OLD_INJECTION_RE`), whichever starts first.
   Each line is tried at its first label of each kind only (`_first_on_its_line`): a later one on
   the same line reaches nothing the first does not, so a line of labels is read once.
3. `_INJECTION_VARIABEL_RE` (`_ecopower_cards.py`): the July 2026 `VAST` / `VARIABEL` layout,
   mirroring `_ENERGY_VARIABEL_RE` and anchored the same way. Before it existed the whole block
   missed and `_extract_injection` returned `None`, which costs a solar user their entire feed-in
   credit with no error raised anywhere.
4. `_INJECTION_SPLIT_RE` (`_ecopower_cards.py`): split-layout fallback where the resolved value
   is on the line below the label.

All four use `SIGN_CHARS` for the leading sign, and non-ASCII minus glyphs are normalised to `-`
before `to_float` (`_ecopower_cards.py`). Returns `None` when nothing matches (injection is
nullable).

**dbs** injection is a **per-quarter-hour `factor*spot+base`** shape (the card credits "elk
kwartier"). `_extract_dbs_injection`
(`_ecopower_cards.py`) parses `Terugleververgoeding elk kwartier 0,00098 × EPEX DA - 0,015
euro/kWh` via `_DBS_INJECTION_RE` (`_ecopower_cards.py`). Same MWh->kWh factor scaling (`× 1000`),
on the same page-2 statement of EPEX DA's unit, and signed base as the consumption formula; a card
stating another unit returns `None` here, as one whose row does not read. The base can be negative
(the credit drops below zero at low spot, which the pricing engine respects). Stored unscaled (residential injection is
VAT-exempt). Sets `current=None`, `factor`, `base`, and a diagnostic `formula` string
(`test_ecopower.py`).

## Energy formula, overlays and injection summary

| Aspect | Groene burgerstroom (variable) | Dynamische burgerstroom (dynamic) |
| --- | --- | --- |
| Energy | `0,5 × EPEX RLP + 0,085`, `month_indexed` on the `columns` blend, the printed (last month's) rate as `VariableRates.current`; settled on the card's own index in `fetch_for_month` | `factor × spot + base` (EUR/kWh), `quarter_hourly=True`, plus `yearly_fixed_fee` |
| Fixed fee | none | Abonnementskost, 12 times the monthly figure, ex VAT as printed (`apply_vat` adds the 6% once) |
| DSO coverage | all 8 Fluvius sub-areas, digital-meter block | all 8 Fluvius sub-areas, digital-only block |
| Capacity / databeheer | flat euro fees, ex VAT as printed (`apply_vat` adds the 6% once) | same |
| Distribution | per-kWh, unscaled (pricing applies VAT) | same |
| Transport | 0.0 (rolled into distribution) | 0.0 |
| Tax overlay | federal excise + energy contribution + GSC+WKK renewables + energy fund, `vat_rate=0.06` | identical block, reused |
| Injection shape | monthly indicative (`current`), blended with the SPP-indexed pair on the 2026-07+ cards | per quarter-hour `factor × spot + base` |
| Prosumer / PV forfait | printed for a turning-back meter on the May to September 2026 cards (60 EUR/kVA/yr), not read | none |

The Groene burgerstroom cards of May to September 2026 print a supplier-side forfait for a
turning-back meter, "Forfait terugdraaiende meter 60,0 euro/kVA/jaar". It is not read, so
`supplier_prosumer_eur_per_kva_year` stays `None`: Flemish net metering is not modelled
(`fees._compensation_kva` bills a prosumer fee in Wallonia only). Flanders digital meters
(post-2024 SMR3) do not carry the compensation-regime prosumer tariff either
(`DsoOverlay.prosumer_eur_per_kva_year` docstring, `base.py`), so the extractor never sets
it. No Wallonia Tarif Impact or Brussels OSP applies (Flanders-only).

### VAT scaling: the recurring Ecopower gotcha

Because Ecopower publishes HTVA, **every** value is stored exactly as the card prints it and the
6% is applied once, downstream, by whichever layer bills that value:

| value | grossed by | where |
| --- | --- | --- |
| per-kWh energy, distribution, levies | `compute_breakdown` via `vat_rate=0.06` | `pricing._finalize_breakdown` |
| flat annual euro fees (yearly fee, data management, capacity, prosumer forfaits) | `_resolve.apply_vat`, once per entry | `providers/_resolve.py` |

The worked example: the same Fluvius databeheer prints `17,85` HTVA on Ecopower's card versus
`18,92` TVAC on other suppliers' cards, and `apply_vat` is what turns one into the other
(`_ecopower_overlays.py`; `test_ecopower.py`, `test_flat_fees_are_grossed_exactly_once_end_to_end`).

The extractor used to bake the 6% into the flat fees itself, on the reasoning that they bypass the
pricing engine's VAT factor. That was correct until the B2B work routed every snapshot through
`apply_vat`, which grosses exactly those fees — after which they were billed twice: databeheer
served at `17,85 × 1,06² = 20,06` instead of `18,92`, capacity at `55,51` instead of `52,36`,
overstating a 4 kW entry by about 13,70 EUR/yr (8,99 at the 2,5 kW Flemish floor, 19,99 at 6 kW).
**Do not reintroduce a `* 1.06` anywhere in this module.** If a flat fee looks 6% light, the bug is
that `apply_vat` is not reaching it, not that the extractor should pre-scale it.

## Quirks and historical bugs

Every non-obvious hazard the source comments flag:

- **HTVA cards, `vat_rate=0.06`.** Ecopower is the cooperative outlier. Do not blindly copy a
  TVAC-publishing supplier's `vat_rate=0.0` convention here (`_ecopower_overlays.py`).
- **`inschatting` next-month preview.** Around month-end Ecopower publishes an estimation card
  (`..._gbs_inschatting_tariefkaart_ecopower.pdf`) alongside the definitive one. The fetcher and
  `fetch_for_month` both drop any URL containing `inschatting`; `_CARD_RE` matches only the
  definitive form (`ecopower.py`). Test:
  `test_fetch_for_month_skips_inschatting_preview` (`test_ecopower.py`).
- **Issue #31, May 2026 injection relabel.** The injection row was renamed from
  `Terugleververgoeding (digitale meter)` to `Injectie Groene Burgerstroom (terugleververgoeding)`,
  which the old regex missed, so the injection price went unavailable. `_same_line_injection`
  now reads both labels (`_ecopower_cards.py`; `test_may_card_injection_label_is_matched`,
  `test_ecopower.py`).
- **Split-layout cards (mid-2026).** The resolved energy and injection values moved onto the line
  **below** their label. `_ENERGY_SPLIT_RE` and `_INJECTION_SPLIT_RE` are the fallbacks
  (`_ecopower_cards.py`; `test_split_layout_card_parses_energy_and_injection`,
  `test_ecopower.py`).
- **`100% vast` injection note vs the 50/50 variable formula.** On split-layout cards the label
  line carries only the 50/50 formula and the line below resolves the **variable** half, which
  only applies once Ecopower flips injection to 50% variable (from 1 July 2026). While the card
  prints `OPGELET t.e.m. <date> ... en 100% vast`, that fixed credit is authoritative and must
  win, or users get credited the variable value (illustrative `0,0329`) instead of the fixed one
  (illustrative `0,020`) they actually receive (`_ecopower_cards.py`;
  `test_split_layout_card_parses_energy_and_injection`).
- **Stale carried-over note.** A later month's card can still carry the old note while already
  printing the variable formula. `_fixed_note_in_effect` (`_ecopower_cards.py`) compares the
  card's own month (`Tariefkaart <month> <year>`) against the note's declared expiry (`t.e.m. <n>
  <month>`) and ignores a stale note, falling back to the variable value. The note names no
  year, so its expiry is read as the one nearest the card's month: the card's month or one of
  the next five is in effect, any other is past, so a December card's `t.e.m. 31 januari` runs
  into January and a January card's `t.e.m. 31 december` is the December gone. It returns `True`
  when staleness cannot be established (a card with no parseable month still trusts its note).
  Tests: `test_stale_fixed_injection_note_is_ignored_on_a_later_card` and
  `test_fixed_injection_note_expiry_crosses_the_year_end` (`test_ecopower.py`).
- **Injection sign / never-negative.** The card prints the credit in the cost column as negative;
  the parser takes `abs()` so a card that ever prints it positive is not flipped into a debit
  (`_ecopower_cards.py`).
- **`Maximumtarief` optional 7th column.** Slides into a DSO row where Fluvius publishes a maximum
  (Imewo April 2026). The parser stores it in `network_ceiling_eur_per_kwh`; misreading it as a
  rate would mis-align the distribution rate
  (`_ecopower_overlays.py`; `test_april_card_extracts_imewo_with_optional_max_column`,
  `test_ecopower.py`).
- **Wrapped `Fluvius Midden-Vlaanderen` label on the dbs card.** pdfplumber splits the long label
  across three lines on the narrower dynamic card; `_DBS_WRAPPED_LABEL_RE` stitches it
  (`_ecopower_overlays.py`).
- **Transport rolled into distribution.** Ecopower's card has no separate Elia transport line, so
  `transport=0.0`; do not invent a transport value or it double-counts (`_ecopower_overlays.py`;
  `test_ecopower.py`).
- **Digital-meter-only model.** Only the DIGITALE METER block is parsed; the ANALOGE METER block
  is ignored (same energy rate, different network cost, `_ecopower_overlays.py`).
- **MWh vs kWh factor scaling.** Both dbs formulas print the factor against EPEX DA in EUR/MWh, so
  factor is `× 1000` (`_ecopower_cards.py`). Forgetting this understates the spot component
  by 1000x.
- **dbs `yearly_fixed_fee` is absolute euros, stored HTVA.** It is summed without rescaling in the
  YTD path, so the parser multiplies out the 12 months (`_ecopower_cards.py`) and stops there:
  `apply_vat` adds the 6% once per entry. Multiplying it here as well billed it twice.
- **Fail-loud on empty DSO / missing GSC/WKK.** Both are deliberate guards against a silent
  backfill skip / silently-dropped mandatory charge (`_ecopower_overlays.py`).
- **`discover` finds nothing with a page unreachable.** The page is logged and the family of the
  other one is not returned alone, which would report its own as withdrawn (`ecopower.py`).
- **A card costs its length.** A pattern tried from every place it could start, split or
  backtrack to read the rest of a long run again from each: digits after the energy and feed-in
  labels, blanks around a sign or a plus, a label over and over on one line, an unclosed SPP
  bracket, `digitale meter` over and over with no figure after it, excise bands over and over,
  and on the price pages links with no closing quote or no card name, and in `discover` card
  links with no closing quote across a line break, whose family was cut with a pattern ending in
  `.*$` that ran to the break again from every card name (now `str.partition`). A long digit run under a
  wrapped network label was cut into four or more in every way (`_DBS_WRAPPED_LABEL_RE` now
  counts the row a character at a time). Each run is now read once: a figure from the start of
  its digits, a label's line up to the next such label (`_rest_of_line`), a footnote's gap up to
  the next footnote, an optional sign or plus with its blanks as one piece. A crafted card of
  100,000 characters takes milliseconds where it took seconds to hours
  (`test_a_crafted_card_is_read_in_time_linear_in_its_length`, `test_ecopower.py`).

## Test fixtures

Fixtures under `tests/fixtures/` exercised by `tests/test_ecopower.py`:

| Fixture | Card variant | Exercises |
| --- | --- | --- |
| `ecopower_burgerstroom_apr.pdf` | April 2026 gbs, same-line layout | energy resolved rate, all 8 DSOs, Antwerpen + Imewo (optional-max) columns, HTVA taxes, positive injection credit, fail-loud guards |
| `ecopower_burgerstroom_may.pdf` | May 2026 gbs, relabelled injection row (#31) | injection label match |
| `ecopower_burgerstroom_jun_split.pdf` | June 2026 gbs, split layout + `100% vast` note | split-layout energy/injection, fixed-note precedence, stale-note handling (relabelled to July in one test) |
| `ecopower_burgerstroom_jul.pdf` | July 2026 gbs, `VAST` / `VARIABEL` layout, injection gone 50% variable | VARIABEL-layout energy + injection, and the WKK-capture regression guard (`test_ecopower.py`) |
| `ecopower_burgerstroom_feb.pdf` | Feb 2026 gbs | `fetch_for_month` happy path |
| `ecopower_burgerstroom_nov.pdf` | Nov 2026 gbs, no Bijdrage op de energie row, flattened excise | absent contribution read as 0 (`test_ecopower.py`) |
| `ecopower_dynamische_burgerstroom_jan.pdf` | Jan 2026 dbs, dynamic + wrapped Midden-Vlaanderen label | dynamic formula, subscription fee, dynamic injection, wrapped-label stitch, dbs taxes, dbs `fetch_for_month` |

`fetch_for_month` tests also use inline HTML listings `_LISTING_HTML` (`test_ecopower.py`)
and `_DBS_LISTING_HTML` (`test_ecopower.py`) with a stub `_Session` / `_Resp`, patching
`fetch_pdf_text_layout` to return fixture text. `_DBS_LISTING_HTML_RANGED` is the dynamic page's
four card links as served on 8 December 2026, the November card named with its last day.

## When the card changes, look here

Ranked by likelihood of breaking when Ecopower re-renders a card:

1. **Energy rate moved or relabelled** -> `_ENERGY_RE` / `_ENERGY_VARIABEL_RE` /
   `_ENERGY_SPLIT_RE` (`_ecopower_cards.py`)
   for gbs, `_DBS_ENERGY_RE` (`_ecopower_cards.py`) for dbs. A `raise ExtractorError("could not
   parse ... rate/formula")` is the symptom; "EPEX DA stated in ..., expected euro/MWh" means
   page 2 restated the index's unit (`_DBS_INDEX_UNIT_RE`). A gbs card that keeps its rate but
   loses `month_indexed` printed a unit other than "euro" after a formula figure (`_in_euro`).
2. **Injection label / layout / note changed** -> `_INJECTION_RE`, `_OLD_INJECTION_RE`,
   `_INJECTION_SPLIT_RE`,
   `_INJECTION_FIXED_RE`, `_fixed_note_in_effect` (`_ecopower_cards.py`). Injection is nullable,
   so a miss shows as an unavailable injection sensor, not a hard error (watch for silent loss).
   A July-layout credit that keeps its figure but loses `spp_indexed` printed a unit other than
   "euro" after a half's value, or a value its SPP formula no longer gives back.
3. **DSO table column shuffle or new sub-area label** -> `_DSO_LABELS` (`_ecopower_overlays.py`),
   the gbs row widths (`_ecopower_overlays.py`), the dbs row widths + `_DBS_WRAPPED_LABEL_RE`
   (`_ecopower_overlays.py`). Symptom: `Ecopower: DSO rows not found for [...]` on the live
   card, `Ecopower: no DSO row read` on any.
4. **Tax row relabelled** -> `_extract_taxes` regexes (`_ecopower_overlays.py`). Symptom: `could not
   parse Ecopower federal tax block` or `GSC/WKK renewable surcharge`.
5. **Card filename family or price-page structure changed** -> `_STAMP`, `_CARD_RE`,
   `_DBS_CARD_RE` (`ecopower.py`), `_resolve_latest_pdf` / `_resolve_latest_dbs_pdf`
   (`ecopower.py`), and `discover` (`ecopower.py`). Symptom: `no Ecopower
   tariefkaart link found`, or nothing at all when an older card still matches: the live check's
   newest-listed-card rows (`scripts/live_check.py`) then report a newer card on the page.
6. **VAT rate change (no longer 6%)** -> nothing to edit: `_extract_taxes` reads the
   rate the card states for households (`_VAT_RE`), and both `compute_breakdown` and
   `apply_vat` read it from the snapshot. A reworded sentence falls back to
   `VAT_RATE_REDUCED` and records it in `assumed_vat_rate`.

All EUR figures above (0,1274 energy, 0,1378 split energy, 0,02 / 0,0329 injection, 17,85 / 18,92
databeheer, 49,40 / 54,20 / 50,12 capacity, 60,00 HTVA / 63,60 TVAC subscription) come from source
comments or test assertions and are **illustrative** only; no price lives in the extractor source.
