# Provider: cociter

This document is the maintenance reference for the Cociter tariff extractor
(`providers/cociter.py`). It describes what the extractor fetches, how it parses
Cociter's monthly PDF cards, the exact shape it produces, and every non-obvious
quirk a future maintainer needs when Cociter changes its card layout. Read it
alongside the provider framework and pricing docs it plugs into:

- [../provider-framework.md](../provider-framework.md): the `SupplierExtractor`
  protocol, the shared dataclasses (`SupplierSnapshot`, `EnergyRates`,
  `DsoOverlay`, `TaxOverlay`, `InjectionRates`), and the PDF helpers.
- [../pricing-model.md](../pricing-model.md): how `compute_breakdown` consumes
  the snapshot (energy, DSO overlay, taxes, injection, prosumer forfait).
- [../data-sources.md](../data-sources.md): the ENTSO-E spot client that the
  dynamic contract and the spot-indexed variable injection depend on.

All numbers quoted below that appear in the source module or its tests are
labelled illustrative. The codebase stores no prices; every EUR value shown
here is copied from a source comment or a test assertion for orientation only.

## Overview

Cociter is a Wallonian citizen energy cooperative. It sells only in Wallonia,
so all three contracts set `regions=_COCITER_REGIONS`, defined as
`frozenset({REGION_WALLONIA})` (`cociter.py`,
`cociter.py`) and
`EXTRACTOR.regions()` (the union over contracts, see
`base.py`) resolves to Wallonia alone.

Cociter publishes one PDF card per (product, month) under predictable
filenames on a single listing page (`cociter.py`):

```
https://www.cociter.be/electricite/cartes-tarifaires/
    RCVar_YMR_Coop-YYMM-fr.pdf   variable contract (BELIX-indexed)
    RCVaI_SM3_Coop-YYMM-fr.pdf   variable trihoraire (BELIX on the CWaPE bands)
    RCDyn_SM3_Coop-YYMM-fr.pdf   dynamic contract (quarter-hourly BELPEX)

The filename patterns accept an optional `-<n>` before `.pdf`: Cociter's site is WordPress, which appends `-1`, `-2`, ... when a file is re-uploaded under an existing name, and July 2026's dynamic card is published as `RCDyn_SM3_Coop-2607-fr-1.pdf`. Requiring `-fr.pdf` to follow the month immediately dropped that month from the archive silently, so the year-to-date walk billed July at the current card. When both the original and a re-upload are listed the **suffixed** URL is the newer file, so every path that resolves a card ranks on that counter via `_dedup_rank`: `fetch_for_month` takes the highest suffix for the requested month, and `_find_latest` (which backs both the live `fetch` and the `probe` freshness key) sorts on `(month, counter)`. Sorting on the month alone left ties in listing order, so the live card and the archived card for the SAME month could be different files -- and when the index lists the newest first, the live price came off the superseded one and the probe pinned the cache to it. A re-upload is not always an improvement, though: July 2026's dynamic card was republished with the index renamed from `QUARTER HOURLY BELPEX` to `15 MIN BELPEX`, the meter labels dropped and the injection prose moved below its own formula, so it does not parse. `fetch_for_month` therefore walks its candidates newest-first and falls through on a parse failure, ending with the unsuffixed URL derived from the same `-N` convention — the original is still served, Cociter just stopped linking it. A healthy month still costs exactly one fetch. The injection pattern keeps its mandatory `Compteur` label through all of this: made optional it matches the **consumption** formula on that card and bills a 1,03 × +3 feed-in.
```

