# Provider: energiebe

This document is the maintenance reference for the energie.be extractor
(`providers/energiebe.py`). It explains how the extractor fetches energie.be's three
residential tariff cards - a dynamic one from the site's document API, and a variable and
a fixed one whose URLs are named by the site's contracts API - how the energy / injection / tax / DSO
fields are parsed out of each, and the land mines a future maintainer must know when
energie.be changes its cards. The test module `tests/test_energiebe.py` is treated as
ground truth throughout: it pins the expected parse output against real fixtures.

Related reading:

- [../provider-framework.md](../provider-framework.md) - the extractor protocol, the
  `SupplierExtractor` / `Contract` / `SupplierSnapshot` dataclasses, and the shared PDF
  helpers this module calls.
- [../pricing-model.md](../pricing-model.md) - how `DynamicRates`, `InjectionRates`,
  `TaxOverlay` and `DsoOverlay` are consumed by `compute_breakdown`.
- [frank.md](frank.md) - the closest sibling; energie.be reuses Frank's dynamic parsing
  shape but differs on units, fetch and residential scoping (see below).

## Overview

energie.be sells three residential electricity products, all tracked and all
Flanders-only: "Elektriciteit dynamisch tarief particulier online" (spot-indexed per
quarter-hour), "Elektriciteit particulier online" (indexed to a monthly average) and
"Elektriciteit vast particulier online" (a flat rate).
The module docstring (`providers/energiebe.py`) and `_ENERGIEBE_REGIONS`
(`providers/energiebe.py`) fix the region to `REGION_FLANDERS`; `fetch` rejects any
other region with "energie.be only operates in Flanders" (`providers/energiebe.py`).
All eight Fluvius sub-areas are covered (see the DSO section). The dynamic card also
carries a professional block; only the residential rows are parsed (see
[Residential scoping]).

energie.be publishes its cards as PDFs, reached two different ways.

The dynamic card lives at one stable URL, `_CARD_URL`:

```
https://energie-production-api.azurewebsites.net/api/v1/data/document?key=DynamicTariffs
```

