# Provider: ecofix

This document describes the Ecofix Gas & Power extractor
(`providers/ecofix.py`), the module that turns Ecofix's published residential
electricity tariff cards into a `SupplierSnapshot`. It is a reference for the
maintainer who has to repair the parser after Ecofix re-renders a card, adds or
retires a product, or Fluvius/CWaPE change a column. Everything below is grounded
in `providers/ecofix.py`, its formula readers in `providers/_ecofix_formulas.py`,
and its test suite `tests/test_ecofix.py`, which pins
the expected parse output against real May 2026 fixtures and is the ground truth
for what the extractor must produce.

Related reading:

- [../provider-framework.md](../provider-framework.md): the `SupplierExtractor`
  protocol, the `Contract` / `SupplierSnapshot` / `DsoOverlay` / `InjectionRates`
  dataclasses, and the shared `_pdf` helpers used here.
- [../pricing-model.md](../pricing-model.md): how the snapshot's energy formula,
  DSO overlay, tax overlay and injection shape are combined into the all-in price.

## Overview

> [!WARNING]
> **Broken since the August 2026 card, and the September card repeats it: the
> PDFs are page images.** Every page of every product is now a single full-page
> image covering 99.9% of the sheet, in both the NL and FR editions. Measured on
> the August cards:
>
> | card | page 1 | pages 2-5 |
> | --- | --- | --- |
> | `EL_Ecofix_Motion_NL` | 116 chars, 1 image @ 99.9% | 13 chars each (the month) |
> | `EL_Ecofix_Motion_FR` | 108 chars, 1 image @ 99.9% | 9 chars each |
> | `EL_Ecofix_Flexy_NL` | 121 chars, 1 image @ 99.9% | 13 chars (178 on p4) |
>
> What survives as live text is the supplier's own side: the formulas, and a
> handful of unlabelled fee numbers. The Motion pair keep them on page 1, the
> Flexy pair on page 4. All four residential cards Ecofix publishes, read off
> the September 2026 downloads with `pypdf`:
>
> ```
> Motion         (0,1000 x Belpex 15M) + 1,1020    inj (0,0884 x Belpex 15M) - 0,5000   60,00 EUR/yr
> Motion Online  (0,1010 x Belpex 15M) + 0,74      inj (0,0884 x Belpex 15M) - 0,5000   10,00 EUR/yr
> Flexy          (BELPEX-RLP-M * 0,1020) + 1,2000  inj (BELPEX-SPP-M * 0,0884) - 0,5000  60,00 EUR/yr
> Flexy Online   (BELPEX-RLP-M * 0,1010) + 0,74    inj (BELPEX-SPP-M * 0,0884) - 0,5000  10,00 EUR/yr
> ```
>
> The two Online editions carry their own energy coefficient and a 10,00 EUR
> standing charge against 60,00, so they are separate products rather than the
> standard cards renamed. The injection formula is the one thing all four share.
> Motion and Flexy also charge [Ecofix Digi](#ecofix-digi), 5,99 EUR a month,
> whose amount is in the image.
>
> **September 2026 changed nothing.** All four NL cards were republished on 31
> August 2026 at 11:19 GMT and came back as page images again, so the shape has
> now survived a month boundary. Against the copies committed here when the
> supplier was added, `tests/fixtures/ecofix_*.pdf` (2 May 2026, `Producer:
> Canva`), the whole-document totals are:
>
> | card | 2 May 2026 | 31 August 2026 |
> | --- | ---: | ---: |
> | `EL_Ecofix_Flexy_NL` | 5 pages, 11 851 chars | 5 pages, 344 chars |
> | `EL_Ecofix_Motion_NL` | 5 pages, 11 406 chars | 5 pages, 174 chars |
> | `EL_Ecofix_Motion_Online_NL` | 4 pages, 8 400 chars | 4 pages, 158 chars |
>
> Same page counts, about 97% of the text gone, and `Producer` changed from
> Canva to pypdf with the creation dates dropped. That is what a
> rasterise-and-reassemble step added to a publishing pipeline looks like, which
> is why this reads as a pipeline change rather than a one-month accident.
>
> Ecofix replied on 11 September 2026 and confirmed the reading above: the
> cards have been generated automatically since August 2026 (only the indexes,
> formulas and other variable figures are entered each month), and the
> generator renders the parts that do not change from month to month as page
> images. Losing nearly the whole text layer was not intended. They will not
> return to the manual layout, but will look at keeping the text layer within
> the automated generation, with no date given. No change
> here is needed if they restore the text layer: the unreadable signal is
> derived per fetch, not from a stored flag, so support resumes on the next
> refresh.
>
> Until then an existing entry keeps serving the last card it managed to parse,
> across restarts and across an integration upgrade. The schema gate would
> normally throw that card away so a newer parser could re-read it, which is how
> a parser fix reaches an existing user; here there is no next fetch to heal
> with, so `_replay_stale_snapshot` puts the rejected card back rather than
> leaving the entry with nothing. A brand-new entry has no card to replay, so it
> takes the card archive's newest row, last month's until this month's card has
> been read. Only without one either does it set up with every sensor
> unavailable and the `extractor_unreadable_no_prices` Repairs card pointing at
> the **Expert: custom formula** supplier.
>
> What is gone is the whole regulated side — the DSO network tables and the tax
> block — which is most of a Belgian all-in price, so `parse_snapshot` fails
> loud rather than assembling a partial card. There is no fallback: `current/`
> is overwrite-in-place and Ecofix publishes no dated archive (every archive URL
> pattern probed returns 404).
>
> **Do not add OCR to the integration.** That objection stands and is why the
> engine is not here: dense numeric tables printed with Belgian comma decimals
> are a general OCR's weakest case, a misread digit mis-prices silently, and it
> would mean an OCR engine as a runtime dependency for one supplier. What reads
> these cards is `ocr_price_cards`, in the card-archive workflow, once a day:
> it knows the fonts they are set in glyph by glyph and refuses a mark it
> cannot place, and `scripts/archive_cards.py` asks it only after a reader has
> refused the card. The row it writes marks the document it read that way, and an
> installation reads that row like any other month's. **Do not cross-fill from a
> sibling card either**: DSO distribution and transport tariffs genuinely are
> regulated and identical per DSO, but the green-certificate quota cost is
> supplier-specific (EnergyVision prints 3,00 c€/kWh where DATS 24 prints 2,860
> for the same month), so the tax block still cannot be reconstructed — and it
> would break the invariant stated at the top of `providers/base.py`, that no
> supplier EUR values live in Python source.
>
> **What the image does get wrong is the federal tax block.** The DSO tables it
> carries are right, because those tariffs are set for the calendar year and a
> picture taken in July still prints September's. The federal excise is not:
> Ecofix's September 2026 card carries 0,0503288 with a 0,0020417 contribution
> beside it, the scheme that ended on 1 August, where the fourteen other
> residential suppliers in the archive carry a flat 0,04876 and no contribution.
> Neither half is billed as this card prints it. Both are federal levies set by
> law rather than by the supplier, so the month being billed decides them: the
> contribution was abolished on 1 August and `resolve_federal_contribution`
> drops it, and `resolve_federal_excise` bills the 0,04876 the law sets rather
> than this card's 0,0503288 (see
> [../pricing-model.md](../pricing-model.md#the-special-excise-is-the-laws-not-a-stale-cards-copy-of-it)).
> Together that is the 0,0036105 EUR/kWh, about 12,64 EUR a year on 3.500 kWh,
> the stale block used to cost. What still comes off the image is the energy
> formula, the standing charge and the DSO tables, which is why the card is
> worth reading at all.
>
> That is a levy read from the law, not a value cross-filled from another
> supplier's card, which is the thing the invariant above forbids and which
> this does not do. `_check_federal_tax_consensus` (`scripts/live_check.py`)
> still compares every supplier's federal block against the rest of the archive
> daily and reports the ones that drift, which is how a supplier that corrects
> itself gets noticed. TotalEnergies and Cociter drift the same way.
>
> The comparison pages take the same reading rather than reporting the card as
> unreadable: `_SweepEngine._ocr_fallback` (`compare_engine.py`) asks
> `card_for_unreadable_month` as the live tick does first, on the exception
> type rather than its message, so only a card with no text layer takes it and
> a supplier that is merely down still reports as down. The earlier month's card
> an entry is priced on until this month's is filed is quoted for the entry's own
> contract alone: until then any other Ecofix contract is reported as unreadable.
> The ranking row carries an `OCR` tag and the quote adds a caveat naming the supplier, because a
> figure someone might switch over must not hide where it came from.
>
> Affected users are pointed at the **Expert: custom formula** supplier
> (`providers/custom.py`), which collects exactly the missing DSO and tax blocks
> and supports `quarter_hourly`, so Motion is reproduced faithfully. July's card
> parsed normally, so this is a regression in Ecofix's document generator and
> the real fix is upstream.

Ecofix is a Belgian residential supplier selling in **Flanders and Wallonia**
only. There are no Brussels rows on any current card, and the registry advertises
Flanders + Wallonia so config-flow never offers Ecofix to a Brussels household
where every fetch would fail (`ecofix.py`, asserted by
`test_ecofix_is_registered` at `tests/test_ecofix.py`). `EXTRACTOR.regions()`
therefore returns `{flanders, wallonia}`.

Prices are published as **stable-URL PDF cards, one PDF per product**, at:

```
https://portal.ecofixgp.be/docs/prices/current/EL_Ecofix_<SLUG>_NL.pdf
```

built by `_document_url` from `_BASE_URL` (`ecofix.py`). A
single PDF carries both the Flanders and the Wallonia overlays; `fetch()` narrows
the parsed snapshot to the requested `region` (`ecofix.py`). The
products share the same monthly DSO and tax overlay; only the energy formula and
what is charged a year differ between them (`ecofix.py`, pinned by
`test_motion_publication_and_renewables_match_motion_online` at
`tests/test_ecofix.py`).

`/docs/prices/` is a 404 and the public `/tarieven` page links only Flexy and
Motion, which is what the module's own docstring was describing when it concluded
no listing existed. `/tarieven/tariefkaarten` is the real one: server-rendered,
one anchor per card, and it carries four electricity cards beside the two gas
cards. It does not link the Be Motion and Be Flexy pairs (read on 30 December 2026), whose
cards the portal serves at the same kind of address (issue #239). `discover()` reads it (`ecofix.py`), falling back to the old HEAD probe
when the page is unreachable.

## Contracts

Declared in `_CONTRACTS` (`ecofix.py`) and mapped into `Contract` objects in
the registry (`ecofix.py`). All carry `regions = {flanders, wallonia}`.
The dynamic products leave `spot_indexed_injection` at its default `False`, collecting
the ENTSO-E key via their energy formula; **the variable ones set it**, because their injection
indexes on the monthly `BELPEX-SPP-M` and its variable energy leg fetches no spots.
The variable products also set `month_indexed_energy`, since their energy is indexed
on the delivery month's `BELPEX-RLP-M`, so the flow offers the optional key on every
solar regime.

| Contract id | Label | TariffKind | Slug (filename stem) | quarter_hourly | Product |
| --- | --- | --- | --- | --- | --- |
| `ecofix_motion` | Ecofix Motion | `dynamic` | `Motion` | `True` | 15-min Belpex-indexed, phone customer service, full yearly fee (illustrative 60,00 EUR in the fixture) |
| `ecofix_motion_online` | Ecofix Motion Online | `dynamic` | `Motion_Online` | `True` | 15-min Belpex-indexed, online-only, low yearly fee (illustrative 10,00 EUR in the fixture) |
| `ecofix_flexy` | Ecofix Flexy | `variable` | `Flexy` | n/a | Monthly RLP-weighted Belpex average, indexation `BELPEX-RLP-M` |
| `ecofix_flexy_online` | Ecofix Flexy Online | `variable` | `Flexy_Online` | n/a | The online-only variable product: its own coefficients and fee on a card laid out like Flexy's, so it parses on Flexy's branch |
| `ecofix_be_motion` | Ecofix Be Motion | `dynamic` | `Be_Motion` | `True` | Motion's index on a three-year contract, `(0,1050 x Belpex 15M) + 2,2000` and 65,00 EUR a year on the December 2026 card, Ecofix Digi beside it |
| `ecofix_be_motion_plus` | Ecofix Be Motion+ | `dynamic` | `Be_Motion+` | `True` | The same at `(0,1300 x Belpex 15M) + 3,5000`, with no price printed for Ecofix Digi; the same formula and fee in May 2026 |
| `ecofix_be_flexy` | Ecofix Be Flexy | `variable` | `Be_Flexy` | n/a | Flexy's index on a three-year contract, `(BELPEX-RLP-M * 0,1150) + 3,5000` and 65,00 EUR a year on the December 2026 card, Ecofix Digi beside it |
| `ecofix_be_flexy_plus` | Ecofix Be Flexy+ | `variable` | `Be_Flexy+` | n/a | The same at `(BELPEX-RLP-M * 0,1300) + 3,5000`, with no price printed for Ecofix Digi |

Notes:

- The dynamic products set `quarter_hourly=True` (`_ecofix_formulas.py`): the cards bill
  on the 15-minute Belpex spot ("Belpex 15M"), so the integration keeps the native
  quarter-hour slots rather than the hourly mean, like Engie and OCTA+ (see the
  `DynamicRates.quarter_hourly` docstring at `providers/_rates.py`). YTD billing
  is still hourly because HA only retains hourly long-term statistics.
- Motion vs Motion Online differ only in the energy formula, the yearly fixed
  fee and Ecofix Digi. Motion Online is the online-only cheaper-fee variant.
- The Be Motion and Be Flexy pairs are marked `listed=False` (`_ContractDef`), so the
  catalogue check does not report them gone from a listing that never named them
  (`_CATALOG_OFF_LISTING`, `scripts/live_check.py`). Should the listing link them,
  `discover()` gives them their own ids, the plus of the filename plain or escaped.
- No product is region-limited within Belgium's two selling regions and none is
  currently retired. A retirement drops out of the listing `discover()` reads
  (`ecofix.py`), and so does a NEW product appear there: the old HEAD probe
  could only ever return the URLs the registry already knew, so `discovered -
  baseline` was empty by construction and Flexy Online went unreported for the
  whole time it was on sale.
- Flexy Online prints its own coefficients on a card laid out exactly like
  Flexy's, so it shares the variable branch outright. Same layout, different
  product: on the September 2026 Flanders cards Flexy is
  `(BELPEX-RLP-M * 0,1020) + 1,2000` at 60,00 EUR/yr and Flexy Online is
  `(BELPEX-RLP-M * 0,1010) + 0,74` at 10,00, which came out as 14,32 against
  13,71 c/kWh. Neither may ever stand in for the other. That branch reads the
  yearly fee and the Flemish
  renewable from two SEPARATE positional anchors, which is exactly what an Online
  twin reflows, so it now rejects a renewable at or above 5 c/kWh rather than
  billing the swap: measured on the Flexy fixture the swapped read is a 1,60
  EUR/jaar fee with 0,6000 EUR/kWh of renewables, +1.985,60 EUR a year at 3.500
  kWh. The dynamic branch never needed the guard, taking max/min of one slice.

### Ecofix Digi

Motion, Flexy, Be Motion and Be Flexy charge a second standing cost, in a box of its own under the
prices: `Ecofix Digi (€/maand)`, with `5,99` on a line of its own at its foot, on
every card held (May and August to December 2026). It is no option. Ecofix's site
says it is "standaard vervat in onze Flexy- en Motion-contracten", and its price
table sets 5,99 against "Gratis" for the Online twins, whose cards say the product
gives no right to it. `_digi_per_year` (`ecofix.py`) adds twelve of it to the yearly
fee, 131,88 EUR a year where the fee alone is 60,00. It is billed in the fee, so it
follows the fee wherever that goes: prorated by the day, and off the signing card.

The heading and the amount are read together. A box with a unit and no amount (a
line the archive's reading was not sure of), or an amount under another unit, is
refused rather than billed at nothing; a box with neither charges nothing. Every
card but the Online ones has the box, so one where its heading is not found is
refused too (`_ContractDef.digi_box`). A signed yearly fee typed in the options
stands for the whole fee, Ecofix Digi included. Rows
stored under schema 107 and before carry the yearly fee alone.

## Fetch strategy

### fetch()

`fetch(session, contract_id, region)` (`ecofix.py`):

1. Validates `contract_id` against `_CONTRACTS_BY_ID`, raising `ExtractorError` on
   an unknown id.
2. Builds the URL with `_document_url` and downloads the PDF as
   **layout-preserving text** via `fetch_pdf_text_layout` (`_pdf.py`). Layout
   mode is mandatory here: pdfplumber's row reconstruction keeps each DSO row on
   one line, whereas pypdf returns the Wallonia DSO block in column-major order
   that the row-anchored regexes cannot match (`ecofix.py`). `fetch_pdf_text_layout`
   also rejects CDN 404-pages disguised as `text/html` 200s.
3. Delegates to the pure parser `parse_snapshot(contract_id, text, region, url)`.

### probe()

`probe()` (`ecofix.py`) returns a freshness key via `head_freshness_key`
(`_pdf.py`), which HEADs the per-contract PDF and returns its `Last-Modified`
(preferred) or `ETag`. Ecofix overwrites the card in place under a stable filename,
so that header flips when a new month is published, and the coordinator re-runs
`fetch()` only when the key changes. `head_freshness_key` returns `None` on any
4xx/5xx, timeout, or when neither header is present; the coordinator then falls
back to its time-based TTL. The `region` argument is unused (the URL is
region-agnostic).

### fetch_for_month() / archive

There is **no** `fetch_for_month`: the registry leaves it unset (`ecofix.py`
constructs `SupplierExtractor` with only `fetch` and `probe`). Filenames are
overwrite-in-place and Ecofix publishes no public archive of past months
(`ecofix.py`), so the coordinator's proxy-forward fallback bills past
consumption windows at the current snapshot's rates. The repository's own card
archive (`.github/workflows/archive_cards.yml`) covers the months it has read,
which since August 2026 means the months it read off the pixels: the walk hands
a card its own reader refused to `ocr_price_cards` and files the result. A card
that even that refuses is named in `unparsed.json` and shows on the coverage
sheet with its PDF and no JSON.

The archive therefore starts where each contract entered the registry, not
where the supplier started selling it. Flexy Online was added on 5 September
2026, after the walk had already captured that August, so its first archived
month is 2026-09 while its three siblings reach back to 2026-05. Those two
cards are gone: the filenames are overwrite-in-place under `prices/current/`
and no dated path answers beside it (checked `prices/<YYYY-MM>/`,
`prices/archive/` and a month suffix on the filename, all 404). A Flexy Online
entry pricing May or August 2026 therefore falls through to the current card,
and the blank cells on the coverage sheet are correct rather than a capture
that failed. The same goes for the Be Motion and Be Flexy pairs before December 2026. If Ecofix ever exposes a dated archive, add an
`ArchivedSnapshotFetcher` (see `providers/base.py`).

### discover()

`discover(session)` (`ecofix.py`) reads `/tarieven/tariefkaarten` and returns
one id per `EL_Ecofix_<STEM>_NL.pdf` anchor. The stem class takes digits and
hyphens on purpose: a letters-only stem cannot match a card named for its term
(`EL_Ecofix_Flexy_24_NL.pdf`) and the failure mode is silence. The `EL_` prefix is
what keeps the gas twins the listing links beside each card out of the result.

When the page is unreachable the module falls back to `_head_probe_ids`, the old
behaviour, so a listing outage degrades rather than reporting every product
withdrawn. Behaviour is pinned by `test_ecofix_discover_matches_registry` and
`test_ecofix_discover_sees_a_product_named_for_its_term`
(`tests/test_discover.py`), and the fallback by
`test_head_probe_fallback_returns_every_contract_whose_url_200s`
(`tests/test_ecofix.py`). The registry check alone is vacuous, since the
fallback returns exactly the registry too, so the first of those also drops a card
from the listing and asserts the result follows it.

## Parsing

`parse_snapshot` (`ecofix.py`) is the pure entry point; it fans out to a set
of narrowly-anchored helpers. The fields it pulls out:

| Field | Helper | Source |
| --- | --- | --- |
| Yearly fixed fee + Flanders renewables | `_extract_fee_and_flanders_renewables` | `ecofix.py` |
| Ecofix Digi, a year of it in the fee | `_digi_per_year` | `ecofix.py` |
| Energy formula / rates | `_extract_energy` | `_ecofix_formulas.py` |
| Injection | `_extract_injection` | `_ecofix_formulas.py` |
| Publication label + `valid_until` | `_extract_publication` | `ecofix.py` |
| Federal excise + energy contribution | `_extract_federal_taxes` | `ecofix.py` |
| Wallonia connection fee | `_extract_wallonia_connection_fee` | `ecofix.py` |
| Wallonia renewables | `_extract_wallonia_renewables` | `ecofix.py` |
| Flanders DSO overlays | `_extract_flanders_dsos` | `ecofix.py` |
| Wallonia DSO overlays | `_extract_wallonia_dsos` | `ecofix.py` |

The overlay is region-selected: `parse_snapshot` computes the Wallonia connection
fee and Wallonia renewables only for `wallonia`, the Flanders renewables only for
`flanders`, and picks `_extract_flanders_dsos` vs `_extract_wallonia_dsos`
accordingly (`ecofix.py`). A `brussels` region yields an empty `dsos` dict and
zeroed regional levies, kept well-formed even though the registry filter should
never let a Brussels config reach here (`ecofix.py`).

Notable parsing hurdles:

- **Label order flips across cards.** The Vlaanderen block prints the yearly fee
  and the Flanders renewable in different relative orders on Motion vs Motion
  Online, and a third layout on Flexy. `_extract_fee_and_flanders_renewables`
  disambiguates by magnitude, not position: renewables on Belgian residential
  cards are `< 5` c/kWh and yearly fees are `>= 10` EUR/jaar, so the smaller of the
  two tokens is always the renewable and the larger is the fee (`ecofix.py`,
  `ecofix.py`).
- **Vlaanderen block slice.** `_flanders_energy_block` (`ecofix.py`) carves the
  text from the `Vlaanderen` heading to `Wallonië`; both the fee and the FL
  renewable live in that slice. Scoping the renewable regex to this block stops the
  later federal "Verbruik tussen 0 & 3.000 kWh" row from shadowing it. The slice,
  the dynamic card's `& WKK` / `(€ cent/kWh)` anchor, both Flemish network tables
  and the Walloon levy's anchor are each found by `_past` (`ecofix.py`), one pass
  per heading: the first heading, then the first closing one past it. That is
  what the lazy patterns they replace found, and a card costs its length: as one
  pattern, a card without the closing heading was read to its end again from
  every opening one. The renewable above its `Verbruik` label is read from the
  start of its digits.
- **Belpex 15M formula anchoring.** `_dynamic_formula_match` (`_ecofix_formulas.py`)
  anchors each formula on its own label (`Afname` for consumption, `Injectie` for
  injection) instead of indexing into a document-order `findall`. The fill between
  the label and its `(factor x Belpex 15M) <sign> base` formula is tempered with a
  negative lookahead so an `Afname` match can never cross the `Injectie` label; a
  reworded or absent consumption formula produces a clean miss instead of binding
  the injection formula to consumption. This is pinned by
  `test_afname_anchor_does_not_reach_injection_formula` (`tests/test_ecofix.py`).
- **Unit conversion.** PDF formulas are in c/kWh ex-VAT against Belpex in EUR/MWh,
  the unit the card states for them (see
  [The units the cards state](#the-units-the-cards-state)).
  The dynamic energy branch converts `factor` (unitless, x1000/100 = x10) and
  `base` (cents to EUR, /100), then applies the VAT multiplier read from the card
  banner (`_ecofix_formulas.py`). Belgian residential VAT is currently 6% and the
  card prints "Prijzen inclusief X% BTW"; `vat_multiplier` reads X in
  `parse_snapshot` so a future VAT change needs no code edit (`ecofix.py`, helper
  at `_pdf.py`).
- **Sign handling.** The `<sign>` between factor and base is matched against
  `SIGN_CHARS` and resolved with `parse_sign`, which treats every hyphen/dash/minus
  variant as negative (`_parse.py`). Supplier PDFs flip between these silently on
  re-renders.
- **DSO-name to canonical-key mapping.** Flanders labels map through
  `_FLANDERS_LABELS` (`ecofix.py`); note "Fluvius Kempen" maps to the
  integration's `fluvius_iveka` key and "Fluvius Midden-Vlaanderen" to
  `fluvius_intergem`. Wallonia labels map through `_WALLONIA_LABELS`
  (`ecofix.py`), where `WAVRE` maps to `rew` and `TECTEO - RESA` to `resa`;
  both are matched by similarity, so the spacing around the dash is the card's
  to choose.

## Energy formula per TariffKind

### Dynamic (Motion, Motion Online, Be Motion, Be Motion+)

`_extract_energy` with `kind == "dynamic"` (`_ecofix_formulas.py`) reads the `Afname`
Belpex 15M formula and returns a `DynamicRates`:

```
factor = factor_pdf * vat * 10.0
base   = base_pdf_cents * vat / 100.0
yearly_fixed_fee = <parsed yearly fee> + 12 * <Ecofix Digi>
quarter_hourly = True
```

Illustrative (from `test_motion_online_energy_formula`, `tests/test_ecofix.py`):
a card printing `(0.1010 x Belpex 15M) + 0,9` c/kWh ex-VAT at 6% VAT yields
`factor = 0.1010 * 1.06 * 10 = 1.0706` and `base = 0.9 * 1.06 / 100 = 0.00954`.
A missing `Afname` formula is fatal (`ExtractorError`).

### Variable (Flexy, Flexy Online, Be Flexy, Be Flexy+)

`_extract_energy` with `kind == "variable"` (`_ecofix_formulas.py`) reads the indicative
`Maandprijs:` row, which carries four columns `(mono, peak, off-peak,
exclusive_night)` that hold the same rate for every meter type today; all four are
surfaced into a `VariableRates`. The lookup is bounded to the `Verbruik` block,
because the `Injectie` block below prints a `Maandprijs` row of its own and a
lookup that reaches it bills consumption at the feed-in credit. Illustrative:
`Maandprijs: 11,81 11,81 11,81 11,81` gives `current = peak = offpeak =
exclusive_night = 0.1181` (`test_flexy_is_variable_with_indicative_monthly_rate`,
`tests/test_ecofix.py`). A missing `Maandprijs` row is fatal.

The card bills the month on its own index: *"worden berekend op basis van de index
die van toepassing is tijdens de periode waarvoor je wordt gefactureerd"*, on one
formula per register under "Formules voor verbruik & injectie (€cent/kWh excl
BTW)", `(BELPEX-RLP-M * 0,1020) + 1,2000` on Flexy and `(BELPEX-RLP-M * 0,1010) +
0,74` on Flexy Online. The `Maandprijs` is that formula at an earlier month's
index, and which month varies from card to card:

| Card | Flexy `Maandprijs` | Index it inverts to | Month whose mean that is |
| --- | --- | --- | --- |
| May 2026 | 11,81 | 97,47 EUR/MWh | March (97,41) |
| August 2026 | 14,32 | 120,68 | June (120,79) |
| September 2026 | 14,32 | 120,68 | June again |
| October 2026 | 19,04 | 164,34 | September (164,42) |

So `_register_formulas` reads the four formulas (a x10 onto a EUR/kWh spot and a
/100 base, both grossed by the card's VAT) and `_extract_energy` keeps them with
`month_indexed` and `rlp_indexed` on the `columns` blend, the mean over every DSO
column of the Synergrid sheet, which is what the printed figures give back: the
means in the table are that blend's, within 0,11 EUR/MWh of the indices the figures
invert to, where the Flemish curve alone runs 0,4 to 0,9 above them and the equal
mean of the three regional curves 0,6 to 1,6 below. With an
ENTSO-E key or the keyless setting, every month bills on its own mean, a month no
archive holds a card for included, where the current card standing in for it used
to bill its printed figure: 19,04 c/kWh on every month before August 2026, about
106 EUR over January to September at 3.500 kWh. A card missing one of the four
formulas keeps its printed figures alone, which the live check reports against the
registry flag (`test_flexy_energy_resolves_the_delivery_month_on_its_formulas`,
`test_flexy_missing_a_register_formula_keeps_the_printed_figures`,
`test_a_month_with_no_card_bills_its_own_index`).

An entry with no day-ahead prices bills the printed figure, the month's own card's
where the archive holds one and the current card's otherwise. No next card settles
it: Ecofix prints no index, and which month a later card's figure belongs to is
not stated and does not follow a rule (the September card repeated June's), so
taking it would bill most months on another month's index.

### The units the cards state

The formulas are read in the unit the card states for them, not one assumed
(`_ecofix_formulas.py`):

- Motion and Motion Online: the energy price box both formulas sit in,
  "Energieprijs" over "(€ cent/kWh)" with the layout putting the neighbouring
  boxes' headings between (`_MOTION_UNIT_RE`). The WKK column's and the Walloon
  renewables' own "(€ cent/kWh)" sit closer to the formulas, so the box is
  matched by its word, 159 to 316 characters ahead of them with 36 characters
  of headings between it and its unit. As the card's only statement it is
  looked for 600 characters back, with up to 200 between word and unit.
- Flexy and Flexy Online: the heading over the formulas, "Formules voor
  verbruik & injectie (€cent/kWh excl BTW)", 91 to 305 characters ahead
  (`_FLEXY_UNIT_RE`). Its brackets are taken whole, since they state the VAT
  basis the formulas are grossed from as well as their unit.

Those are the spellings the cards of May and of August to November 2026
print, compared with their whitespace folded and in the other spelling Ecofix
uses for each: every card prints both "€ cent/kWh" and "€cent/kWh", and
"excl. BTW" stands beside Motion's formulas. Nothing else is accepted. A
Motion card stating another unit, or none, is refused with `ExtractorError`,
consumption and feed-in alike, as a formula that does not read is; a Flexy card
keeps its printed figures and drops every formula, the feed-in one included
(`test_a_motion_formula_in_another_unit_is_refused`,
`test_flexy_formulas_in_another_unit_are_dropped`,
`test_a_unit_in_the_other_spelling_ecofix_prints_still_reads`,
`test_a_motion_box_under_longer_headings_still_reads`).

Motion states the index's unit in the definitions on a later page: Belpex 15M
is the Nordpool quarter-hour price "(uitgedrukt in €/MWh)", the card's only
"uitgedrukt", ending 3852 to 4867 characters past its formulas
(`_MOTION_INDEX_RE`, read 6000 characters on). The factor is scaled for that unit, so a definition
stating another one, or none, refuses the card the same way, consumption and
feed-in alike (`test_a_motion_belpex_in_another_unit_is_refused`). Flexy never
states its index's unit. Ecofix prints no index value either, so a formula
cannot be checked against its printed figure.

The printed figures are held to the Vlaanderen block's headings, the only
statement of their units (`_require_block_units`, `ecofix.py`): the block's
first two brackets, "(€ cent/kWh)" for the energy price and "(€/jaar)" for the
standing charge, read so on every card of May and of August to November 2026,
Flexy and Motion alike. Flexy's monthly prices and every card's fee are read
off that block without a unit of their own, so a block heading either in
another unit, or with either left out, is refused, after the formulas' own
units are checked (`test_a_block_headed_in_another_unit_is_refused`).

## DSO overlay coverage

### Flanders

`_extract_flanders_dsos` (`ecofix.py`) parses the eight Fluvius sub-areas from
the `Vlaams gewest Digitale meter` table. Each digital-meter row holds five numbers:
capacity (EUR/kW/jaar), kWh-tarief total (c/kWh), kWh-tarief excl. nacht (c/kWh),
data-management per-kwartier (EUR/jaar), data-management monthly/yearly (EUR/jaar).

The two data-management columns matter: `kind` selects which column is billed.
Dynamic contracts meter quarter-hourly and read the per-kwartier column (the
fourth), Flexy meters monthly and reads the monthly/yearly column (the fifth). They are equal
on today's cards, so a single column had been masking the mismatch until Fluvius
diverges the two regimes (`ecofix.py`,
`test_flanders_data_management_column_follows_metering_regime`,
`tests/test_ecofix.py`).

A second `Vlaams gewest Analoge meter` table below carries the analog-meter prosumer
rate in its 5th column, attached to every Flanders overlay as
`prosumer_eur_per_kva_year`, digital rows included (`ecofix.py`). Nothing
filters it by meter type, which this said for a long time: the only gate is
`_compensation_kva` (`fees.py`), which bills the prosumer fee on Walloon
compensation entries alone, so on a Flemish overlay the value is never read at
all (`tests/test_ecofix.py`).

Sub-areas mapped: `fluvius_antwerpen`, `fluvius_halle_vilvoorde`, `fluvius_imewo`,
`fluvius_iveka`, `fluvius_limburg`, `fluvius_intergem`, `fluvius_west`,
`fluvius_zenne_dijle` (all eight, `tests/test_ecofix.py`). An area whose row
does not read is left out of the card, and `fetch` refuses a live card missing
any of them, of either region, rather than adopt it with a hole in it, since an
entry on the missing area would fail every tick until the next good card
(`require_every_area`,
`test_a_live_card_missing_an_area_is_refused`, `tests/test_ecofix.py`). A table
where no row reads at all is a layout change and is refused by the reader.

### Wallonia

`_extract_wallonia_dsos` (`ecofix.py`) parses each Walloon DSO row, which carries
10 numbers in order: Enkelvoudig, Piek, Dal, PIC, MEDIUM, ECO, Excl. nacht,
Jaarlijkse meteropname (EUR/jaar), Prosumenten tarief (EUR/kWe/jaar), Transport
(c/kWh). `_build_wallonia_overlay` (`ecofix.py`) unpacks these into a
`DsoOverlay`, including the three CWaPE Tarif Impact bands (`distribution_pic`,
`distribution_medium`, `distribution_eco`) that Wallonia cards publish on every row.

Non-ORES DSOs mapped from `_WALLONIA_LABELS`: `aieg`, `aiesh`, `rew` (label `WAVRE`),
`resa` (label `TECTEO - RESA`). ORES is handled separately by `_extract_ores`
(`ecofix.py`): the card lists nine numerically-identical ORES sub-area rows,
which are collapsed to a single `ores` key. A sub-area's name in `_ORES_PATTERN`
stops at the next line opening an ORES row, so lines of `ORES (` with no closing
bracket cost their length rather than being read to the end from each. If a future card splits sub-areas
(different numbers per row), `_extract_ores` raises `ExtractorError` rather than
silently billing at the first sub-area's rate
(`test_ores_subarea_drift_is_rejected`, `tests/test_ecofix.py`). The five
Walloon keys, ORES among them, are all required, the same rule as in Flanders.

## Tax overlay

`_extract_federal_taxes` (`ecofix.py`) reads the residential federal excise
from the band from 0 kWh (`Verbruik tussen 0 & 3.000 kWh`, whatever its upper
bound, which is 20.000 kWh on the table the law of 25 October 2026 set) and the
single-rate
`Energiebijdrage`. The four bands from that row on go to `federal_excise_bands`
(`excise_tier_bands`, `_parse.py`) while they fall by volume, so a month before
August 2026 is blended over the household's volume; the August and September
cards, pictures of July's, carry the same table and give way to the law's one
rate. A flat `Bijzondere accijns` (or `Federale accijns`) row followed by its
figure wins over the band row and carries no bands, the order
`regional_tax_overlay` (`_parse.py`) holds for the other Flemish cards; only a
card with neither is refused. The contribution is optional and reads 0 when its
row is gone: the levy was abolished on 2026-08-01 and the suppliers that
switched deleted the row. From August `resolve_federal_contribution` and
`resolve_federal_excise` (`providers/_resolve.py`) replace both figures with
the law's anyway. Regional levies are region-gated in `parse_snapshot`:

| TaxOverlay field | Flanders | Wallonia |
| --- | --- | --- |
| `federal_excise` | parsed | parsed |
| `energy_contribution` | parsed, 0.0 when absent | parsed, 0.0 when absent |
| `flanders_renewables` | parsed (from Vlaanderen block) | 0.0 |
| `wallonia_renewables` | 0.0 | `_extract_wallonia_renewables` |
| `region_connection_fee` | 0.0 | `_extract_wallonia_connection_fee` |
| `vat_rate` | 0.0 | 0.0 |

`vat_rate = 0.0` does **not** mean tax-free; per the `TaxOverlay` convention
(`providers/base.py`) it means the snapshot's prices are already handled for
VAT. The dynamic energy formula applies the VAT multiplier inline, so the emitted
rates are VAT-incl and `vat_rate` is left at 0 so the pricing engine does not
re-scale. Illustrative Flanders values (`test_motion_online_taxes_flanders`,
`tests/test_ecofix.py`): federal_excise 0.0503288, energy_contribution
0.0020417, flanders_renewables 0.016.

`_extract_wallonia_connection_fee` (`ecofix.py`) and `_extract_wallonia_renewables`
(`ecofix.py`) are fatal on a miss because both are mandatory in Wallonia. The
renewables parser is defensive: pdfplumber can co-locate the bare
`Bijdrage groene energie` value with an unrelated left-column label, so it iterates
lines after the anchor, skips consumption/injection/formula rows via `skip_prefixes`,
stops at `stop_markers`, and returns the first remaining numeric token.

## Injection shape

Ecofix spans two of the three injection taxonomy shapes depending on TariffKind
(see [../pricing-model.md](../pricing-model.md) for the taxonomy):

- **Dynamic (Motion, Motion Online): hourly `factor*spot+base` (spot-indexed).**
  `_extract_injection` with `kind == "dynamic"` (`_ecofix_formulas.py`) anchors on the
  `Injectie` label to read the injection Belpex 15M formula, emits `factor =
  factor_pdf * 10` and `base = base_pdf_cents / 100` (no VAT, since Belgian
  residential injection is VAT-exempt, `_ecofix_formulas.py`), and surfaces the printed
  indicative rate (`Injectie <n>`) as `current` for consumers without a live spot.
  A missing formula is **fatal**: raising rather than returning None avoids
  silently zeroing the feed-in credit, and refusing to fall back to the indicative
  alone avoids freezing a spot-indexed injection at a flat rate
  (`test_dynamic_injection_missing_formula_is_fatal`, `tests/test_ecofix.py`).
  Illustrative (`test_motion_online_injection`, `tests/test_ecofix.py`):
  `(0.0884 x Belpex 15M) - 0.5000` c/kWh gives `factor = 0.884`, `base = -0.005`,
  `current = 0.0483`.
- **Variable (Flexy): month-indexed formula.** Flexy injection settles on
  `BELPEX-SPP-M`, the solar-weighted monthly index, and the card says which month:
  *"worden berekend op basis van de index die van toepassing is tijdens de periode
  waarvoor je wordt gefactureerd bij de afrekening van je reële verbruik en
  desgevallend injectie."* The printed `Maandprijs` is not that month's. Invert the
  Mei 2026 card's 4,32 c/kWh through its own coefficients and the index comes out
  at 54,52 EUR/MWh, which is **March's** — two months back. April's own index is
  worth 2,08 c/kWh, less than half what the card printed.

  `_extract_injection` surfaces `factor = 0,884`, `base = -0,005` (the card states
  c/kWh per EUR/MWh of index, so a x10 onto a EUR/kWh spot and a /100 base;
  VAT-exempt, so neither is grossed) and marks the leg `spp_indexed`. That flag is
  what makes emitting them safe: it routes the coefficients to the delivery month's
  own weighted mean and makes `_injection_is_spot_formula` return False, so they
  can never reach the hourly spot. The old comment refused to emit them at all for
  fear of exactly that, and was right to — the flag is the part that was missing,
  not the caution. The printed figure stays as `current`, the fallback for an entry
  with no ENTSO-E key, and a missing indicative is still fatal
  (`test_flexy_injection_carries_the_spp_formula`,
  `test_flexy_printed_figure_is_two_months_stale`,
  `test_flexy_injection_is_never_priced_per_hour`).

No supplier-side PV/prosumer forfait is emitted (`supplier_prosumer_eur_per_kva_year`
is left None). The only prosumer figure Ecofix carries is the DSO-side
`prosumer_eur_per_kva_year` on the `DsoOverlay` (Flanders analog-meter column and
the Wallonia row's Prosumenten tarief).

## Quirks and historical bugs

These are the land mines a future maintainer must know; each is a real comment or
test in the source.

- **Layout mode is mandatory.** pypdf returns the Wallonia DSO block column-major
  and breaks the row-anchored regexes; only `fetch_pdf_text_layout` (pdfplumber row
  reconstruction) parses correctly (`ecofix.py`).
- **Overwrite-in-place, no archive.** Filenames are stable and reused each month,
  so there is no `fetch_for_month` (`ecofix.py`). A closed month from May 2026
  on (`CARD_ARCHIVE_FIRST_MONTH`) is read from the repository's card archive, which
  holds the May 2026 cards (filed by hand from the copies the tests read) and from
  August on files the page-image cards by OCR and marks their sources `ocr`; a
  month it does not hold falls back to the current snapshot as a proxy.
- **Magnitude disambiguation of fee vs renewable.** The two Vlaanderen numbers flip
  order across cards; the parser keys off magnitude (`< 5` = renewable, `>= 10` =
  fee) not position (`ecofix.py`).
- **July 2026 Flexy reflow (regression fix).** The July 2026 Flexy card re-rendered
  the Vlaanderen renewable onto its own line above the `Verbruik` label
  (`1,60\nVerbruik`) instead of after it (`Verbruik 1,60`), which stopped the old
  same-line anchor and took the whole card offline. `_extract_fee_and_flanders_renewables`
  now accepts either order, scoped to the Vlaanderen block so the later federal
  `Verbruik tussen 0 & 3.000 kWh` row cannot shadow it (`ecofix.py`,
  `test_flexy_renewables_survives_number_before_verbruik_layout`,
  `tests/test_ecofix.py`).
- **Afname anchor must not reach the Injectie formula.** The tempered lookahead in
  `_dynamic_formula_match` is the guard; without it a reworded/absent consumption
  formula would bind the injection formula to consumption (`_ecofix_formulas.py`,
  `tests/test_ecofix.py`).
- **Injection role-swap protection.** Both dynamic formulas are anchored on their
  own label rather than by document order, so a reordered card cannot swap
  consumption and injection (`_ecofix_formulas.py`).
- **VAT read from banner, not hardcoded.** `vat_multiplier` reads the `inclusief X%
  BTW` banner so a VAT change needs no code edit; the default is 1.06 if the banner
  is absent (`ecofix.py`, `_pdf.py`).
- **Publication label scan skips a colliding version token.** The product name
  prints on the line above the month; `_extract_publication` scans the first 1000
  chars for a word+year token that is actually a Dutch month, so a future
  `... Versie 2026` header cannot shadow the real month line and drop validity
  (`ecofix.py`, `test_publication_scan_skips_colliding_version_token`,
  `tests/test_ecofix.py`). The card has no `geldig`/`valable` keyword, so the
  shared `parse_valid_until` helper would return None; the month name is parsed
  directly and `valid_until` is set to the last day of that month for the monthly
  rotation binary sensor.
- **Two data-management columns per Fluvius row.** Bill the column matching the
  metering regime (dynamic = per-kwartier, the fourth column; Flexy = monthly, the
  fifth); they are equal today (`ecofix.py`).
- **ORES sub-area drift is fatal.** Nine identical ORES rows collapse to one key;
  any numeric divergence raises so a silent sub-area split cannot mis-bill
  (`ecofix.py`).
- **Mandatory Walloon fees are fatal on a miss.** The connection fee and green-energy
  contribution raise rather than zero out (`ecofix.py`,
  `test_missing_wallonia_connection_fee_is_fatal`, `tests/test_ecofix.py`).
- **Injection is never VAT-scaled.** Residential injection is VAT-exempt; the
  dynamic injection factor/base omit the VAT multiplier that the consumption side
  applies (`_ecofix_formulas.py`).

## Test fixtures

The tests read four PDF fixtures under `tests/fixtures/` via `fixture_text(name,
layout=True)` (mirroring `fetch_pdf_text_layout`):

| Fixture | Constant | Card variant |
| --- | --- | --- |
| `ecofix_motion.pdf` | `_MOTION` | Motion dynamic card (full yearly fee, Ecofix Digi) |
| `ecofix_motion_online.pdf` | `_MOTION_ONLINE` | Motion Online dynamic card (low yearly fee) |
| `ecofix_flexy.pdf` | `_FLEXY` | Flexy variable card (RLP-M monthly indicative) |
| `ecofix_be_motion_plus.pdf` | `_BE_MOTION_PLUS` | Be Motion+ dynamic card (no price for Ecofix Digi), from issue #239 |

All four are the May 2026 edition (`tests/test_ecofix.py`). What the archive's
engine made of the December 2026 page images of the Be Motion and Be Flexy pairs
is held as well (`tests/fixtures/archive_text_ecofix_be_motion_2026-12.txt`,
`tests/fixtures/archive_text_ecofix_be_motion_plus_2026-12.txt`,
`tests/fixtures/archive_text_ecofix_be_flexy_2026-12.txt`,
`tests/fixtures/archive_text_ecofix_be_flexy_plus_2026-12.txt`). Several tests
synthesize edge-case text inline rather than from a fixture (the July 2026 reflow,
the diverging data-management columns, the ORES drift, the version-token collision),
so those layouts are exercised without needing a separate fixture file.
`test_a_crafted_card_is_read_in_time_linear_in_its_length` hands the block, table,
levy, ORES and unit readers about 100,000 characters each of headings with no
closing heading, a long number, or ORES labels and unit statements with no
closing bracket.

## When the card changes, look here

Ranked by how likely a card re-render is to break them:

1. `_extract_fee_and_flanders_renewables` (`ecofix.py`) and `_flanders_energy_block`
   (`ecofix.py`): the Vlaanderen block is the most re-flowed part of the card
   (the July 2026 regression lived here). Watch the fee/renewable order and the
   `Verbruik` / `meter Piekuren` anchors.
2. `_dynamic_formula_match` (`_ecofix_formulas.py`) and the `_extract_energy` /
   `_extract_injection` dynamic branches: any change to the `Afname` / `Injectie`
   labels, the `Belpex 15M` wording, the sign glyph, or the unit box above them
   (see [The units the cards state](#the-units-the-cards-state)).
3. `_extract_flanders_dsos` (`ecofix.py`) and `_FLANDERS_LABELS` (`ecofix.py`):
   a Fluvius rename (labels are matched literally) or a change in the number of
   columns per row, especially if Fluvius diverges the two data-management regimes.
4. `_extract_wallonia_dsos` / `_extract_ores` / `_ORES_PATTERN` (`ecofix.py`):
   a Walloon column reorder or an ORES sub-area split (the latter raises by design).
5. `_extract_publication` (`ecofix.py`): a new header token near the month, or a
   language switch away from Dutch month names in `_DUTCH_MONTHS` (`ecofix.py`).
6. `discover()` / `_document_url` (`ecofix.py`): a change to the
   `_BASE_URL` path, the `EL_Ecofix_<slug>_NL.pdf` filename scheme, or the product
   lineup.