`YYMM` is a 2-digit year followed by a 2-digit month, e.g. `2604` for April
2026. Each card carries the energy formula plus the full DSO and tax overlay
for every Wallonian DSO Cociter serves (AIEG, AIESH, ORES, RESA, REW). All
printed values are VAT-inclusive (TVAC), which is why the produced
`TaxOverlay.vat_rate` is `0.0` (see [Tax overlay](#tax-overlay)).

Both the current-card fetch and the historical archive fetch scrape the same
listing page; there is no JSON or CMS API. The listing is HTML with plain
`<a href>` links, so discovery is a regex over the page body.

## Contracts

| id | label | TariffKind | regions | spot_indexed_injection | quarter_hourly | notes |
|----|-------|------------|---------|------------------------|----------------|-------|
| `cociter_variable` | Cociter Tarif Variable | `variable` | Wallonia | `True` | n/a | BELIX-indexed monthly variable energy. Publishes per-meter indicative rates (mono, bi-hourly, exclusive-night). Injection is a `factor*spot+base` BELPEX formula with no printed monthly indicative, which the card says varies each hour until May 2026 and each quarter hour since (on the QUARTER HOURLY BELPEX from August 2026), credited here per hour; so it needs an ENTSO-E spot: hence `spot_indexed_injection=True` (`cociter.py`). |
| `cociter_variable_impact` | Cociter Tarif Variable Trihoraire | `tou_impact` | Wallonia | `True` | n/a | BELIX-indexed on the three CWaPE Impact bands (PIC / MEDIUM / ECO), one formula each. First card published for September 2026 (`RCVaI_SM3_Coop-2609-fr.pdf`; the family was `RCVaI_YMR` until Cociter renamed every card of it on 10 December 2026 and took the old files down. The old name is still matched, because the archive replays its September to November rows against stored listings that link only it). Same injection block as the variable card, hence the same flag. Carries the variable card's note (7) too, so `ImpactRates.month_indexed` is set and the three formulas re-price on the delivery month's BELIX through `_month_indexed_leg` when the entry holds an ENTSO-E key; the printed bands are last month's index and stand only without one. |
| `cociter_dynamic` | Cociter Tarif Dynamique | `dynamic` | Wallonia | `False` (default) | `True` | SMR3 quarter-hourly BELPEX dynamic contract. Bills on the native 15-minute Belpex grid, so `DynamicRates.quarter_hourly=True` (`cociter.py`). Dynamic contracts already collect the ENTSO-E key via the energy formula, so `spot_indexed_injection` stays `False`. |

Both variable cards carry `month_indexed_energy`, the registry twin of the parsed
`month_indexed`, which offers the optional ENTSO-E key on every solar regime.

No product is retired. All three are Wallonia-only by design, not by
regression. Contract ids are canonical throughout the integration; the
`_CONTRACT_PATTERNS` map (`cociter.py`) binds each id to the filename
regex used for discovery, fetch, and probe.

The trihoraire family name is one letter from the variable one, `RCVaI`
against `RCVar`, and the patterns run `IGNORECASE`: `i` is still not `r`, so
they cannot collide, and `test_cociter_discover_returns_known_family_ids`
pins that they resolve to different contract ids.

The `spot_indexed_injection=True` flag on both variable contracts is load-bearing
for the config flow: it makes the wizard offer the ENTSO-E API-key step on the
injection regime even though the energy side is "just" variable
(`_rates.py`). Do not drop it; without a spot curve the variable card's
injection cannot be priced and would silently zero the solar credit (see the
[spot-indexed injection invariant](#injection)).

## Fetch strategy

### Current card: `fetch`

`fetch` (`cociter.py`) looks up the filename pattern for the requested
`contract_id`, calls `_find_latest` to pick the newest matching PDF, downloads
it with `fetch_pdf_text`, and hands the extracted text to `parse_snapshot`. An
unknown `contract_id` raises `ExtractorError` (`cociter.py`), covered
by `test_unknown_contract_raises`.

`_find_latest` (`cociter.py`) fetches the listing HTML once, runs the
contract's regex (`_VAR_RE` / `_DYN_RE`, `cociter.py`) to collect every
`(url, yymm)` pair, sorts by the `YYMM` string, and returns the last (newest).
Because `YYMM` is fixed-width and zero-padded, lexical sort equals
chronological sort within a century. It raises `ExtractorError` when the
listing links no matching card (`cociter.py`). Only a link on Cociter's own
site counts (`_listed`, through `on_page_site` in `_links.py`): every card the
index has linked, in the card archive and live on 2026-11-06, sits on
`www.cociter.be`, so a link to another host is one a changed page carries and
is not followed.

### Freshness probe: `probe`

`probe` (`cociter.py`) is the cheap freshness key the coordinator
calls hourly. Cociter's listing returns no `Last-Modified` or `ETag`, so the
probe GETs the listing and returns the latest matching PDF URL. The URL embeds
`YYMM`, so any monthly rotation flips the probe key and triggers a refetch. On
any fetch error it returns `None` (`cociter.py`), letting the
time-based TTL take over rather than wedging the coordinator. This is a real
probe (unlike API-only suppliers whose `probe` is `None`); see
[../coordinator.md](../coordinator.md) for how the key gates `fetch`.

### Historical archive: `fetch_for_month`

Cociter keeps every monthly card linked on the same listing page, so a real
archive exists (unlike overwrite-in-place suppliers). `fetch_for_month`
(`cociter.py`) builds the target `YYMM` from the requested
`year_month`, fetches the listing, finds the URL whose `YYMM` suffix matches,
downloads and parses it, then runs `archive_validity_check` to confirm the PDF
really covers the requested month.

It returns `None` (so the coordinator falls back to the current snapshot as a
proxy) in every soft-failure case:

- unknown contract id (`cociter.py`),
- listing fetch fails (`cociter.py`),
- the listing does not link the requested month (`cociter.py`),
- the PDF 404s or does not parse (`cociter.py`),
- `archive_validity_check` rejects the card as not covering the month
  (`cociter.py`).

A transient failure is not one of them: a timeout, a reset or a 5xx on the
listing or the card (`is_transient_fetch_error`, `providers/_pdf.py`) is raised,
so the month cache retries the month instead of caching it as absent.

A month-indexed card (Variable, Trihoraire) is then settled on the card that
follows it (`_settle_on_next_card`). Note (7) bills the delivery month on its
own BELIX while the card prints its rates on the month before's, and the next
card prints that BELIX and names the month: "156,41 ... dans ce cas-ci
septembre 2026". `published_belix` (`_cociter_settle.py`) reads both (the
value's gap to its bracket is one run that stops at the next `x BELIX`, so a
row of them costs its length), and when
the month matches, `settled_energy` (`_settle.py`) rebuilds every printed row through its own
formula at that value (`index_realised` records it on both cards); the
card's price ceiling stays with the engine. Over January to
September 2026 the printed mono rate ran between 1,86 c/kWh over and 2,15 c/kWh
under the settled one. The next card comes out of the listing already fetched.
While it is not published the month keeps its printed rates and is returned
`provisional=True`, so the monthly cache asks again; a next card naming another
month settles nothing. The extractor sets `settles_on_next_card`. The dynamic
card bills the quarter-hour spot and asks for no second card.

`archive_validity_check` (`_validity.py`) is two-tier: if the parsed
`valid_until` is present it must fall in the requested month; if it is missing
it falls back to a textual month-name mention via `text_mentions_month`, using
the French month names `_FR_MONTHS` (`cociter.py`). This guards against a
CDN serving a substituted current card under an archived URL, which would
otherwise mis-bill past consumption.

The three `fetch_for_month` tests (`test_cociter.py`) exercise: a
matching listing URL returning a parsed snapshot with the right
`publication_label`, a missing month returning `None`, and an unknown contract
returning `None`. The listing fixture `_LISTING_HTML` (`test_cociter.py`)
is inline HTML with three `RCVar_YMR_Coop-YYMM-fr.pdf` links. The settlement
is pinned by `test_a_closed_month_settles_on_the_belix_the_next_card_prints`,
`test_a_trihoraire_month_settles_each_band_on_the_next_card`,
`test_a_month_its_card_prints_capped_settles_on_the_next_card` and
`test_a_month_waits_for_its_next_card_and_ignores_one_naming_another`.

### Product discovery: `discover`

`discover` (`cociter.py`) is the new-product tripwire. It fetches the
listing and regexes every `RC<family>_<suffix>_Coop-<digits>-(fr|nl).pdf`
filename, mapping known families (`RCVar_YMR`, `RCVaI_SM3` and the older `RCVaI_YMR`, `RCDyn_SM3`) back to contract ids
via `_DISCOVER_FAMILIES` (`cociter.py`) and surfacing any unknown
family verbatim. An unrecognised family in the output means Cociter has added a
product the integration does not yet model. A family is read from where its
letters start, so a listing costs its length: tried from every `RC` of a long
run of letters, the run was read again from each.

## Parsing

`parse_snapshot` (`cociter.py`) is the pure, test-exposed parser. It
assembles a `SupplierSnapshot` from six sub-parsers. The mapping of snapshot
field to helper:

| Snapshot field | Helper | Source |
|----------------|--------|--------|
| `energy` | `_extract_energy` | `cociter.py` |
| `dsos` | `_extract_dsos` (+ `_extract_transport`) | `cociter.py` |
| `taxes` | `_extract_taxes` | `cociter.py` |
| `injection` | `_extract_injection` | `cociter.py` |
| `supplier_prosumer_eur_per_kva_year` | `_extract_supplier_prosumer` | `cociter.py` |
| `valid_until` | `parse_valid_until` (shared) | `_validity.py` |

Shared numeric helpers: `to_float` (`_parse.py`) parses Belgian decimals
(`15,93`) and strips every Unicode space variant used as a thousands separator;
`parse_sign` (`_parse.py`) turns any hyphen/dash/Unicode-minus into
`-1.0`; `SIGN_CHARS` (`_parse.py`) is the character class of accepted sign
glyphs. `fetch_pdf_text` (`_pdf.py`) downloads the PDF and extracts
text with pypdf off the event loop.

### Energy: `_extract_energy`

The yearly abonnement is common to the three products, matched by
`(\d+,\d+) €/an ... TVAC` (`cociter.py`), read from the start of its
digits. A miss is fatal
(`ExtractorError`, `cociter.py`) rather than a silent zero standing charge.
The comment notes the abonnement is 53,00 EUR/an TVAC (illustrative), and the
variable test pins `yearly_fixed_fee == 53.0` (`test_cociter.py`).

For `cociter_variable` (`cociter.py`), four indicative per-meter rates
are matched against their French row labels, all in c€/kWh and divided by 100
to reach EUR/kWh:

| Meter | Label regex anchor | Result field |
|-------|--------------------|--------------|
| mono | `Compteur monohoraire` | `current` (required) |
| bi-hourly peak | `Heures pleines` | `peak` (optional) |
| bi-hourly off-peak | `Heures creuses` | `offpeak` (optional) |
| exclusive night | `Compteur exclusif nuit` | `exclusive_night` (optional) |

Each row is read by `_row` (`_cociter_rows.py`): its label, then the first
figure or formula after it on the same line, the gap between them stopping at
the next copy of the label, which finds the same figure. A row's figures are
read from the start of their digits. So a card costs its length: open to the
end of the line, a line of labels was read to its end again from each, and a
long number again from every digit. `_cociter_rows.py` holds the per-meter
readers `cociter.py` calls (`_indicative`, `_optional_indicative`,
`_coefficients`, `_belix_band_coefficients`, `_price_ceilings`).

Only the mono rate is mandatory (`_indicative`); the others are `None`
when absent so pricing falls back to `current`. Each rate is the figure the
row prints after its BELIX, the first two figures on the row with only blanks
between (`_PRICE_TAIL`), whatever the formula before them says. Each row's
BELIX formula is read into the coefficients a month is billed on
(`_coefficients`), and the mono one into the diagnostic `formula` string; the
pattern accepts any `SIGN_CHARS` sign between BELIX and the base and captures
the VAT percentage the card prints. The variable test pins the four rates as
illustrative TVAC values (`test_cociter.py`).

For `cociter_variable_impact` the energy leg is `ImpactRates`, built by
`_impact_energy`. The card prints one BELIX row per CWaPE band -- `Heures PIC
(0,1 x BELIX + 5) + 6% TVA 129,32 19,0079 c€/kWh` -- so each band is the
variable card's mono row over again, and the conversion is identical: the
coefficients print c€/kWh against a BELIX in EUR/MWh, so the factor takes a x10
and the base a /100, with the VAT printed outside the parens landing on both
(PIC: `0,1 * 1,06 * 10 = 1,06` and `5 * 1,06 / 100 = 0,053`, illustrative).
All three bands are mandatory: defaulting one to another's rate would bill a
third of the day wrong, so a miss raises like the injection and tax parsers.

The card also prints a `Compteur exclusif nuit` row carrying the ECO formula.
It is deliberately not parsed: `ImpactRates` has no exclusive-night slot, and a
`tou_impact` contract offers only the dynamic (SMR3) meter in the config flow
(`flow_schemas.py`), so a dedicated night circuit cannot be configured on
one. Adding the field would be unreachable code.

The `Prix maximum` column IS parsed, on both cards. The card caps supply at
26,5 c€/kWh TVAC (footnote 8, "si le Belix venait a augmenter au point que
l'application du prix variable donne une valeur superieure au prix maximum,
c'est le prix maximum qui s'applique"). `_price_ceilings` (`_cociter_rows.py`) reads it for the four
variable meter rows and the three Impact bands, and `ImpactRates` gained
`ceiling_pic` / `ceiling_medium` / `ceiling_eco` alongside the `ceiling_*`
columns `VariableRates` already had.

The column is the SECOND `c€/kWh` figure on the row, after the indicative, and
it arrived with the September 2026 cards: the December 2025 and April 2026
issues end the row at the indicative. A card that does not print it yields
`None`, never `0.0`, so an older issue stays uncapped instead of clamping every
kWh to zero, and the dynamic card carries no cap at all. At the September 2026
BELIX the cap sits 7 to 11 c€/kWh above the billed rate, so it binds only in a
price spike: above a BELIX monthly mean of about 267 EUR/MWh on the mono row
and about 200 on the Impact PIC band.

The December 2026 trihoraire card is the first whose cap binds, and it
contradicts itself on the cap's VAT basis. Its PIC row reads `Heures PIC (0,1 x
BELIX + 5) + 6% TVA 232,86 28,0900 c€/kWh 26,5 c€/kWh`, under the column
headed `Prix maximum (8) TVAC`. The formula gives 29,98 c€/kWh at that BELIX,
and the 28,09 printed is 26,5 x 1,06: the column says the cap includes VAT,
the row's own price applies it before VAT. Read the first way the PIC cap binds
above a BELIX of 200 EUR/MWh, the second way above 215. The engine caps at
26,5 c€/kWh TVAC, as the column says: a price shown to a consumer is the total
with VAT (Code of Economic Law, art. VI.4), so the row's 28,09 is the card's own
slip, and its band bills the formula up to that cap.

For `cociter_dynamic` (`cociter.py`) the SMR3 formula
`(factor x QUARTER HOURLY BELPEX sign base) + N% TVA` is parsed. Note the
regex tolerates the pypdf-split spelling `QUARTER HOURL Y` (the space inside
"HOURLY") via `QUARTER\s*HOURL\s*Y`. The unit conversion (`cociter.py`)
is the subtle part:

- BELPEX is quoted in EUR/MWh in the card; the spot the pricing engine uses is
  already EUR/kWh, so the factor is multiplied by 10.
- The card prints c€/kWh and applies VAT after the parentheses, so both factor
  and base are multiplied by the VAT multiplier `1 + N/100`.
- Net: `factor = factor_pdf * vat_mult * 10`, `base = base_c * vat_mult / 100`.

`test_dynamic_extracts_factor_and_base` (`test_cociter.py`) pins the
result literally: from `(0.103 x BELPEX + 3) x 1.06`, `factor == 1.0918` and
`base == 0.0318` (illustrative), and it checks `factor*0.10 + base == 0.14098`
at a spot of 100 EUR/MWh so a unit-conversion swap cannot cancel out. The
`quarter_hourly=True` flag (`cociter.py`) keeps the native 15-minute slots
(see `DynamicRates`, `_rates.py`).

### The units the cards state

Those scales are the ones the cards state, and each is read off the card
rather than assumed (`_cociter_rows.py`, `_cociter_settle.py`):

- The formulas give c€/kWh, from the box the formula table hangs under,
  "Coût de l’énergie proportionnel à la consommation (en c€/kWh)", whose
  first word starts 461 to 819 characters ahead of a formula on every card
  since September 2024 (`_FORMULA_UNIT_RE`). The renewables contribution's
  own c€/kWh sits between, so the box is matched by its words.
- Each variable and trihoraire row prints its rate at the BELIX in c€/kWh,
  one space after the figure (`_PRICE_UNIT_RE`).
- The BELIX is in €/MWh, as the footnote under the table says: "Il est
  exprimé en €/MWh." (`belix_in_eur_per_mwh`). It is compared with its
  whitespace folded, since the notes print "€/ MWh" too. Its figure must
  also be the size of one in €/MWh, 30 or more (`belix_sized`): the lowest
  a card has printed is 61,07, and a BELIX restated in c€/kWh on every row
  along with every factor gives each printed rate back.
- The BELPEX the dynamic and feed-in formulas multiply is in €/MWh, as the
  notes near the end of the card say: "Les cotations journalières BEL PEX
  sont exprimées en €/MWh." on the variable and trihoraire cards, "Les
  cotations quart-horaire QUARTER HOURL Y BELPEX sont exprimées en €/MWh." on
  the dynamic one (`_BELPEX_UNIT_RE`, `cociter.py`). It is the only such
  sentence on a card, 5639 to 12069 characters past the formulas.

Those spellings are the only ones accepted. A variable or trihoraire formula
under a statement in another unit, or with one gone, is dropped as an
unreadable one is and its printed rate bills; the dynamic formula, which has
no printed rate, is refused with `ExtractorError`. A rate in another unit
refuses the card on the mono row and on every trihoraire band, and is left out
with its formula on the other variable rows. It used to be read as the first
figure in c€/kWh on the row, which passed a restated rate over for the "Prix
maximum" column and billed the cap. A next card whose footnote no longer says
€/MWh, or whose BELIX is too small for one, settles nothing. A BELPEX in
another unit, or no longer stated, refuses the card, dynamic or variable,
since the feed-in formula is read on it too.

A formula restated with those statements left as they were still has to give
back the rate its row prints at the BELIX beside it (`formula_gives`,
`_parse.py`), or it is dropped the same way. Over every archived row the
formula gives the printed rate within 4,7e-6 of it, the rate being rounded to
four decimals, and `_PRICE_TOLERANCE` keeps four times that, with
`_PRICE_FLOOR` for a rate near zero. A formula ten times out misses by far
more.

A row past its cap prints the cap, not the formula's value, so its formula is
also kept where it gives more than the row's own `Prix maximum` and the row
prints that cap, as the column prints it or times the row's VAT
(`_held_to_cap`, `_cociter_rows.py`), within the same tolerance. The December
2026 PIC row above is one: its pair used to be dropped as a misread one is,
and since `month_indexed` on the trihoraire card needs all three pairs, MEDIUM
and ECO lost their month indexing with it and December was never settled on
the next card. Any other mismatch still drops the formula, a formula under the
cap it would be held to included, and the unit statements still have to hold.

### DSO overlay: `_extract_dsos`

`_extract_dsos` (`cociter.py`) parses one row per Wallonian DSO. The
DSO label to canonical registry key map is `_DSO_KEY` (`cociter.py`):

| PDF row label | Registry key |
|---------------|--------------|
| `AIEG` | `aieg` |
| `AIESH` | `aiesh` |
| `ORES` | `ores` |
| `RESA` | `resa` |
| `REW` | `rew` |

An assertion (`cociter.py`) enforces that this key set equals
`const.WALLONIA_DSO_KEYS`; if Cociter starts or stops serving a Wallonian DSO,
update `_DSO_KEY` and `const.WALLONIA_DSO_KEYS` in lockstep or import fails.

The three card layouts (`cociter.py`):

- Variable card: 6 numbers per row.
  `yearly | mono | dag | nacht | uitsl_nacht | tarif_prosumer`.
- Dynamic (SMR3) card: 8 numbers per row. The prosumer column is replaced by
  three Tarif Impact columns `PIC | MEDIUM | ECO`, because SMR3 dispenses with
  the compensation regime.
- Trihoraire card: 5 numbers per row, `yearly | pic | medium | eco |
  uitsl_nacht`. It is the one layout that is not an extension of the others:
  the mono and bi-hourly columns are gone, because an Impact customer is billed
  on the Impact network tariff and on nothing else. It also drops the
  `tarif_prosumer` column, which the variable card does carry, while still
  printing the supplier's own 37,10 EUR/kVA forfait "en regime de
  compensation". That combination is real (the card is headed `Compteur a
  releve annuel`), so a compensation entry on this contract gets the supplier
  half of its prosumer fee and none of the DSO half. The tariff is regulated
  and identical whichever supplier reprints it, which TotalEnergies settles by
  publishing it on the same Walloon row as its PIC / MEDIUM / ECO bands, so the
  omission is the card's and not the tariff's. Rather than borrow another
  supplier's figure, the coordinator raises `prosumer_tariff_missing` and says
  what the cost excludes: 81 to 99 EUR per kVA per year across the five GRDs,
  405 to 496 EUR a year on a 5 kVA inverter.

The trihoraire layout is picked out FIRST, by the card's own title (`prix
variable trihoraire`, `_TRIHORAIRE_CARD_RE`), and the column counts agree with
that choice rather than papering over a bad one. They did not always: the old
six-number pattern read a five-number row by running past the end of the line --
the last DSO row is followed by the `3.` of the taxes heading -- and when it did,
it landed the PIC rate on `distribution_single` and reported one DSO instead of
five. Rows are now read on one line at the width the layout prints, so that
cannot happen; `test_trihoraire_layout_is_chosen_by_the_card_title` takes the
title away and pins that the rows are refused rather than misread.
`_extract_impact_dsos` raises when the table yields nothing, since an empty
overlay bills the whole network leg at zero. `fetch` also refuses a live card
missing any of the five areas (`require_every_area`, `_parse.py`), since a
partial table leaves an entry on the missing area failing every tick until the
next good card. A past month's card keeps its short table: its energy is what
the month and a contract signed then are billed on, and the month cache bills
the missing area on the nearest card of the same calendar year that prints it
(`_with_nearest_area`, `snapshot_areas.py`).
The running month's card is refused the same way where `fetch_for_month`
reads it (`running_month_short_of_an_area`, `_parse.py`), so the last good
card stands in rather than the month walk dropping the running month.
(`test_a_live_card_missing_an_area_is_refused`, `tests/test_cociter.py`).

`distribution_single` has no source on the trihoraire card and is filled with
the PIC rate. Nothing reads it -- the contract is `tou_impact`, so the config
flow forces the Impact network mode in Wallonia (`flow_wizard.py`) and the
compare page does the same (`compare_flow.py`) -- and it is the highest of
the three bands so a path that somehow reached it would over-bill visibly
rather than under-bill quietly.

The trihoraire card's `yearly` column is the Walloon terme fixe. September
2026 printed the standard figures (ORES 14,10), October 2026 prints 0,00 on
every GRD, which is what the Impact configuration charges. The parser stores
the figure as printed and nothing bills it either way: `fees.py` drops the
Walloon fixed term on an Impact entry. The live check's metering floor lets an
exact zero through on a `tou_impact` contract (`impact_only` on
`_validate_dsos`), so a misread column still fails.

The parser discriminates on the literal header string `"Tarif prosumer"` in
the document (`cociter.py`), not on column count. This is deliberate: an
end-of-line anchor would silently lose the prosumer value if a 7th column were
ever added to the variable card. The row regex (`cociter.py`) captures
six mandatory numbers plus an optional trailing pair (columns 7 and 8). When
the header is present, column 6 is the prosumer rate; otherwise columns 6-8 are
the Impact `pic/medium/eco` distribution rates (divided by 100 to EUR/kWh).

`test_dso_extraction_keys_off_header_not_column_count` (`test_cociter.py`)
proves the discrimination: strip `"Tarif prosumer"` out of the variable card
and the parser reports no prosumer rate even though column 6 still has a
number, while distribution rates still parse. The variable DSO test
(`test_cociter.py`) pins illustrative AIEG values: `distribution_single
0.1087`, `distribution_peak 0.1205`, `distribution_offpeak 0.0666`, `transport
0.0274252`, `data_management_per_year 19.49`, `prosumer_eur_per_kva_year 81.03`.

Each row produces a `DsoOverlay` (`base.py`) with the four distribution
rates, the shared transport rate, `data_management_per_year` (column 1, not
divided), the optional prosumer forfait, and the optional Impact triplet.

### Transport: `_extract_transport`

`_extract_transport` (`cociter.py`) parses the single ELIA transport
rate from the `Tarifs de transport TVAC` row, shared across all DSO rows and
divided by 100 to EUR/kWh. The comment flags it as ~2.7-3.2 c€/kWh, roughly
20% of the all-in (illustrative). A miss is fatal (`cociter.py`);
under-billing every kWh silently is worse than a loud failure. The
`test_missing_transport_or_abonnement_is_fatal` test (`test_cociter.py`)
confirms both this and the abonnement raise.

### Taxes: `_extract_taxes`

`_extract_taxes` (`cociter.py`) pulls three things:

1. The Walloon renewables contribution, anchored on the quoted heading
   `"énergies renouvelables"` (accepting straight or curly quote glyphs) with
   the number within ~200 chars (`cociter.py`). A miss is fatal
   (`cociter.py`); the ~3 c€/kWh contribution is mandatory. The opening quote
   and the blanks after it are one optional piece, so a start inside a run of
   blanks fails at once: with the quote and the blanks each optional, every
   place in a long run of blanks read the rest of it again.
2. The `Taxes et redevances` block, a single line of three values anchored on
   the literal label trio `Cotisation énergie | Droit d'accises spécial |
   Redevance de raccordement` (`cociter.py`). A miss is fatal
   (`cociter.py`). Each gap stops at the next copy of its own label and the
   first value is read from the start of its digits, so a card of labels with
   no values after them costs its length.

Mapping into `TaxOverlay` (`cociter.py`): `energy_contribution`
(cotisation énergie), `federal_excise` (droit d'accises spécial),
`region_connection_fee` (redevance de raccordement), and `wallonia_renewables`
(the quoted renewables value). Because Cociter is Wallonia-only,
`flanders_renewables` and `brussels_renewables` stay at their `0.0` defaults.

Critically `vat_rate=0.0` (`cociter.py`): the whole card is TVAC, so the
snapshot's prices are already VAT-inclusive and the pricing engine must not
re-apply VAT (see `TaxOverlay` comment, `base.py`). The tax test
(`test_cociter.py`) pins illustrative Wallonian values and asserts
`vat_rate == 0.0` and `flanders_renewables == 0.0`.

### Injection: `_extract_injection`

See the dedicated [Injection](#injection) section below.

### Supplier prosumer forfait: `_extract_supplier_prosumer`

`_extract_supplier_prosumer` (`cociter.py`) parses the variable card's
supplier-side PV forfait, billed on top of the DSO prosumer column. It is
returned for `cociter_variable` and `cociter_variable_impact`
(`cociter.py`); the dynamic SMR3 card dispenses with the compensation
regime and returns `None`.

The value comes from footnote (6), matched on the unique wording
`([\d,]+) €/kVA/an TVAC` (`cociter.py`), read from the start of its digits. The card prints 37,10 EUR/kVA/an
TVAC (illustrative, pinned by `test_variable_extracts_supplier_prosumer_forfait`,
`test_cociter.py`). The anchor is deliberately the "EUR/kVA/an TVAC"
footnote wording, not the bare "(EUR/kVA/an)" DSO prosumer column header, so the
two do not collide. The value is already TVAC and must NOT be VAT-scaled
(`SupplierSnapshot` comment, `base.py`). A miss on the variable card is
fatal (`cociter.py`): every variable card prints it, so absence is a
layout drift, not a fee-free contract.

On the **trihoraire** card a miss returns `None` instead. That card prints the
forfait today, but it is a September 2026 product with one card published so
far, and its DSO table has already dropped the prosumer column the forfait sits
beside, so a later edition dropping it too is a plausible editorial change
rather than a layout drift -- and raising would take a working contract offline
over it. The live check asserts the forfait is present on both cards instead
(`cociter/<id>: supplier PV forfait present`), which notices the change without
an entry losing its price: about 185 EUR/yr on a 5 kVA install.

## Energy formula per TariffKind

```
cociter_variable  -> VariableRates(current, peak, offpeak, exclusive_night,
                                    yearly_fixed_fee, formula)
                     energy is the printed monthly indicative rate per meter,
                     rebuilt at the next card's BELIX for a closed month.

cociter_variable_impact
                  -> ImpactRates(pic, medium, eco, yearly_fixed_fee, formula,
                                  <band>_factor, <band>_base)
                     one BELIX formula per CWaPE band; the printed rates are
                     the indicatives, rebuilt at the next card's BELIX for a
                     closed month (see ImpactRates, _rates.py).

cociter_dynamic   -> DynamicRates(factor, base, yearly_fixed_fee,
                                   quarter_hourly=True)
                     billed as factor * spot_eur_per_kwh + base per 15-min slot.
```

## DSO overlay coverage

All five Wallonian DSO sub-areas are mapped: AIEG, AIESH, ORES, RESA, REW
(`cociter.py`). Every card carries all five rows. The overlay per DSO
carries the shared ELIA transport rate, `data_management_per_year`, and then
what its card prints: the four distribution rates (single, peak, offpeak,
exclusive-night) plus the compensation-regime prosumer forfait on the variable
card, those four plus the three Tarif Impact bands PIC/MEDIUM/ECO on the
dynamic SMR3 card, and the three Impact bands plus exclusive-night alone on the
trihoraire card. The Impact bands feed the
CWaPE 3-band pricing when a customer opts into the DSO Impact tariff (see
`DsoOverlay` in `base.py` and `ImpactRates` in `_rates.py`).

## Tax overlay

Wallonia-only: `federal_excise`, `energy_contribution`, `wallonia_renewables`,
`region_connection_fee`, and `vat_rate=0.0` (prices are TVAC). Flanders and
Brussels renewables stay `0.0`.

## Injection

Cociter's injection is the third taxonomy shape: **spot-indexed variable**, a
`factor*spot+base` BELPEX formula with no printed monthly indicative. The
variable cards say it varies each hour until May 2026 and each quarter hour
since, and name the QUARTER HOURLY BELPEX from August 2026, the dynamic card's
index; their credit is priced per hour.
`_extract_injection` (`cociter.py`) sets `current=None` and populates
`factor` and `base` (`cociter.py`). Because there is no indicative
fallback, pricing the injection requires an ENTSO-E spot in the live, backfill,
and compare paths, all gated on the contract's `spot_indexed_injection` flag
(`cociter.py`); dropping the gate or the spot silently drifts the solar
credit.

Injection is VAT-exempt for residential, so `factor`/`base` are never VAT-scaled
(`InjectionRates` comment, `_rates.py`). Unit handling mirrors the dynamic
consumption side: the PDF factor (against BELPEX in EUR/MWh) is multiplied by 10
to work against a EUR/kWh spot, and the base (c€/kWh) is divided by 100
(`cociter.py`). From the printed `(0,097 x BELPEX - 2,1)` the tests pin
`factor == 0.97` and `base == -0.021` (illustrative,
`test_cociter.py`). The variable and dynamic cards carry the same
injection coefficients.

Only half of that scale is read. Since the January 2025 card the feed-in
formula is printed with neither a unit nor a rate beside it, the September to
December 2024 cards being the last to print one ("2,9797 c€/kWh"), so the unit
it gives is assumed. The unit of its BELPEX is the injection note's "Les
cotations journalières BELPEX sont exprimées en €/MWh", among the notes at the
end of the card, and a card stating another, or none, is refused (see [The
units the cards state](#the-units-the-cards-state)).

Three parsing subtleties:

- The dynamic SMR3 card carries two formulas (consumption first, injection
  later). The primary regex anchors on the `Le prix de l'injection` lead-in so
  the second formula is the one matched even when both use the same sign
  glyph (`cociter.py`). The apostrophe class `['‘’ʼ]` tolerates the
  several apostrophe glyphs pypdf may emit.
- The variable cards print the same lead-in, every one the archive holds from
  September 2024 on. A card that drops it is read off the first formula on a
  meter line (`Tout compteur`, or `Compteur pouvant effectuer des mesures par
  quart d'heure` from August 2026), which is the feed-in formula on the
  variable cards only: on the dynamic card it is the consumption one
  (`cociter.py`).
- The meter label's run to the formula's bracket stops at the next
  `compteur`, and the gap after the lead-in at the next lead-in, each of which
  reaches the same formula. Run on past them, a line of labels or a card of
  lead-ins with no formula was read to its end again from each.

Both regexes accept any `SIGN_CHARS` sign between the BELPEX factor and base,
and tolerate the split `QUARTER HOURL Y` spelling. A miss is fatal
(`cociter.py`): the three products always publish an injection formula, so
absence is layout drift, not a fee-free contract. Failing loud keeps last-good
data and surfaces the breakage in logs and live-check.
`test_injection_missing_formula_raises` (`test_cociter.py`) confirms the
raise.

Prosumer forfaits: the DSO `prosumer_eur_per_kva_year` (variable card only) and
the supplier-side `supplier_prosumer_eur_per_kva_year` (variable card only, 37,10
EUR/kVA/an TVAC illustrative) are the compensation-regime PV charges billed to
prosumers; the dynamic SMR3 contract carries neither.

## Quirks and historical bugs

The land mines a future maintainer must know, each traceable to a source
comment:

- **Everything is TVAC.** Prices are VAT-inclusive, so `vat_rate=0.0`
  (`cociter.py`, `base.py`). The supplier PV forfait is likewise
  already TVAC and must never be VAT-scaled (`cociter.py`).
- **Fail-loud parsers.** The abonnement (`cociter.py`), ELIA transport
  (`cociter.py`), taxes block (`cociter.py`), Walloon renewables
  (`cociter.py`), injection formula (`cociter.py`), and the
  variable PV forfait (`cociter.py`) all raise on a miss rather than
  defaulting to zero, so a layout drift is visible in logs and live-check
  instead of silently under-billing.
- **Header-based DSO discrimination.** Column 6 means "prosumer" on the
  variable card but is the first of three Impact columns on the dynamic card;
  the parser keys off the literal `"Tarif prosumer"` header, not column count,
  to survive future column additions (`cociter.py`).
- **BELPEX unit + VAT conversion.** Dynamic factor is `factor_pdf * vat_mult *
  10` and base is `base_c * vat_mult / 100` (`cociter.py`). The VAT
  percentage is captured from the card's trailing `+ N% TVA`, not hardcoded, so
  a VAT change tracks automatically. The units behind that scale are read off
  the card too (see [The units the cards state](#the-units-the-cards-state)).
- **quarter_hourly=True.** Cociter Dynamique bills on the 15-minute Belpex grid;
  keep native quarter-hour slots, not the hourly mean (`cociter.py`,
  `_rates.py`). YTD statistics still aggregate to hourly.
- **Split-glyph spellings.** pypdf 6 splits "HOURLY" into `HOURL Y` and the
  variable card's "BELPEX" into `BEL PEX`, where pypdf 7 prints both whole,
  and pypdf emits several apostrophe/quote/dash glyphs; the regexes tolerate
  all of these
  (`cociter.py`, `SIGN_CHARS`, `_parse.py`).
- **Injection has no indicative fallback.** `current=None` always; the credit
  is spot-only, gated on `spot_indexed_injection` (`cociter.py`).
  Losing the gate zeros or drifts the solar credit.
- **Archive validity cross-check.** `fetch_for_month` runs
  `archive_validity_check` with the French month names so a CDN-substituted
  current card served under an archived URL is rejected rather than mis-billed
  (`cociter.py`, `_validity.py`).
- **DSO map / const lockstep assertion.** `_DSO_KEY` must equal
  `WALLONIA_DSO_KEYS` or import fails (`cociter.py`).
- **Walloon transport of October to December 2025, billed as printed.** Those
  cards print `Tarifs de transport TVAC (c€/kWh) 3,19930`, where Eneco and
  Engie print 2,98 from March 2025 and OCTA+ from April (Bolt prints 3,20), so
  those months are billed 0,22 c€/kWh above most of the fleet. From January
  2026 the card prints 2,74252 with the rest.

## Test fixtures

Under `tests/fixtures/`:

| Fixture | Card variant |
|---------|--------------|
| `cociter_var_2604.pdf` | Variable card, April 2026. Ground truth for indicative rates, DSO overlay, taxes, injection, and the supplier PV forfait. |
| `cociter_dyn_2604.pdf` | Dynamic SMR3 card, April 2026. Ground truth for the factor/base conversion, `quarter_hourly`, absence of the prosumer forfait, and the SMR3 injection formula. |
| `cociter_vai_2609.pdf` | Trihoraire card, September 2026 -- the first one published. Ground truth for the three Impact bands and their coefficients, the five-column DSO row, and the title-driven layout choice. |
| `cociter_vai_2612.pdf` | Trihoraire card, December 2026, the first whose PIC row prints the cap (28,0900 c€/kWh, 26,5 x 1,06) rather than its formula's 29,98. Ground truth for a capped row keeping its formula and for the month settling on the next card. |
| `cociter_var_2512.pdf` | Variable card, December 2025. Used by `test_fetch_for_month_returns_snapshot_when_listing_has_url` to prove archive fetch parses a non-current month and sets `publication_label == "2025-12"`. |

The `_LISTING_HTML` fixture is inline in the test module
(`test_cociter.py`), not a file, and models the listing page's
`<a href>` links for the three `fetch_for_month` tests.

`test_a_crafted_card_is_read_in_time_linear_in_its_length` (`test_cociter.py`)
hands every reader above about 100,000 characters of the text a pattern used
to read again from each place it could start: lines of labels with no figure,
long numbers, runs of blanks, lead-ins with no formula, `x BELIX` with no
bracket, unit statements that never close and a listing of family prefixes.

The September variable and trihoraire cards and the April dynamic card are
also restated in memory to pin the unit and recompute checks: the box or the
BELIX footnote in another unit or gone
(`test_a_formula_in_units_the_card_no_longer_states_is_not_read`,
`test_a_dynamic_formula_in_units_the_card_no_longer_states_is_refused`), a
rate in another unit (`test_a_rate_printed_in_another_unit_is_not_billed_as_the_cap`),
a formula ten times out under the same box
(`test_a_formula_restated_under_the_same_box_is_not_read`), a rate nudged
across the tolerance (`test_a_rate_is_given_back_within_its_rounding`), rows
printed at their cap, on the December trihoraire card and the September
variable one at a BELIX of 300 (`test_a_row_printed_at_its_cap_keeps_its_formula`,
`test_a_row_is_read_at_its_cap_only_past_it`), the
BELIX restated with every factor
(`test_a_belix_restated_with_its_factors_is_not_read`) and the BELPEX note in
another unit or gone, alone or with the dynamic factor
(`test_a_belpex_the_notes_no_longer_state_in_eur_per_mwh_is_refused`,
`test_a_dynamic_formula_restated_with_its_belpex_is_refused`).

## When the card changes, look here

Ordered by likelihood of breaking when Cociter re-renders its cards:

1. **Filename or listing URL change** -> `_VAR_RE` / `_DYN_RE`
   (`cociter.py`), `_INDEX_URL` (`cociter.py`), and the `discover`
   family regex (`cociter.py`). Everything (fetch, probe,
   fetch_for_month, discover) keys off these.
2. **Energy row labels or formula wording** -> `_extract_energy`
   (`cociter.py`): the `Compteur monohoraire` / `Heures pleines` /
   `Heures creuses` / `Compteur exclusif nuit` anchors and the
   `QUARTER HOURLY BELPEX ... + N% TVA` dynamic regex. A reworded unit box,
   rate unit, BELIX footnote or BELPEX note drops the formulas, or refuses
   the card (see [The units the cards state](#the-units-the-cards-state)).
3. **DSO table layout / column order / new column** -> `_extract_dsos`
   (`cociter.py`) and the `"Tarif prosumer"` header discriminator
   (`cociter.py`). A new DSO also needs `_DSO_KEY` and
   `const.WALLONIA_DSO_KEYS` updated together (`cociter.py`).
4. **Injection formula relocation or wording** -> `_extract_injection`
   (`cociter.py`): the `Le prix de l'injection` anchor and the
   `Tout compteur` fallback.
5. **Tax block relabeling** -> `_extract_taxes` (`cociter.py`): the
   `énergies renouvelables` and `Cotisation énergie / Droit d'accises spécial /
   Redevance de raccordement` anchors.
6. **Transport row rename** -> `_extract_transport` (`cociter.py`).
7. **PV forfait footnote rewording** -> `_extract_supplier_prosumer`
   (`cociter.py`): the `EUR/kVA/an TVAC` anchor.
8. **Validity-header format change** -> shared `parse_valid_until`
   (`_validity.py`) and the `_FR_MONTHS` fallback used by
   `archive_validity_check`.

When a card changes, capture the new PDF into `tests/fixtures/` and update the
pinned assertions in `tests/test_cociter.py`; the tests are the ground truth for
what each parser must produce.