A GET on that URL answers `302 Found` and redirects to the current month's versioned Azure
blob (e.g. `energie.blob.core.windows.net/cms/assets/..._Dynamisch_<hash>.pdf`); the
fetch helper follows the redirect (`checked_request`, `_pdf.py`, once it has checked the
storage address is https and public), so the extractor treats it as a single stable URL
whose body is replaced each month. This is the DATS 24 fetch shape: no HTML scraping, no
discovery, no cheap probe. Past months come from a separate month-scoped listing (see
[Probe and archive](#probe-and-archive)).

The variable and fixed cards have **no document key of their own**. Their current PDFs
are named by the site's contracts endpoint, `_CONTRACTS_URL`:

```
https://www.energie.be/api/v1/data/contracts
```

which returns one entry per `tariffType` (`Fixed` / `Variable` / `Dynamic`), each carrying
a `contractTypeElRes` blob URL per document that is replaced in place each month. Until
17 December 2026 that was one `tariffDocument`; since then it is `electricityDocument`,
`injectionDocument` (variable and dynamic only), `gasDocument` (variable and fixed only) and
`elecAndInjectionCombinedDocument`, the electricity card with its feed-in page after it,
which is the one read (`_CARD_DOCUMENT`). An entry naming no card by that key is read by
`tariffDocument` (`_FORMER_CARD_DOCUMENT`): the card archive's rows of September to
15 December 2026 hold the answer of before, and their replay reads the card it named.
`_resolve_card_url` takes the `tariffType` and reads that entry's residential document and
nothing else - `_TARIFF_TYPE` maps the contract id to it. The host matters: the site's front end calls this API on its own origin, and the
`energie-production-api.azurewebsites.net` host behind it answers `401` on this path.
A document this API or the month archive names is followed only on `_CARD_HOSTS`
(`energiebe.py`, through `on_hosts` in `_links.py`), and one elsewhere reads as no
card: every card both have named, in the archive and on 2026-11-06, was a blob on
`energie.blob.core.windows.net`.

```
config (contract_id) -> fetch(): dynamic          -> GET _CARD_URL (302 -> blob)
                                 variable / fixed -> GET _CONTRACTS_URL (JSON) -> blob URL
                                    |
                                    v
                             fetch_pdf_text_layout() -> layout text
                                    |
                                    v
                             _residential() -> drop the professional block
                                    |
                                    v
                             parse_snapshot() -> SupplierSnapshot
```

### The `?key=Tariffs` trap

The document API exposes a `Tariffs` key that looks like the variable card's home. **It is
a dead link and must never be used.** It still answers `200` with a PDF titled
"Elektriciteit particulier - april 2024", last modified 2 April 2024, whose DSO table uses
the pre-merger 10-area Fluvius naming (Gaselwest, Iveka, Iverlek, Pbe, Sibelgas, ...) and
two years of superseded network tariffs. Only the site footer and the customer-zone
document list still point at it. That card is why this provider's variable and fixed
products were declined when the dynamic one shipped, and the contracts API is what
corrected the record.

Measured, so the hazard is not overstated: fed to today's parser that card **fails** rather
than mis-bills. Its older layout prints the formulas unparenthesised and in EUR/MWh
(`formule (excl. btw): 1,058 x Belpex_RLP+ €10/MWh`) and names the standing charge
"Abonnementskost", so `_ENERGY_RE`, both injection paths, `_yearly_fee` and the GSC/WKK
levies all raise; only 4 of its 10 DSO rows parse, and `_publication_label` returns "".
That is the layout's doing and not a safeguard - the four rows it *does* read are the 2024
network tariffs, and a re-template would arm exactly the silent mis-billing this warns
about. Hence no fallback, by design.

The `publication_label` is a lowercased "month year" string ("juli 2026") reconstructed
from the residential card header by `_publication_label` (`providers/energiebe.py`).
Until September 2026 the header read "Elektriciteit dynamisch tarief particulier online -
september 2026"; the October dynamic card shortened it to "Elektriciteit dynamisch online -
oktober 2026", and the card's own list of current products names the other two
"Elektriciteit online" and "Elektriciteit vast online". `_LABEL_RE` takes every one of those
and never the professional title, which says "professioneel".

## Contracts

Three contracts are declared in the `EXTRACTOR`:

| contract id | label | TariffKind | regions | needs an ENTSO-E key |
| --- | --- | --- | --- | --- |
| `energiebe_dynamic` | energie.be Dynamisch | dynamic | flanders | yes, per quarter-hour |
| `energiebe_variable` | energie.be Variabel | spot_monthly | flanders | yes, for the month's mean |
| `energiebe_fixed` | energie.be Vast | fixed | flanders | injection only, for the month's SPP mean |

`quarter_hourly=True` on the dynamic contract: the card bills "op kwartierbasis" on
the Day-Ahead EPEX SPOT Belgium 15-minute curve, so the live price table, next-slot sensor
and cheapest-window service keep the native 15-minute slots (`_rates.py`). YTD billing
stays hourly. `spot_indexed_injection` is left at its default `False` on both: a `dynamic`
or `spot_monthly` contract already collects the ENTSO-E key via its energy kind, so the
injection regime does not need to gate it (`_rates.py`).

### Why the variable product is `spot_monthly`, not `variable`

`variable` means the card publishes the month's *resolved* rate and the integration reads
it. energie.be's card does not. It prints the formula
`(1,12 x Belpex_RLP + 0,80) c€/kWh` and, beside it, a price derived from the **VNR
twelve-month forecast** of the index rather than from the month's realised value. The July
2026 card showed 13,13 c€/kWh on a forecast index of 10,34 while the month settled at a
realised Belpex_RLP of 11,42 - a true rate of 14,41 c€/kWh, nearly 10% higher. Reading that number
would ship a knowingly wrong rate that no later tick corrects, the 0.6.7 mispricing class.

`spot_monthly` instead stores the coefficients and lets the coordinator resolve
`factor x mean(this month's spot) + base` from its ENTSO-E cache (`coordinator_prices.py`),
which firms up as the month fills in. That mean is RLP-weighted, on the `columns` blend:
the card defines Belpex_RLP as the mean "van de verschillende distributienetbeheerders",
and energie.be publishes the literal column reading of it, every DSO sub-area counting
once. Measured against its own published table (2026-01..08, at
`api/v1/data/document?key=Indexation`) the blend lands within about 0,01 c€/kWh, where the
plain arithmetic mean it used before ran a few percent low - 0,59 c€/kWh on July 2026,
about 20 EUR/year at 3500 kWh. Eneco reads the same phrase as the mean of the three
distinct curves; each supplier's own published table settles which.
The kind is also what makes the config flow collect an ENTSO-E key
(`flow_wizard.py`) - without one this contract cannot be priced at all.

## Fetch strategy

### Download (`fetch`)

`fetch` (`providers/energiebe.py`) validates the contract id and region, resolves the
card URL for the contract (`_CARD_URL` for the dynamic one, the contracts API for the
variable one), calls `fetch_pdf_text_layout` to download and layout-extract the PDF (the
layout extractor keeps column alignment, important for the DSO table), then
`parse_snapshot`. When that text shows the November 2026 price row's heading line (see
below), `_plain` also reads the card's plain text with `fetch_pdf_text`, for the price row
and the formulas, and when it shows the heading line of the cards put up on 16 December
2026 (`_WORD_ROW_HEADS_RE`), `_words` reads the first page's word positions as well, a
reading of its own off the same download and memo (`extract_pdf_text_words`), for the price
row; `fetch_for_month` does the same. Every reading sits inside `download_each_card_once` (`_pdf.py`), so a
later one takes the bytes the first downloaded instead of downloading the card again,
which had cost about a megabyte on every fetch. Validation is by `%PDF` magic bytes in the
shared helper (`_pdf.py`), not Content-Type, so the JSON-style API URL and its blob
redirect work.

### Probe and archive

There is no probe, and there is an archive:

- `EXTRACTOR.probe` is `None`. A HEAD on `_CARD_URL` answers `405 Method Not Allowed`, so
  the shared `head_freshness_key` helper cannot produce a key. The coordinator falls back
  to its time-based TTL, which is adequate for a card that only rotates monthly (the live
  price comes from the ENTSO-E spot each tick, not from the card).
- `EXTRACTOR.fetch_for_month` reads the month-scoped listing at
  `www.energie.be/api/v1/data/tariff-cards?isProfessional=false&tariffType=<Dynamic|Variable|Fixed>`
  (`_ARCHIVE_URL`, `_resolve_archive_url`): 34 months back to November 2023, one PDF per
  month per product, uploaded in arrears in the first days of the following month. The
  running month was therefore not on it, and a miss comes back as `None` without a PDF
  fetch; `_snapshot_for_month` keeps a `None` row provisional and asks again, so the month
  fills in once the card is uploaded. Unlike the contracts API, this listing names the
  dynamic product by the same `tariffType` word as the other two. Since 17 December 2026
  the listing ignores `tariffType` and answers every product, each row naming its own in
  `tariffTypeEnumValue`, so the row is matched on it (a row naming none is taken as the
  one asked for); that day it listed the running month too. The card prints no
  validity date, so `archive_validity_check` cross-checks the month name in the title
  (`particulier online - juni 2026`, `dynamisch online - oktober 2026`) through `NL_MONTHS`. The June 2025 card and its
  neighbours are page images and answer `None` (`CardNotReadableError` is an
  `ExtractorError`); December 2025 onwards parses whole, all eight DSO rows included.

  This is what makes a contract start date work here (discussion #93): the card says the
  agreement runs one year, so a July 2026 signing stays on the June card's `1,04 x Belpex
  + 0,50` while the September card prints `1,02 x Belpex + 0,49`, and the archive is what
  the cohort splice reads that from, feed-in coefficients included. Without it the start
  date only unlocked the signing-rate step, whose boxes take the integration's stored
  form (VAT-inclusive EUR/kWh: 1,1024 and 0,0053 for that card), not the c€ figures the
  card prints.

## Residential scoping

This concerns the dynamic card only. The variable card publishes its professional
sibling as a separate PDF (`contractTypeElPro`), which the extractor never fetches, so the
residential cut below is a no-op there and is left in the shared path rather than branched
around.

The `?key=DynamicTariffs` PDF bundles a residential block (pages 1-2) and a professional
block (pages 3-4). The two blocks share the same energy and injection formula but differ on
GSC/WKK, the tax rows and the DSO net-tariff table (e.g. residential databeheer 18,92
EUR/yr vs professional 17,85). `_residential` (`providers/energiebe.py`) slices the
text at the professional section header (`_PROF_HEADER_RE`, `providers/energiebe.py`) so no
professional row can leak into a residential snapshot.
`test_only_residential_block_is_parsed` (`tests/test_energiebe.py`) pins that the parsed
renewables and every DSO databeheer come from the residential rows.

The header read "Elektriciteit dynamisch tarief professioneel online - september 2026" until
September 2026 and "Elektriciteit dynamisch professioneel online - oktober 2026" from October;
the pattern takes both, with or without "online". It is matched with the month that follows it,
because the residential page's "Overzicht actief aanbod" list also mentions "Elektriciteit
dynamisch professioneel online", with no month, and must not trip the slice. From November
2026 the block opens "Tariefkaart november 2026 - Professioneel", which the pattern takes
too; it is cut the same way from the plain text.

## Parsing

`parse_snapshot` runs `_residential` first, then assembles the `SupplierSnapshot`. The
regulated half of the card - taxes, DSO rows, publication label - is parsed by the same
code for both products, because both cards carry the same regulated table for the month;
only the energy and injection legs branch on the contract id.

| field | dynamic | variable | fixed |
| --- | --- | --- | --- |
| `energy` | `_extract_energy` -> `DynamicRates` | `_extract_variable_energy` -> `SpotMonthlyRates` | `_extract_fixed_energy` -> `FixedRates` |
| `injection` | `_extract_injection` -> factor/base | `_extract_monthly_injection` -> SPP formula | `_extract_monthly_injection` -> SPP formula |
| `taxes` (`TaxOverlay`) | `_extract_taxes` | same | same |
| `dsos` (`dict[str, DsoOverlay]`) | `_extract_dsos` | same | same |
| `valid_until` | `parse_valid_until` (shared) | same | same |

`test_variable_shares_the_regulated_overlays_with_the_dynamic_card` pins that shared half
against the August 2026 values, since the two PDFs are published independently and a drift
in one would show up there.

### The November 2026 template

On 3 November 2026 energie.be replaced its dynamic and variable cards with a new template
("Tariefkaart november 2026 - Particulier"). The prices sit in one row under their column
heads, "Energieprijs Vaste vergoeding Terugleveringsvergoeding GSC WKK" (`_ROW_HEADS_RE`)
over "19,83 15 8,49 1,17 0,39" on the dynamic card's layout reading, and the formulas run
in three columns of text, which the layout reading interleaves line by line: the dynamic
formula follows "formule vervullen van onze verplichtingen ...", and the variable one's
"0,80)" lands two lines after its "(1,12 x Belpex_RLP +". On that template:

- the energy formula is read from the plain text, where each sentence is whole, by the same
  `_ENERGY_RE`;
- the feed-in formula is found by its own sentence (`_INJECTION_SENTENCE_RE`,
  "injectievergoeding op kwartierbasis volgens de formule:" or "terugleververgoeding
  volgens de formule:"), read up to the next word that could start one, so a card of
  those words with no formula costs its length. `_INJECTION_RE` anchors on
  "Terugleveringsvergoeding", which now heads the price row above the energy formula,
  so on the dynamic card it read the energy formula as the feed-in;
- the standing charge, the fixed card's rate, the variable and fixed cards' feed-in
  indicative and GSC and WKK come from the price row, read off the plain text too
  (`price_row`, `_energiebe_row.py`). There the heads come first, in the order of the
  values under them, "Energieprijs Vaste vergoeding GSC WKK" on the dynamic and variable
  cards and "GSC WKKEnergieprijs Vaste vergoeding" on the fixed one, then each value on its
  own with its unit, then "Terugleveringsvergoeding" and the feed-in with its. Each value
  is paired with its head by that order, never by its place on the layout reading, and
  GSC plus WKK go to the shared tax reader as one levy (`levy=` of
  `regional_tax_overlay`); `_WKK_RE` would read the energy price there. The blanks ahead
  of the feed-in's optional sign are taken whole: split between the runs either side of
  it, a run of them with no figure after it cost its square
  (`test_a_crafted_plain_row_is_read_in_time_linear_in_its_length`).

The December 2026 cards, put up on 2 December at 14:38 UTC, keep the layout reading's
heading line but print one value of the row on the line under the others: the dynamic
card "18,59 15 1,17 0,39" over "7,78", the variable one "20,87 35 1,17 0,39" over "4,41",
the fixed one "1,17 0,39" over "20,83 35 4,41". The layout row patterns of 2026.12.3 let
the line break pass for a blank between two values, so the values went by position: the
dynamic card's feed-in figure 7,78 became the WKK levy, taxes of 12,64 c€/kWh where the
card bills 6,03, and the fixed card was read at 0,0117 EUR/kWh with a standing charge of
0,39 EUR and levies of 39,41 c€/kWh (issue #188). Their plain readings list the row as the
November cards' do, so all three now read through `price_row`. The variable card's feed-in
sentence also drops its closing parenthesis, "(0,60 x Belpex_SPP – 0,80 c€/kWh.", which
kept it from being read at all: `_INJECTION_SENTENCE_RE` takes a formula without it only
where the unit follows the base on the same line, and the formula is kept with the
parenthesis put back.

On that template the dynamic and variable cards also print, after the energy formula,
the index their price row's energy price is worked out at: "Weergegeven prijs gebaseerd
op de VNR methodologie: 16,86 c€/kWh" under "( 1,02 x Belpex + 0,34)", and 18,59 in the
row, (1,02 x 16,86 + 0,34) x 1,06. The row's price must be the formula, as read, at that
index within 0,02 c€/kWh (`_require_printed_price`), the index and the price each being
rounded to the cent: the November and December cards agree to 0,001 to 0,008. A price or
an index that does not is a misread of the row or of the formula, and refuses the card.
- the month comes from the title (`_TITLE_RE`), and a DSO row whose label is printed under
  its figures, Fluvius (West), is joined to them (`_LABEL_BELOW_RE`).

### The cards of 16 December 2026

On 16 December 2026 energie.be put up new December cards, named by the contracts API's new
document keys (see above) and by the month archive's December row. The price row drops the
feed-in, "Energieprijs Vaste vergoeding GSC WKK" (`_WORD_ROW_HEADS_RE`), and the feed-in has
a page of its own after the network and the levies, "Terugleververgoeding" over "4,41" and
"c€/kWh" (`_FEED_IN_RE`, `_energiebe_row.py`), with its formula sentence below it. The fixed
card prints "1,17 0,39" over "20,83 35" under the heads on its layout reading, which says
nothing of their columns, and "WKKEnergieprijs" on its plain reading with "Vaste vergoeding
GSC" sixteen lines further down. So the row is read off a fourth reading,
`extract_pdf_text_words` (`_pdf_render.py`), each word of the first page with its position,
the first page alone because every page laid out took 3,1 to 3,5 s on a Pi and the first about 1:
each
value and its unit are the first two words under their head, within 20 points of its left
edge and 60 below it (`price_row_by_position`). The heads stand 103 points or more apart (Energieprijs to Vaste vergoeding on the dynamic card) and
a value at most 9 off its head's edge. Read so, the fixed card is the one it replaced, figure
for figure.

The variable and dynamic cards did not agree with themselves as first put up: they printed
the cards' earlier prices, 20,87 and 18,59, worked out at an index of 16,86, but named 15,09
after the formula, and the dynamic one a base of 0,49 where the card the document key serves
prints 0,34. The printed-price check refused both (`_require_printed_price`), so they kept
their last card. energie.be put them right under the same file names, the variable card on 18
December (issue #211) and the dynamic one on the 22nd: both name 16,86 again, the dynamic one
a base of 0,34, and read. The fixtures are the cards as first put up. The dynamic contract
still reads the document key, which serves the earlier December card, the same formulas and fee.

A card of the older template parses as before: replaying the archive's 33 energie.be rows
through the new code gave identical snapshots, and replaying its 36 rows, the three
November 2026 ones included, through the plain row reader of issue #188 did too. The fixed card took the new template at
17:18 UTC the same day, "Energieprijs Vaste vergoeding ..." over "23,12 35 4,83 1,17
0,39", and failed until it was read the same way (issue #155); its formula check then
reads the plain text as well (see the guard below).

`_NUM = r"([\d]+(?:[.,][\d]+)?)"` accepts both decimal separators; a dot-decimal re-render
must not truncate a mandatory value to its integer part.
`test_dot_decimal_render_matches_comma` pins that a comma card and its dot-replaced twin
parse identically.

## Units: Belpex is in c€/kWh, not EUR/MWh

The single most important difference from Frank / Bolt. Those cards print their formula
against Belpex in EUR/MWh, so their extractors scale the factor by 10. energie.be writes
the formula as `(1,04 x Belpex + 0,50) c€/kWh` with **Belpex in c€/kWh**, verified against
the card's own printed price: the shown 11,93 c€/kWh (incl. VAT) equals
`(1,04 x 10,34 + 0,50) x 1,06`. So the spot coefficient is NOT scaled by 10 - getting this
wrong would 10x the energy leg. See the conversion in `_extract_energy`
(`providers/energiebe.py`).

Both units are read off the card before a formula is taken, by `_require_cents_per_kwh`
(`providers/energiebe.py`): the formula's own, printed right after its closing parenthesis
(`(1,12 x Belpex_RLP + 0,80) c€/kWh.`), and the index's, printed with the index value the
shown price is worked out at (`VNR methodologie: 15,09 c€/kWh` on the dynamic card,
`ingeschatte index (VNR methodologie): 15,09 c€/kWh` on the other two). Every formula on
every card from December 2025 to November 2026 states both as `c€/kWh`, whitespace aside:
the plain reading of the November 2026 dynamic card breaks it after the slash, and some
months print `11,56c €/kWh`. A formula stated in anything else, or in nothing, is refused
with the unit found and the one expected, as one that does not read is; restated in
EUR/MWh it would parse clean with its base ten times too large. The formula's unit has to
follow the parenthesis itself, or the base where the parenthesis is missing, because the
layout reading puts the price column's own `(c€/kWh)` heading on the next line.

The printed figures are held to their units too, since each is stated once and a figure
restated in €/kWh would read a hundredth of itself. Up to October 2026 the fixed card's
price opens the line under "Energieprijs" (`18,26 looptijd van het contract .`) and the
"Zonnestroom" feed-in indicative the line under its label, each with `(c€/kWh)` on the line
under it (`_require_unit_below`). The November 2026 price row prints each value with its
unit on the plain reading, and each is held to its head's, `c€/kWh` for the price, the
feed-in and the two levies (`price_row`); the standing charge's is held to `/jaar` alone,
as `_FEE_RE` holds the older template's. A figure stating another unit, or none, is
refused. Every card from December 2025 to December 2026 states them so.

## Energy formula

`_extract_energy` (`providers/energiebe.py`) parses the formula row with `_ENERGY_RE`
(`providers/energiebe.py`), anchored on "formule (excl. BTW):" so it binds the energy
formula and not the injection one that shares the `(factor x Belpex +/- base)` shape (the
colon and the blanks after it are one optional piece, so a run of blanks there costs its
length):

```
de formule (excl. BTW): (<factor_pdf> x Belpex <sign> <base_cents>) c€/kWh
```

The stored `DynamicRates` feeds `energy_eur_per_kwh = factor * spot + base` where the spot
is ENTSO-E BE day-ahead in EUR/kWh. With Belpex in c€/kWh and the formula quoted ex-VAT
(`providers/energiebe.py`):

```
factor = factor_pdf * _VAT_MULT           # no * 10: Belpex already c€/kWh
base   = base_cents / 100.0 * _VAT_MULT
```

`_VAT_MULT` (`providers/energiebe.py`) is the Belgian residential rate, `1 + VAT_RATE_REDUCED`.
It is an assumption, not scraped: the formula is stated ex-VAT while every other card value is
VAT-inclusive, and the card's only printed percentage (21% on energiedelen) is unrelated. The
dynamic and variable snapshots record it as `TaxOverlay.assumed_vat_rate`; the fixed one grosses
nothing and records none.
Scaling the energy leg to the VAT-inclusive basis keeps `TaxOverlay.vat_rate=0.0`, the same
convention as Frank. `test_energy_formula_factor` pins `1.04 * 1.06` and
`test_energy_formula_base` pins `0.50 / 100 * 1.06`.

The yearly fixed fee ("vaste vergoeding") is parsed by `_FEE_RE` matching
`Vaste vergoeding <num> (.../jaar)` (`providers/energiebe.py`). Unlike Frank's
per-month "Abonnementskost", energie.be quotes it already annual (25 EUR/jaar), so it is
carried through unscaled - no x12 (`test_yearly_fixed_fee_is_already_annual`). A missing row
is fatal: "energie.be: vaste vergoeding row not found" (`test_missing_fee_is_fatal`).
A new customer owes six months of it, and the first year on the fixed card (`minimum_fee`, [the
pricing model](../pricing-model.md#the-standing-charge-of-a-contract-left-early)). It is read off the
residential section: since September 2026 the dynamic file holds the professional card too,
whose clause is for a year.

`_FEE_RE` allows the rest of the number's line and at most one newline before the unit.
The dynamic card prints the row as three clean lines, but the variable card wraps a
sentence of body text onto the number's line ("35      methodologie): 12,75c €/kWh."), so a
strict same-line pattern reads the dynamic fee and misses the variable one entirely - while
a pattern that *requires* the wrap misses a card that ever collapses the two. The unit
itself stays `\([^)]*jaar`, matching the tax regexes: the same cards render the sibling
energy-fund unit as "(€/maand )" with a stray space, and a missing fee is fatal, so pinning
the € glyph exactly would take both contracts offline over a renderer quirk.
`test_fee_unit_spelling_is_not_load_bearing` and `test_fee_row_on_a_single_line_still_binds`
pin both halves. The number is read whole, the rest of its line runs to the next "Vaste
vergoeding <digit>" at most, the line break is one optional piece and the unit is the
bracket holding "jaar" with no other bracket in it. Each of those took the square of a
crafted row before: a long number shared with the rest of its line, a run of blanks split
between the line and the break, a line of opening brackets each read to the next closing
one, and a line of labels each read to its end
(`test_a_crafted_standing_charge_is_read_in_time_linear_in_its_length`).

### Variable energy (`_extract_variable_energy`)

Same regex, same units, different destination: `_ENERGY_RE` reads both the dynamic card's
bare `Belpex` and the variable card's `Belpex_RLP`, and the conversion is identical
(no `x 10`, energy grossed by `_VAT_MULT`), but the result is a `SpotMonthlyRates` leg:

```
factor = factor_pdf * _VAT_MULT           # 1,12 * 1.06
base   = base_cents / 100.0 * _VAT_MULT   # 0,80 c€/kWh -> EUR/kWh, grossed
```

There is no `current` field on `SpotMonthlyRates`, which is the point: the card's printed
price is a forecast (see [Why the variable product is `spot_monthly`]) and there is nowhere
for it to leak into. The fee is 35 EUR/jaar against the dynamic card's 25.

### The index parameter is a discriminator, not a spelling

`_ENERGY_RE` CAPTURES the "_RLP" suffix rather than merely tolerating it, and each parser
asserts its own: the dynamic leg rejects a `Belpex_RLP` card, the variable leg rejects one
without it, and the variable injection requires `Belpex_SPP`. That name is the only thing
in the card text saying which product the document is for - the two cards print an
otherwise identical `formule (excl. btw): (N x Belpex... +/- N)` row.

Tolerating either spelling for either contract means a card served at the wrong URL parses
SILENTLY into the other product's coefficients: a dynamic entry billing 1,12 x spot + 0,80
per quarter-hour, a monthly formula on a per-slot axis. Not hypothetical for this supplier,
which already serves a two-year-old card at a legacy document key. The failure would be a
wrong price rather than a missing one, which is the worst shape available.

The dynamic card needs one guard more. Both its formulas print the bare `Belpex`, so only
their ORDER separates them; `_extract_injection` therefore refuses a match that starts
before the energy row ends, rather than crediting a solar user the consumption rate.
`test_a_card_served_for_the_wrong_product_is_rejected`,
`test_variable_injection_must_be_indexed_on_spp` and
`test_dynamic_injection_cannot_bind_the_energy_row` pin the three.

## Fixed energy (`_extract_fixed_energy`)

The one card of the three that prints a RATE rather than a formula: 18,26 c€/kWh flat for
the contract's duration, plus the same 35 EUR/jaar vaste vergoeding.

**No VAT multiplier here.** The other two products label their formula "(excl. btw)" and
have to be grossed by `_VAT_MULT`; this column carries no such marker, and the card header
says every price on it is VAT-inclusive unless marked. Running 18,26 through `_VAT_MULT`
anyway bills 19,36 - a 6% overcharge that looks entirely plausible on a bill, which is
exactly why it is worth a test of its own
(`test_fixed_energy_is_a_flat_vat_inclusive_rate`).

The FIXED card prints no peak / offpeak or exclusive-night column, so `FixedRates` carries only
`single` and the pricing engine's fallback routes every meter type through it. That is
correct here rather than an approximation: there is no bi-hourly rate to miss.

All three cards use the identical `Energieprijs` column label, so the number alone cannot
say which card this is. The guard is twofold: the fixed parser refuses a card that carries
an indexation formula at all (`_ENERGY_RE`), and requires the card's own "de energieprijs
is een vaste prijs" wording. Without it, a fixed entry served the variable card would bill
that month's 15,98 c€/kWh as though it were locked for a year. On the November 2026
template the formula check reads the plain text: the layout reading breaks an indexed
card's formula apart, which would leave the wording as the only check standing.

None of the three prints a dag / nacht column either, so a bi-hourly meter meets the same
energy rate on both registers whichever product is configured. The `FixedRates` note under
*Fixed energy* above says the same thing for one card only; do not read it as the supplier-wide
statement, because a Variabel entry's price table is flat for a different reason - its monthly
index (see "Why the variable product is `spot_monthly`"). On the network side the Nettarieven
table's `excl. nacht` column is the dedicated night circuit, not the night half of a tweevoudig
meter, so there is no day/night split to apply on either leg.

## Injection

Injection is the hourly `factor*spot+base` shape (shape (b) in the taxonomy in
[../pricing-model.md](../pricing-model.md)); on a dynamic card it prices off the live spot
the energy path already fetches, so `current` stays `None`. `_extract_injection`
(`providers/energiebe.py`) parses the `terugleveringsvergoeding` row with
`_INJECTION_RE` (`providers/energiebe.py`):

```
Terugleveringsvergoeding ... (<factor_pdf> x Belpex <sign> <base_cents>)
```

The regex skips (DOTALL) to the first `(factor x Belpex +/- base)` after its anchor,
because the card interleaves the unit label "(c€/kWh)" between "de formule:" and the
parenthesised formula. The skip stops at the next anchor, which finds the same formula, so
a card of anchors with no formula after them costs its length; skipping on, it was read to
its end again from each. The anchor sits below the energy formula, which guarantees the
injection formula is matched and not the energy one. Injection is VAT-exempt
(`_rates.py`) and Belpex is in c€/kWh, so
(`providers/energiebe.py`):

```
factor = factor_pdf          # no * 10, no VAT
base   = base_cents / 100.0
```

A missing formula is fatal: "energie.be: injection formula row not found"
(`test_missing_injection_is_fatal`). The July fixture yields factor `1.0` and base
`-0,98 / 100` (`test_injection_factor`, `test_injection_base`).
energie.be publishes no supplier-side prosumer / PV forfait, so
`supplier_prosumer_eur_per_kva_year` stays `None`.

`_INJECTION_RE` anchors on the section header "Terugleveringsvergoeding", which both cards
print, rather than on the body wording, which differs: the dynamic card says
"injectievergoeding" and the variable one "terugleververgoeding". Neither wording is
load-bearing (`test_dynamic_body_wording_alone_is_not_the_anchor`).

### Monthly injection (`_extract_monthly_injection`): the SPP formula, plus a fallback

The variable card prints an injection formula, `(0,60 x Belpex_SPP - 0,80) c€/kWh`, and the
extractor stores all three of: the formula as `factor`/`base`, the printed "Zonnestroom"
column as `current`, and `spp_indexed=True`.

The flag is the load-bearing part. Consumption is priced on Belpex_RLP, injection on the
solar-weighted Belpex_SPP, and the two diverge sharply - July 2026 settled at 6,34 c€/kWh
SPP against 11,42 RLP. A `SpotMonthlyRates` energy leg makes the coordinator bake any
injection factor/base against the *energy* leg's monthly mean
(`_bake_monthly_injection`), which in a month like that would credit 6,05 c€/kWh where the
contract pays 3,00 - roughly double, because PV output peaks exactly when the day-ahead
price troughs. `spp_indexed` makes the coordinator fetch Synergrid's solar production
profile for the entry (no user opt-in: it is a property of the card) and resolve the
formula against the SPP-weighted month mean, which reproduces the contract exactly.

`current` is the fallback, not the answer. It is itself derived from the VNR forecast
rather than the realized month (2,77 printed against 3,00 realized for July 2026), and it
is credited only while no weighted mean is available - a cold start, or a Synergrid fetch
that failed. That fallback is STRICT by design: the plain monthly mean is never substituted,
because it is a different index rather than a coarser one.

It is read with its **sign**: this formula settles negative whenever Belpex_SPP drops below
1,33 c€/kWh (energie.be's own published table bottoms out at 1,65), and both
`InjectionRates` and the live check's `_validate_injection` say a monthly indicative is
allowed to be negative. A sign-blind column pattern would not mis-credit such a card, it
would fail to read it and take the whole contract offline
(`test_negative_injection_indicative_is_read_not_fatal`). It is itself derived from the VNR forecast, but it carries the SPP
shape and lands within a few tenths of a cent of the realised rate (2,77 printed against
3,00 realised for July 2026) - unlike the energy leg, where the forecast error is the whole
problem. A missing row is fatal: "energie.be: injection indicative row not found".
`_INJECTION_SHAPE` in `scripts/live_check.py` pins the `spp` shape - formula, indicative
and flag all present - so dropping any one of them fails CI rather than mis-crediting in
silence.

The FIXED card prints the same formula and resolves it the same way. A fixed ENERGY leg
does not make the feed-in credit fixed: the card says the compensation "wordt geindexeerd
op basis van de Belpex_SPP parameter" and that the invoiced amount follows the index of
the month being billed. The contract therefore declares `spot_indexed_injection`, which
offers the same optional, skippable ENTSO-E key Cociter Variable uses; skip it and the
credit falls back to the printed indicative. Its live-check shape is `spp`, the same as
the variable card.

Storing only the indicative (what this extractor did before) froze the credit at the VNR
forecast for the life of the card. Against energie.be's own published realized index that
is 3,6x the contractual credit in April 2026 and 0,56x in January, and while energie.be
had no archive wired up the same frozen number reached every past month of
`current_year_cost`; each past month now bills on its own card.

## Taxes

`_extract_taxes` (`providers/_energiebe_overlays.py`, beside the network table reader) parses four levy rows and builds a
`TaxOverlay`. All card values are VAT-inclusive (the federal excise and the energy fund are
VAT-exempt), so `vat_rate=0.0` is set explicitly (`test_taxes_vat_rate_zero`).

| overlay field | card row | regex | required |
| --- | --- | --- | --- |
| `federal_excise` | Bijzondere accijns op Energie (c€/kWh) | `_EXCISE_RE` | yes; its footnote said "Degressiviteit van toepassing voor verbruik > 20,000 kWh" until July 2026 without printing the other rates, so no bands are read |
| `energy_contribution` | Bijdrage op de Energie (c€/kWh) | `_CONTRIB_RE` | no (0.0 default: the levy was abolished on 2026-08-01 and the row may go with it) |
| `flanders_renewables` | GSC + WKK (c€/kWh) | `_GSC_RE`, `_WKK_RE`, the November 2026 price row (`price_row`), or the row of the cards of 16 December 2026 (`price_row_by_position`) | yes (both) |
| `energy_fund_eur_per_month` | Bijdrage Energiefonds Residentieel (EUR/maand) | `_FUND_RE` | no (0.0 default) |

Note the label differences from Frank: energie.be prints the unit as `(c€/kWh)` (Frank uses
`(EURct/kWh)`) and the contribution as "Bijdrage op **de** Energie" (Frank omits "de"). The
tax regexes tolerate the unit with any text up to its closing bracket so a font quirk in the
`€` glyph does not break them. That text stops at the next label with its bracket, which
reads the same unit and figure, and a footnote star with the blanks after it is one optional
piece: open to the closing bracket, a run of labels without one was read to its end again
from each (`test_a_crafted_row_is_read_in_time_linear_in_its_length`). `_FUND_RE` anchors on "Residentieel" immediately after "Energiefonds", so the
sibling "Niet-Residentieel" (VAT-exempt, non-residential) row cannot match; the residential
fund is 0 (`test_taxes_energy_fund_residential_zero`).

`flanders_renewables` is the sum of GSC and WKK. Because energie.be is Flanders-only,
both are mandatory; a miss raises "could not parse energie.be GSC/WKK
levies" (`test_missing_gsc_wkk_is_fatal`). `test_taxes_flanders_renewables_gsc_plus_wkk`
pins GSC 1,17 + WKK 0,39 = 1,56 c€/kWh. All c€/kWh values are divided by 100. The sum is
held under 2,5 c€/kWh (`_MAX_LEVY`): every archived card from December 2025 to December
2026 prints 1,56 or 1,59 and no Flemish card of any supplier more than 2,25, while the
December 2026 dynamic card's feed-in figure read as WKK gave 8,17 and, on the fixed and
variable cards, whose archived feed-in figures run from 2,21 to 4,83, the same misread
gives 2,60 or more. A sum above the bound is a misread and refuses the card.

## DSO overlay

`_extract_dsos` (`providers/_energiebe_overlays.py`, kept apart to hold `energiebe.py` under
the module size limit) covers all eight Fluvius sub-areas via `_DSO_ROWS`
(`providers/_energiebe_overlays.py`), which maps each card label prefix to the canonical
DSO key:

| card label | canonical key |
| --- | --- |
| Antwerpen | `fluvius_antwerpen` |
| Halle-Vilvoorde | `fluvius_halle_vilvoorde` |
| Imewo | `fluvius_imewo` |
| Kempen | `fluvius_iveka` |
| Limburg | `fluvius_limburg` |
| Midden-Vlaanderen | `fluvius_intergem` |
| West | `fluvius_west` |
| Zenne-Dijle | `fluvius_zenne_dijle` |

Note Kempen -> `fluvius_iveka` and Midden-Vlaanderen -> `fluvius_intergem`: the card's
regional trade name is not the canonical key. `test_dsos_cover_all_eight_fluvius_subareas`
asserts all eight are present.
An area whose row does not read is left out of the table. `fetch` then refuses the live
card (`ExtractorError` naming the keys) rather than adopt it: a partial table would be
persisted and shared, and the entry on the missing area would fail every tick with no
Repairs card while the last good card was gone from the cache (`require_every_area`,
`_parse.py`). `fetch_for_month` refuses the running month's card the same way
(`running_month_short_of_an_area`), so the last good card stands in. A past month's card
keeps its short table: its energy is what the month is billed on, and the month cache
bills the missing area on the nearest card of the same calendar year that prints it
(`_with_nearest_area`, `snapshot_areas.py`). A table where no row reads at all raises.
`test_a_live_card_missing_a_fluvius_row_is_refused` and
`test_a_past_month_keeps_a_short_network_table` drop a row from the real card.

The parser narrows to the "Nettarieven" section, then for each area reads the
first four numbers of its row (the digital-meter columns):

```
databeheer  -> data_management_per_year    (EUR/year, no /100)
capacity    -> capacity_eur_per_kw_year    (EUR/kW/year, no /100)
normal      -> distribution_single         (c€/kWh /100)
excl_night  -> distribution_exclusive_night (c€/kWh /100)
```

The row is asked for by label and width: the whole label, `Fluvius
(Halle-Vilvoorde)`, and eight figures, then the leading token, `Fluvius
(<prefix>`, if that finds nothing. The card wraps two labels mid-word -
`Fluvius (Halle-` sits on a line of its own above its figures, and so does the
Midden-Vlaanderen row - and `numeric_row` reads a label that wrapped that way as
part of the row underneath it. It scores the label it is given against the whole
row label, so the wrapped head falls below its threshold against the whole
label, and the token alone does against a row printed on one line; asking for
both keeps either rendering readable, and neither form reaches the threshold
against another area's row. `test_dso_wrapped_label_halle_vilvoorde` and
`test_dso_wrapped_label_midden_vlaanderen` pin both wrapped rows,
`test_long_labels_printed_on_one_line_still_bind` the unwrapped ones.

`transport` is always 0.0 (bundled into distribution, `test_dso_transport_is_zero`). The
klassieke-meter and prosumer columns that follow on the card are ignored: a dynamic-contract
customer must have a digital SMR3 meter, so the reverse-running-meter prosumer regime does
not apply, and `DsoOverlay.prosumer_eur_per_kva_year` stays `None` (matching Frank). A label
that does not match leaves its area out, and the card is then refused as above.

## valid_until

`parse_valid_until` (`_validity.py`) is the shared best-effort validity parser. energie.be's
card carries no month name inside a validity-keyword window (the "juli 2026" sits in the
page header, not after "geldig"), so `valid_until` resolves to `None`. That is the
documented "treat as available" fallback and is correct for a dynamic contract, whose
tomorrow prices come from the ENTSO-E day-ahead publication rather than the card.

## Quirks and historical bugs (land mines)

- **Belpex is c€/kWh, not EUR/MWh.** The energy and injection factors are NOT scaled by 10,
  unlike Frank / Bolt (`providers/energiebe.py`). Verified against the printed
  11,93 c€/kWh incl. VAT.
- **Two blocks in one PDF.** `_residential` must run before any parsing or the professional
  GSC/WKK, taxes and DSO rows leak in (`providers/energiebe.py`).
- **Injection unit label interleaved.** "(c€/kWh)" sits between "de formule:" and the
  injection formula, so `_INJECTION_RE` anchors on the "Terugleveringsvergoeding" section
  header and skips to the first parenthesised formula (`providers/energiebe.py`). The
  header, not the body wording: the cards word that row differently.
- **Yearly fee is already annual.** No x12, unlike Frank's per-month Abonnementskost
  (`providers/energiebe.py`).
- **Wrapped DSO labels.** Halle-Vilvoorde and Midden-Vlaanderen wrap onto a line of
  their own above the figures; `numeric_row` reads the two lines as one row
  (`providers/energiebe.py`).
- **Label differences from Frank.** Unit `(c€/kWh)` not `(EURct/kWh)`; "Bijdrage op de
  Energie" not "Bijdrage op Energie"; the tax regexes are energie.be-specific.
- **No probe; the archive is a separate listing.** HEAD is 405 and both card URLs
  overwrite in place, so the coordinator uses its time-based TTL for the current card;
  past months come from the tariff-cards listing through `fetch_for_month` (see
  [Probe and archive](#probe-and-archive)), the running month never does.
- **All three cards share the `Energieprijs` column label.** The fixed one prints a rate
  there and the other two a formula, so the number alone cannot identify the card. The
  fixed parser refuses any card carrying an indexation formula and demands the "vaste
  prijs" wording; the indexed parsers demand their own index name (see above).
- **The fixed rate is already VAT-inclusive.** Unlike the two formulas, it carries no
  "(excl. btw)" marker. Grossing it anyway bills 6% over.
- **`?key=Tariffs` is a dead April 2024 card.** It answers 200. Today it fails the parser
  outright (older layout, unparenthesised formulas in EUR/MWh), but 4 of its 10 DSO rows do
  read and they carry 2024 network tariffs, so a re-template would turn a fallback into
  silent mis-billing. The variable URL comes from the contracts API, with no fallback by
  design.
- **The variable card prints a FORECAST, not the month's rate.** Never read its printed
  energieprijs. The contract is `spot_monthly` precisely so that number has nowhere to go.
- **The two legs of the variable card index on different parameters.** Consumption on
  Belpex_RLP, injection on Belpex_SPP. `spp_indexed` is what keeps them apart; drop it and
  the coordinator resolves the injection formula against the energy leg's mean, roughly
  doubling the credit in a sunny month, silently.
- **The injection indicative can print NEGATIVE** (below 1,33 c€/kWh Belpex_SPP). Its
  column pattern captures the sign; dropping that does not mis-credit, it takes the whole
  card offline, because a missing indicative is fatal.
- **`_resolve_card_url` must raise `ExtractorError` and nothing else.** Callers
  catch only that. A well-formed-JSON-but-wrong-shape payload used to escape as a bare
  `TypeError`, and a non-string document link was `str()`-ed into a nonsense URL and
  fetched.
- **Kempen and Midden-Vlaanderen map to non-obvious keys** (`fluvius_iveka`,
  `fluvius_intergem`).

## Test fixtures

The fixtures live under `tests/fixtures/`:

| fixture | represents |
| --- | --- |
| `energiebe_dynamic_jul.pdf` | the full `?key=DynamicTariffs` PDF (residential + professional), July 2026 |
| `energiebe_dynamic_oct.pdf` | the same document for October 2026, the first under the shorter "Elektriciteit dynamisch online" title |
| `energiebe_variable_aug.pdf` | the residential variable card named by the contracts API, August 2026 |
| `energiebe_fixed_aug.pdf` | the residential fixed card named by the contracts API, August 2026 |
| `energiebe_dynamic_nov.pdf` | the `?key=DynamicTariffs` PDF of November 2026, the first of the new template, with its professional block |
| `energiebe_variable_nov.pdf` | the residential variable card of November 2026, new template |
| `energiebe_fixed_nov.pdf` | the residential fixed card of November 2026, new template, put up on 3 November at 17:18 UTC |
| `energiebe_dynamic_dec.pdf` | the `?key=DynamicTariffs` PDF of December 2026, put up on 2 December at 14:38 UTC, its feed-in figure on the line under the row (issue #188) |
| `energiebe_variable_dec.pdf` | the residential variable card of December 2026, its feed-in figure under the row and its feed-in formula without the closing parenthesis |
| `energiebe_fixed_dec.pdf` | the residential fixed card of December 2026, its levies on the first line under the heads |
| `energiebe_variable_dec_combined.pdf` / `energiebe_fixed_dec_combined.pdf` / `energiebe_dynamic_dec_combined.pdf` | the combined cards the contracts API named on 17 December 2026, put up on 16 December: the price row without its feed-in, the feed-in on page 3 |
| `tests/fixtures/energiebe_contracts_2026_12_17.json` | the contracts API's answer of 17 December 2026, a document per energy and leg |
| `tests/fixtures/energiebe_tariff_cards_2026_12_17.json` | the month archive's answer of 17 December 2026, every product's rows whatever `tariffType` asked for |

Tests load them through `fixture_text(..., layout=True)`, matching the layout-preserving
extraction used in production, and the November and December ones through
`fixture_text(...)` as well for their plain text, the combined ones also through
`fixture_text(..., words=True)` for their word positions. The dynamic fixture is from a different month on purpose: the
August card is the one that prints the post-2026-08-01 tax block (excise 4,8760, federal
contribution 0), so the pair covers both sides of that change.

## When the card changes, look here

| symptom | likely culprit | why |
| --- | --- | --- |
| "could not parse energie.be energy formula" | `_ENERGY_RE` | the "formule (excl. BTW):" wording, Belpex wording or sign chars changed |
| "could not parse energie.be variable energy formula" | `_ENERGY_RE` | same row on the variable card; check the `Belpex_RLP` parameter name first |
| "could not parse energie.be fixed energy price" | `_FIXED_ENERGY_RE` | the "Energieprijs" column label on the fixed card changed |
| "price row not found on the plain reading" / "price row heads ..." | `price_row` (`_energiebe_row.py`) | the November 2026 template's row changed its heads, their order or the units printed with its values |
| "price row head ... not found" / "no price under ..." / "the feed-in price not found" | `price_row_by_position`, `_FEED_IN_RE` (`_energiebe_row.py`) | a card of 16 December 2026 or later moved a head, a value off its column, or renamed the feed-in page's heading |
| "the price row's heads are not on one line" | `price_row_by_position` (`_energiebe_row.py`) | the heads' tops differ by more than 3 points; the fixed card of 16 December 2026 already differs by 2,1 |
| "fixed contract served an indexed (variable/dynamic) card" / "does not print a 'vaste prijs'" | `_resolve_card_url` or the card itself | the contracts API pointed the Fixed entry at another product's PDF, or the fixed card started printing a formula |
| "energie.be: no residential Variable card in contracts API" (or `Fixed`) | `_resolve_card_url` | the contracts API changed its `tariffType` / `contractTypeElRes` shape; opened by "HTTP 404 fetching", it still lists the other products and dropped this one |
| "energie.be contracts API parse error" | `_resolve_card_url` | the endpoint stopped returning JSON (an HTML error page, a login wall) |
| "energie.be: injection indicative row not found" | `_INJECTION_CURRENT_RE` | the variable card's "Zonnestroom" column label changed |
| Variable price plausible but consistently off | the `spot_monthly` mean, not the parser | the month is still filling in, or the ENTSO-E cache has gaps; the rate firms up as the month completes |
| "energie.be: the energy formula's unit is ..." (or "index unit", or the injection formula's) | `_FORMULA_UNIT_RE`, `_INDEX_UNIT_RE` | the card states a formula or its index in another unit, or no longer prints the unit where it did; rescale the reader before accepting a new spelling |
| "energie.be: the fixed energy price is in ..." (or the feed-in indicative), "the price row is in ..." | `_UNIT_BELOW_RE`, `_ROW_UNITS` | the card states a price, the standing charge or the feed-in in another unit, or moved the line that states it; rescale the reader before accepting a new spelling |
| Wrong per-kWh price after a card update | the c€/kWh conversion in `_extract_energy` | energie.be changed a formula's scale without restating its unit, or the VAT treatment changed |
| "energie.be: vaste vergoeding row not found" | `_FEE_RE` | the "Vaste vergoeding ... (€/jaar)" label reworded |
| Solar credit wrong or "injection formula row not found" | `_INJECTION_RE` | the "Terugleveringsvergoeding" section header reworded, or the sign dropped |
| Solar credit roughly double on the variable contract | `spp_indexed` / `_spp_weighting_enabled` | the flag was dropped, or the Synergrid profile silently stopped being fetched, so the formula resolves against the energy leg's Belpex_RLP mean instead of Belpex_SPP |
| Solar credit slightly off (a few tenths of a cent) on the variable contract | expected while the Synergrid profile is unavailable | the card's printed indicative is a VNR forecast; it is the deliberate fallback, and the credit firms up once the profile loads |
| Tax under/over-billing or "tax block"/"GSC/WKK" errors | `_extract_taxes` regexes | a levy row label or unit changed; the energy contribution and the energy fund are the optional ones, 0.0 when absent |
| Professional rows leaking into the snapshot | `_PROF_HEADER_RE` / `_residential` | the professional section header wording changed |
| Empty publication label, live check flags the month | `_LABEL_RE`, `_TITLE_RE` | the residential card title was reworded again |
| "energie.be: card read without its plain text" | `fetch` / `_plain` | a caller parsed a November 2026 card from its layout text alone |
| Several rows fail at once on a new month's card | `_ROW_HEADS_RE`, `price_row`, `_INJECTION_SENTENCE_RE` | the template changed again, as it did in November and December 2026 |
| A DSO sub-area missing, or all DSOs missing | `_DSO_ROWS` and the row regex in `_extract_dsos`; the "Nettarieven" anchor | a label renamed, a new wrap artifact, or the section header changed |
| Coordinator never refreshes | none - there is no probe; the time-based TTL drives refetch | expected for this supplier |
