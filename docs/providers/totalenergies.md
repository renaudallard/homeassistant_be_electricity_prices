# Provider: totalenergies

This document describes the `totalenergies` supplier extractor
(`providers/totalenergies.py`, with the products registered in
`_totalenergies_contracts.py`, the card readers in `_totalenergies_cards.py`,
the units their formulas are read in in `_totalenergies_formulas.py`, the
Smart cards' three bands in `_totalenergies_smart.py`, the
regulated overlays in `_totalenergies_overlays.py` and the professional
cards' readers in `_totalenergies_pro.py`), the code that turns TotalEnergies
Belgium's published residential and professional tariff cards into a
`SupplierSnapshot`. It is written for
a contributor who has to repair the extractor after TotalEnergies changes a
card layout. It is grounded in the module source and in `tests/test_totalenergies.py`,
which pins the expected parse output against real April 2026 fixtures and is the
ground truth for what the extractor must produce.

Related reading:

- [../provider-framework.md](../provider-framework.md) : the `SupplierExtractor`
  protocol, the `Contract` / `SupplierSnapshot` / `DsoOverlay` / `TaxOverlay` /
  `InjectionRates` dataclasses, the registry and the shared `_pdf` helpers.
- [../pricing-model.md](../pricing-model.md) : how `compute_breakdown` consumes
  the snapshot (energy formula, DSO overlay, taxes, injection credit).

## Overview

TotalEnergies is a full-service supplier that sells residential electricity in
all three Belgian regions: Flanders, Wallonia and Brussels. `EXTRACTOR.regions()`
(the union over every contract's `regions`, `providers/base.py`) therefore
resolves to all three. Only one product, Impact, is region limited (Wallonia
only, see the contracts table).

TotalEnergies publishes one PDF card per (product, region) at a stable,
predictable URL. The `/latest/` path segment auto rolls each month, so the
current card is always reachable without scraping a listing page
(`totalenergies.py`). The URL pattern (`_document_url`, `totalenergies.py`):

```
https://totalenergies.be/static/marketing-documents/b2c/tariff-card/latest/
    <SLUG>_ELECTRICITY_<REGION>_FR.pdf
```

where `<SLUG>` is the per contract file prefix (see table) and `<REGION>` is one
of `VL` / `WAL` / `BXL` (`_REGION_TO_CODE`, `_totalenergies_contracts.py`). All cards
are fetched in the French (FR) edition.

When the French card does not parse, `fetch` reads the same card's Dutch
edition (`_NL.pdf`) and reports the French error when that fails too, unless
the Dutch fetch failed transiently (a timeout, a 5xx), which is reported as
that network error so the coordinator waits it out instead of asking for a
layout report: in October 2026 the French address of myComfort Fixe in Brussels served the
injection card, and myEssential in Flanders a card with its green contribution
left blank, while both Dutch addresses served the right card.

Since October 2026 the feed-in offer is a card of its own,
`INJECTION_<SLUG>_ELECTRICITY_<REGION>_FR.pdf` (`_injection_url`), and the product
card prints no feed-in block. When the product card carries no injection leg,
`fetch` reads that card (`_fetch_injection`, `parse_injection_card`). The listing
links it for the variable and dynamic products only, but the address answers for
every product, the fixed ones serving the same "Injection Variable" offer their cards
printed until September, so the URL is built rather than looked up. The card must
be "TotalEnergies Injection Variable" (myDynamic: "Injection Dynamique", the Smart
products: "Injection myComfort Smart") for the
entry's region, `Injection pour l'électricité en Région ...`; the Dutch edition
(`Variabel Injectie`, `Injectie Dynamic`) stands in when the French one is the
wrong card or not of the tariff card's month, and is read through the same
`in_french` labels. On 5 October 2026 the French card of Electricité Fixe in
Flanders still said September and its Dutch edition October. Where neither
edition is of the tariff card's month, the first right card is read anyway, since
refusing it would hold back the tariff card too. A missing feed-in card (a 404 or
a web page in both languages) leaves no feed-in leg; a transient failure fails the
fetch, so the coordinator keeps the snapshot it holds. The French myComfort Fixe
card in Brussels is dated October but prints September's `0.024 * BELPEXM`, where
its Dutch edition and every other Brussels card print `0.0244`; it is billed as
printed.

The probe HEADs the French product card, which TotalEnergies rewrites with every
new month, and the French feed-in card, which it uploads on its own, and joins
the two keys, so a feed-in card that changes alone is fetched again.

A Dutch card is read too. TotalEnergies prints every card in both languages on
the same layout, so `parse_snapshot` puts the labels the parsers anchor on in
French first (`_DUTCH_LABELS` and `in_french`, `_totalenergies_cards.py`), month
names included. Up to September 2026 the product cards head their feed-in block
"Injectie" with their footnote's two to four stars, where the feed-in cards print
one, and the variable ones their monthly block "Verbruik Injectie": both are put
in French, so a Dutch card's feed-in reads as the French edition's. Left in
Dutch, a fixed card's feed-in lost its formula and a variable card's was not read
at all.
A card is Dutch when it says `Tariefkaart`. Before that,
`_check_card` (`totalenergies.py`) requires the product name of the
contract's `dutch_title` and the region's `Elektriciteit in het ... Gewest` line,
because the October 2026 Dutch uploads put cards at the wrong address and a card
sharing the layout would parse: the Brussels Electricité Variable address served
myEssential Variabel, the Flemish myComfort one myComfort Vast and the Brussels
myEssential one a gas card. A French card is held to the same test, on its
`french_title` and its `Électricité en Région ...` line, so a French address
serving a sibling product's card is refused and the Dutch card stands in rather
than billing the other product's rates and fee. The title is the product name
the card prints (`myComfort Variable`, `Impact Variable`), not the contract
label, which for myComfort is also how `myComfort Fixe` begins. Read side by side on the October 2026 cards, every
Dutch card that is the right one gives the French edition's snapshot, except
where the two editions print different figures: Electricité Variable in
Wallonia charges a 100,00 EUR fee in French and 94,34 in Dutch, and the Dutch
Brussels myDrive and myDynamic cards print `BTW % inbegrepen` with the rate
missing, which leaves the assumed 6%.

These PDFs contain rotated DSO and tax columns that pypdf cannot read (it emits
"Rotated text discovered. Output will be incomplete."). The extractor therefore
downloads with `fetch_pdf_text_layout` (pdfplumber, layout aware), unlike the
horizontal text only cards that most other providers parse with pypdf
(`totalenergies.py`).

## Contracts

Eleven residential electricity products and five professional ones are
registered (`_CONTRACTS`, `_totalenergies_contracts.py`). The
`test_totalenergies_is_registered` test asserts the count is exactly 16
(`tests/test_totalenergies.py`). The professional ones are described under
[The professional cards](#the-professional-cards). Two of the residential ones
are withdrawn, see [Withdrawn and unsupported products](#withdrawn-and-unsupported-products).

| Contract id | Label | Kind | Slug | Regions | Notes |
|---|---|---|---|---|---|
| `totalenergies_electricite_fixe` | TotalEnergies Electricité Fixe | fixed | `ELECTRICITE-FIXE` | V/W/B | Constant EUR/kWh, optionally bi-hourly |
| `totalenergies_electricite_variable` | TotalEnergies Electricité Variable | variable | `ELECTRICITE-VARIABLE` | V/W/B | Monthly-indexed (BELPEX_M_RLP, the plain BELPEX_M since January 2027) |
| `totalenergies_impact` | TotalEnergies Impact | variable | `IMPACT` | Wallonia only | CWaPE 3-band; flat supplier energy, band split is DSO-side; withdrawn 2026-12-01 |
| `totalenergies_mycomfort` | TotalEnergies myComfort | variable | `MYCOMFORT` | V/W/B | Monthly-indexed |
| `totalenergies_mycomfort_fixed` | TotalEnergies myComfort Fixe | fixed | `MYCOMFORT-FIXED` | V/W/B | Fixed variant of myComfort |
| `totalenergies_mycomfort_smart` | TotalEnergies myComfort Smart | tou | `MYCOMFORT-SMART` | V/W/B | Three bands of hours, each monthly-indexed |
| `totalenergies_mycomfort_smart_fixed` | TotalEnergies myComfort Smart Fixe | tou | `MYCOMFORT-SMART-FIXED` | V/W/B | The same bands at fixed rates |
| `totalenergies_mydrive` | TotalEnergies myDrive | variable | `MYDRIVE` | V/W/B | Monthly-indexed (EV-oriented); withdrawn 2026-12-01 |
| `totalenergies_mydynamic` | TotalEnergies myDynamic | dynamic | `MYDYNAMIC` | V/W/B | `factor * BELPEXH + base`, hourly billing |
| `totalenergies_myessential` | TotalEnergies myEssential | variable | `MYESSENTIAL` | V/W/B | Monthly-indexed |
| `totalenergies_myessential_fixed` | TotalEnergies myEssential Fixe | fixed | `MYESSENTIAL-FIXED` | V/W/B | Fixed variant of myEssential |
| `totalenergies_pro_procomfort` | TotalEnergies proComfort | variable | `PROCOMFORT` | V/W/B | Professional, monthly-indexed |
| `totalenergies_pro_procomfort_fixed` | TotalEnergies proComfort Fixe | fixed | `PROCOMFORT-FIXED` | V/W/B | Professional |
| `totalenergies_pro_prodrive` | TotalEnergies proDrive | variable | `PRODRIVE` | V/W/B | Professional, monthly-indexed |
| `totalenergies_pro_proessential` | TotalEnergies proEssential | variable | `PROESSENTIAL` | V/W/B | Professional, monthly-indexed |
| `totalenergies_pro_proessential_fixed` | TotalEnergies proEssential Fixe | fixed | `PROESSENTIAL-FIXED` | V/W/B | Professional |

Notes on the kind mapping:

- `tou` is the two Smart products' alone, see [myComfort Smart](#mycomfort-smart). No
  product is `tou_impact`.
- **Impact is declared `variable`, not `tou_impact`, on purpose.** The supplier
  energy on an Impact card is flat (the PIC/MEDIUM/ECO columns are all equal);
  the three band split lives entirely on the DSO side (`DsoOverlay.distribution_pic`,
  `distribution_medium` and `distribution_eco`, applied under `dso_tariff_mode=impact`). See
  `test_impact_parses_as_flat_supplier_energy_with_impact_dso_bands`
  (`tests/test_totalenergies.py`).
- **The other Walloon products bill their single rate under Impact.** Their
  cards, French and Dutch, say "Le tarif bihoraire n'est pas compatible avec la
  structure tarifaire incitative (Tarif IMPACT)" / "Het tweevoudig tarief is
  niet compatibel met de incitatieve tariefstructuur". `parse_snapshot` reads
  it on every product, the professional ones included
  (`_NO_BI_HOURLY_UNDER_IMPACT_RE`, before a Dutch card is put in French)
  into `single_under_impact` on the energy leg, and the engine then bills a
  day/night meter on Tarif Impact the single rate in every band rather than the
  ECO/night, PIC-MEDIUM/day mapping other suppliers print. Measured on the
  October 2026 cards with the residential load profile, the mapping over-billed
  11 to 29 EUR a year at 3500 kWh. A signing cohort is bound by the statement
  of the card of the month billed as well as its signing card's
  (`_with_billed_impact_rule`, `cohort_legs.py`), the same rule as Eneco's and
  Engie's converse; every Walloon card the archive holds, from September 2026,
  prints it, so no cohort moves today.
- **myDynamic bills per clock hour, not per quarter hour.** `DynamicRates.quarter_hourly`
  defaults `False` (`providers/_rates.py`) and TotalEnergies never overrides it,
  so the integration aggregates the ENTSO-E 15 minute curve to hourly for this
  contract (same grid choice as Frank/Luminus/Mega/Eneco, `providers/_rates.py`).
- 15 of the 16 contracts set `spot_indexed_injection`, derived in
  `totalenergies.py` as "every kind except dynamic": their credit indexes on a
  monthly mean the energy leg never fetches, so the flow has to offer the key.
  Only MyDynamic leaves it False, its energy formula collecting one already.
  This said "no contract sets it" long after that derivation landed.
- myDrive and Impact carry `withdrawn` (`_DRIVE_AND_IMPACT_WITHDRAWN`).

The per contract `regions` override exists because TotalEnergies's listing page
advertises every product in V/W/B, but some only have a Wallonia PDF; the rest
return a "200 OK" HTML 404 page (`_totalenergies_contracts.py`). `fetch` and `probe`
both reject a (contract, region) pair that is not in the contract's `regions`
(`totalenergies.py`).

### Withdrawn and unsupported products

myDrive (three regions) and Impact (Wallonia) were last published for November
2026. No December card came, and the residential listing stopped linking both
between the live check runs of 13 and 15 December 2026 (issue #204), while their
November cards stayed up at the live address and as the kept copies. Both are
`withdrawn` from 2026-12-01, so the setup picker marks them with a dagger, an
entry on one raises the `contract_withdrawn` Repairs card and the comparison
leaves them out (`Contract.withdrawn`). On the TotalEnergies side:

- `fetch` reads the copies kept of the last month sold (`last_card_month`), the
  feed-in card's too, never the live address, which TotalEnergies could give
  any other card. A copy gone fails as a missing card, and the coordinator then
  keeps the last card it read.
- `probe` answers a fixed key without asking anything: the last card never
  changes.
- `_card_kept` ends the archive coverage at the last month sold, and
  `_range_index` leaves a withdrawn product out of the live range.
- `settle_month` settles the last month sold, which no card of the product's
  own follows, on myComfort's next cards (`_SETTLES_WITHDRAWN`): every
  variable card of a month is printed at the same index and every
  feed-in card at the same Belpex_M, and myComfort is sold in every region.
  myDrive's and Impact's November 2026 settles at the indices myComfort's
  December cards print, on their own formulas: 237,8 EUR/MWh for the energy,
  232,7 for the feed-in in Flanders and 232,9 in Wallonia and Brussels. Left
  waiting, the month stayed provisional and was asked again every day. The
  month cache does not hold it back while the card held is the product's last
  (`withdrawn_on`, `snapshot_months.py`), though that card ends before the
  month after it.
- `live_check` leaves their slugs out of the catalog baseline, so either one
  coming back to the listing reads as new.

### myComfort Smart

myComfort Smart and myComfort Smart Fixe were uploaded on 14 December 2026 for all three
regions, for households with a communicating digital meter. Their energy is priced in
three bands, "Heures pleines", "Heures creuses" and "Heures super-creuses" (Piekuren,
Daluren, Superdaluren), each on its own monthly formula on Smart and at its own rate
for the term on Smart Fixe. The cards do not say which hours fall in which band; the
[product page](https://totalenergies.be/fr/particuliers/electricite-et-gaz/mycomfort-smart),
published later that month, does: 17:00-22:00, 07:00-11:00 with 22:00-01:00, and
01:00-07:00 with 11:00-17:00, "chaque jour", with no weekend or regional exception.

Those are the CWaPE bands, but the page also says the price is independent of the
capacity tariff in Flanders and of Tarif Impact in Wallonia. So both are `tou` on the
`daily_bands` schedule (`tou_slot`, `pricing.py`), and the entry's own network
configuration bills its network. `tou_impact` would have moved every household onto the
Impact network rates.

`extract_smart_energy` (`_totalenergies_smart.py`) reads them:

- The heading must list the bands dearest first; the row under it holds figures alone.
- Smart bills the monthly block's prices, else the table's row, the regulator's
  estimate. The one billed must be the three formulas at one index (`_solved`): the December
  2026 cards solve to 237,8 EUR/MWh in all three regions, as the rest of the range.
- The green contribution of the footnote comes out of the rates and the bases, as on
  the other cards (`_without_renewables`). The Dutch Smart cards word that footnote
  their own way ("de Groene Energiebijdrage (CEV)"), which `in_french` maps too.
- Smart Fixe prints no formula to check its row by, so its bands must not rise from
  the dearest to the cheapest. A contract keeps those of the card it was
  signed on (`bands_are_fixed`, `providers/__init__.py`).
- The feed-in card is "Injection myComfort Smart", the same file for both, one formula
  whatever the hour. The French Walloon one of December 2026 prints its monthly block
  under the Dutch heading; unread, 5,21 c/kWh was credited where it prints 9,34.

A closed month settles on the next card's index like the rest of the range, and the
Smart cards count among those `_range_index` asks (`monthly_index`).

## Fetch strategy

### Current card

`fetch` (`totalenergies.py`) validates the contract id and region, then
constructs the URL with `_document_url` and downloads via `fetch_pdf_text_layout`,
handing the extracted text to `parse_snapshot`. There is no listing scrape on the
hot path: the `/latest/` segment guarantees the URL always points at the current
month (`totalenergies.py`). `fetch_pdf_text_layout` treats an HTTP 200 that
returns `text/html` (a disguised 404) as a fetch failure, so a product that is
not actually published in a region raises rather than parsing an HTML error page
(`_pdf.py`). A withdrawn product is read off its last month's kept copies instead
(see [Withdrawn and unsupported products](#withdrawn-and-unsupported-products)).

### Probe (freshness key)

`probe` (`totalenergies.py`) issues a HEAD against the same per (contract,
region) URL and returns `head_freshness_key`'s first present header
(`Last-Modified`, then `ETag`; `_pdf.py`). Because TotalEnergies overwrites
each card in place under `/latest/`, `Last-Modified` is the correct freshness
signal, and the coordinator only re-runs `fetch` when it changes. `probe` returns
`None` for an unknown contract, an unknown region, or a region the contract does
not serve; the coordinator then falls back to its time based TTL. A withdrawn
product's key is fixed, `withdrawn <date>`, and nothing is asked.

### Historical fetch (archive)

TotalEnergies keeps every month's card beside the live one, the running
month's included: the same folder, with `<YYYY>_<M>_` in place of `latest/`
and the month not zero-padded, `<YYYY>_<M>_<SLUG>_ELECTRICITY_<REGION>_<FR|NL>.pdf`,
the `INJECTION_<SLUG>` cards the same from October 2026 and the professional
range under `b2b/` (`_card_url`). `fetch_for_month` reads a closed month off
that copy as `fetch` reads the live card, the Dutch edition when the French one
does not parse and the month's feed-in card where the card prints none, and
leaves the running month to `fetch`. A card not kept (the site's HTML page
under 200), one that does not read or one titled for another month is a
month with no card; a transient failure raises.

The copies go back to October 2025, to March 2026 for Electricité Fixe and
Variable and to April 2026 for Impact (`kept_from` on each contract, checked
on 7 December 2026). The Walloon cards of 2025 print their levies in a layout
the parser does not read ("federal energy contribution not found"), so
Wallonia counts from January 2026 (`_WALLONIA_READ_FROM`), which also covers
myDynamic there, kept from December 2025 only. myDynamic's Brussels cards
before April 2026 print their feed-in base on a line of its own, below the
factor, which the parser does not read either ("BELPEXH formula not found"),
so that product counts there from April 2026 (`_READ_FROM`). `archive_covers` (`_card_kept`)
gives the shared code those months, so no earlier one is asked of
TotalEnergies or of the repository's archive, and the range read while
settling skips the cards it leaves out. On 7 December 2026 the copies of September to
December were byte for byte the cards the archive caught live, and so was
February's against a capture of the live card. A copy can be issued again
after its month: every January 2026 card was re-uploaded on 6 March 2026, its
formulas unchanged, the Flemish and Brussels ones and myEssential's in Wallonia
with their monthly block at January's own index (110,37 EUR/MWh on myComfort
in Flanders) where the live card printed December's (87,21). The other Walloon
copies still print December's, 87,19 to 87,25, but no Walloon card before 2026
is read, so they have no December to settle. A month settles on the card after
it, never on its own block, and on no card issued again like these
(`_REISSUED`): December 2025 keeps its estimate. The other copies print the month before's index: October 2025 to
August 2026 on myComfort in Flanders within 0,2 EUR/MWh of the BELPEX_M_RLP
Mega's archived cards settled at, and their feed-in within the rounding of
the printed rate of the energy-charts monthly mean.

The same files are mirrored on TotalEnergies' product catalogue host,
`frontend.beproductcatalogprod.alzp.tgscloud.net/assets/documents/`, where
PR #193 found them. Until then this page said TotalEnergies keeps no archive:
the probe of 15 September 2026 tried dated folders only.

### Discovery (CI only)

`discover` (`totalenergies.py`) fetches the human `cartes-tarifaires` listing
pages, the residential one (`_LISTING_URL`) and the professional one
(`_PRO_LISTING_URL`), and regex-extracts every
`tariff-card/latest/<SLUG>_ELECTRICITY_(VL|WAL|BXL)_FR` slug, dropping the
regulated `TARIFF_SOCIAL` entry (not a residential-market product). This is used
by `live_check` to diff the live catalogue against the slugs of the products not
withdrawn;
it is not on the runtime fetch path. On a listing fetch error it returns an empty
set rather than raising. The professional listing names the gas cards too,
which the `_ELECTRICITY_` part of the pattern leaves out.

### The professional cards

The professional range sits under `b2b/` instead of `b2c/`
(`_PRO_CARDS`, `_card_url`), with the same file names, and every product is
published in all three regions, in French and Dutch. Its feed-in card is
`INJECTION_<SLUG>`, the fixed products' included, and all five serve the same
offer, "Injection Variable Pro". The offer is for professional customers using
under 100 MWh a year with a digital or bidirectional meter, on a low-voltage
connection below 56 kVA, as its cards say.

Up to September 2026 the product cards printed that offer themselves, as the
residential ones did: "Injection** (Compensation pour la rétrocession)" with
the formula under it and the month's figure in the monthly block,
`0.024 * BELPEXM -0.625` and 2,48 c€/kWh on proComfort in Flanders in September
2026. `parse_pro_snapshot` reads it with the residential reader
(`_extract_injection`), month-indexed on Belpex_M, and a closed month settles on
the next card's block like a residential one, September 2026 on October's
feed-in card. Left unread, with no feed-in card kept before October 2026, every
professional month before then credited nothing. The Walloon proComfort Fixe
cards of February to September 2026, April aside, are read off their Dutch
editions, the French ones leaving the first excise tranche unread, so their
feed-in rests on the Dutch labels above.

The cards are printed on the residential template, **excluding VAT** ("TVA non
incluse", "BTW niet inbegrepen"). `parse_snapshot` checks the title and region
as for any card and hands a professional one to
`_totalenergies_pro.parse_pro_snapshot`. What differs, checked on the
November 2026 cards:

- **The green energy contribution is billed on top of the energy price**, in a
  column of its own after the meter rates (1,382 c€/kWh in Flanders, 3,02 in
  Wallonia, 2,3134 in Brussels), where a residential card folds it into its
  prices. Both formulas solve to the same index, about 181,8 EUR/MWh, so the
  professional one carries none of it. `supplier_row` reads the fee, the four
  rates and the contribution under the consumption heading: a fixed card prints
  the fee first, a variable one after the rates, Brussels with the contribution
  on the line after the formulas.
- **No VAT on the formulas.** `_vat_multiplier` answers 1 on a card saying
  "TVA non incluse"; left on the residential 6%, a re-priced month billed 6%
  above the card. `TaxOverlay.vat_rate` is 0,21, which `apply_vat` resolves
  per entry like Engie's, Mega's and Bolt's professional cards.
- **The excise is the professional schedule**, 1,11, 0,90 and 0,83 c€/kWh to
  20 000, 50 000 and 1 000 000 kWh (`pro_excise`), read into
  `federal_excise_bands`. The Flemish cards head the first tranche "entre
  3.000 et 20.000 kWh", the Walloon and Brussels ones "entre 0 et 20.000";
  either starts from 0. A card whose first tranche carries no figure is
  refused: the Dutch proEssential card in Flanders left it blank in November
  and December 2026.
- **The Flemish energy fund** is the low-voltage row, 10,07 EUR/month
  (`pro_energy_fund`).
- **Brussels** prints the Sibelga row as mono, day, night, exclusive night,
  transport, metering and the capacity terms up to and above 13 kVA
  (`pro_brussels_dsos`), and the energy contribution as the first column of
  the excise table. The Flemish and Walloon network rows, the Walloon
  connection fee and the Brussels public service levy read as on a
  residential card.
- **The feed-in is exempt from VAT** by the card's own words ("exonérée de
  TVA", "vrijgesteld van btw"), so `vat_applies` stays False; a professional
  feed-in card without them would be taxed. The product cards that printed the
  offer until September 2026 say nothing of its VAT: their "TVA non incluse"
  heads the whole card, as a residential card's "TVA 6 % incluse" heads one whose
  feed-in is exempt all the same, and the offer is the one, on the same
  conditions, that the feed-in card calls exempt, so their block is read exempt
  too.
  `parse_injection_card` asks a
  professional contract for "Injection Variable Pro" ("Injectie Variabel Pro")
  and refuses the residential offer. A household's contract refuses this card
  in turn: its "Injection Variable" is how the professional title begins, so
  `_check_card` refuses a title followed by "Pro".

The variable products (proComfort, proDrive, proEssential) are month-indexed
and settle like the residential ones; they print at the same index and join
the range `_range_index` agrees on.

## Parsing

`parse_snapshot` (`totalenergies.py`) is the pure, test-exposed entry point.
It dispatches per region and per `TariffKind` and assembles the `SupplierSnapshot`.
All monetary values in the cards are printed in c€/kWh and divided by 100 to reach
EUR/kWh; annual fees (yearly fee, data-management, capacity, prosumer, power term)
stay in EUR.

Fields pulled and their helpers:

| Field | Helper | Source anchor |
|---|---|---|
| Energy rates | `_extract_energy` | `_totalenergies_cards.py` |
| Injection | `_extract_injection` | `_totalenergies_cards.py` |
| Publication label | `_extract_publication_month` | `_totalenergies_cards.py` |
| Federal excise (the tier from 0 kWh) | `_extract_federal_excise` | `_totalenergies_overlays.py` |
| Federal excise schedule (every tier, until July 2026) | `_extract_excise_bands` | `_totalenergies_overlays.py` |
| Federal energy contribution | `_extract_energy_contribution` + `_energy_contribution_from_table` | `_totalenergies_overlays.py` |
| Yearly fee + regional renewables | `_extract_fee_and_renewables` | `_totalenergies_overlays.py` |
| Wallonia connection fee | `_extract_connection_fee` | `_totalenergies_cards.py` |
| Flanders energy fund | `_extract_energy_fund` | `_totalenergies_overlays.py` |
| DSO overlay (Flanders) | `_extract_flanders_dsos` | `_totalenergies_overlays.py` |
| DSO overlay (Wallonia) | `_extract_wallonia_dsos` | `_totalenergies_overlays.py` |
| DSO overlay (Brussels) | `_extract_brussels_dsos` | `_totalenergies_overlays.py` |
| Validity date | `parse_valid_until` (shared) | `_validity.py` |

Notable parsing hurdles:

- **Two competing energy prices per card.** A variable card prints both the
  Vlaamse-Nutsregulator annual ESTIMATE (in the standard 4 column table) and the
  realized monthly indicative ("prix mensuels calcules sur base de la derniere
  valeur connue du BELPEX_M_RLP"). The billed price is the realized block, so the
  extractor prefers it and only falls back to the table estimate when the block is
  absent, or holds figures the card's formula cannot price as on the morning
  October 2026 cards (`_totalenergies_cards.py`, `_realized_monthly_consumption`,
  `_priced_on_formula`). The test pins realized (13,53 / 14,65 / 12,55 / 12,39)
  over estimate (15,62 / ...) values as illustrative
  (`tests/test_totalenergies.py`).
- **Per-contract table drift.** The `Consommation` row has 0 to 5 trailing
  asterisks and may or may not carry an intervening `Tarif annuel` / `Tarif mensuel`
  label; the four meter values (mono / jour / nuit / excl_nuit) are separated by
  `[ \t]+` and the row must end at the line break (`_totalenergies_cards.py`). The
  blanks before the row are read once, up to their last line break.
- **Split-line dynamic formula (Brussels).** Wallonia and Flanders print
  `0.1034 * BELPEXH + 1.75` on one line; Brussels splits it, printing the factor
  line then the bases after a `Formule tarifaire` header. `_resolve_consumption_formula`
  handles both (`_totalenergies_cards.py`). The factor is read from the start of its
  digits (`_FACTOR_ONLY_RE`).
- **Sign character variance.** Formula signs are parsed with `parse_sign` over the
  shared `SIGN_CHARS` class, which covers ASCII `+`/`-` plus several Unicode dashes
  that TotalEnergies flips between on re-renders (`_parse.py`).
- **DSO name to canonical key mapping.** Card labels are mapped to `DSO_*`
  constants via `_FLANDERS_LABELS` (`_totalenergies_overlays.py`) and `_WALLONIA_LABELS`
  (`_totalenergies_overlays.py`). Note the non-obvious ones: `Fluvius Kempen` maps to
  `DSO_FLUVIUS_IVEKA`, `Fluvius Midden-Vlaanderen` to `DSO_FLUVIUS_INTERGEM`, and
  Wallonia uses the exact card strings `ORES (Namur - Namen)`, `REGIE DE WAVRE`
  (-> `DSO_REW`), `RESA SA`.
- **Wrapped tax headers.** The Brussels and Flanders cards wrap the
  "Cotisation sur l'énergie" header across two lines, so the only machine readable
  copy is a column in the DSO table; see the historical bug note below.

## Energy formula per kind

```
fixed    -> FixedRates(single, peak, offpeak, exclusive_night, yearly_fixed_fee)
variable -> VariableRates(current, peak, offpeak, exclusive_night, yearly_fixed_fee)
            current is the realized monthly indicative when present, else the
            V-test table estimate
dynamic  -> DynamicRates(factor, base, yearly_fixed_fee)   # quarter_hourly=False
            factor = factor_pdf * vat * 10.0
            base   = sign * base_cents * vat / 100.0
```

A customer who leaves early owes the first year's fee on the fixed cards and six
months of it on the others, professional or not (`minimum_fee`, [the pricing
model](../pricing-model.md#the-standing-charge-of-a-contract-left-early)). It is read
before a Dutch card is put in French, in either language's words. Two fixed cards print the
six months in Dutch and the first year in French, as every other fixed card does in both:
myComfort Smart Fixe in Brussels (December 2026) and myEssential Fixe in Wallonia (September to
December 2026). The French card is billed.

The dynamic scaling converts the card's HTVA c€/kWh formula (against BELPEX in
EUR/MWh) into a VAT-incl EUR/kWh formula against a EUR/kWh spot. The derivation
is in the source (`_totalenergies_cards.py`): factor gains `vat * 10`, base gains
`vat / 100`. The VAT multiplier is read from the card header pattern `TVA\s*(\d+)\s*%`
via `_vat_multiplier` (`_totalenergies_cards.py`), defaulting to 1.06 when absent
(`_pdf.py`). The illustrative test pins Wallonia myDynamic
`0.1034 * BELPEXH + 1.75` (HTVA, 6% VAT) to `factor == 1.09604`, `base == 0.01855`
(`tests/test_totalenergies.py`); Brussels resolves the same factor with
`base == 0.04081` from the split layout (`tests/test_totalenergies.py`).

The `yearly_fixed_fee` (~90 EUR/yr, illustrative) comes from
`_extract_fee_and_renewables` (`_totalenergies_overlays.py`) and is shared across all
kinds (`_totalenergies_cards.py`).

### The units a formula is read in

The scaling above holds because every formula is a row of the price table, whose
column is headed "Prix de l'énergie (c€/kWh)", "Prix de l'énergie injection (c€/kWh)"
on the feed-in cards, and "Energieprijs" or "Prijs voor energie-injectie" over the
same "(c€/kWh)" on the Dutch editions and the professional cards. `unit_refused`
(`_totalenergies_formulas.py`) reads the unit off the heading's words, since the unit
printed nearest a formula is another column's: the fee's "(€/an)", and up to
September 2026 the green contribution's "(c€/kWh)". Every card from April to
November 2026 prints that spelling.

myDynamic's cards also state the Belpex H their formulas multiply, "est de 173,23
€/MWh en novembre 2026" ("is € 173,23 /MWh" on the Dutch product card, "est de
145,61€/MWh" for the feed-in). That unit is read with the figure and the blanks
folded out, so the three spacings read alike, and must be €/MWh. No card states its
monthly index. Where the sentence is of the card's own month, the row's first figure
must be the formula at that estimate, within 3% (`consumption_refused`,
`injection_refused`): every card from April to November 2026 prints it within
0,95%, so a formula restated tenfold under an unchanged heading is caught. The
Brussels and Flemish cards of April 2026 state March's estimate under April's
prices, which is why another month's sentence checks nothing. The two months are
compared with their accents folded: the Flemish and Walloon feed-in cards of
December 2026 state "en decembre 2026" under a title reading "décembre 2026",
and compared as printed their formula went unchecked. The November 2026
Brussels card, on myDrive's layout, states no estimate; a card without the sentence
reads on its heading alone, and one with a sentence this cannot read is refused.

The printed rates and the yearly fee are held to the same headings
(`check_energy_headings`, `_totalenergies_overlays.py`): between "Prix de
l'énergie" ("Energieprijs") and the consumption row every card in the archive, the
professional and Dutch ones included, heads its columns with "(c€/kWh)" and
"(€/an)" ("(€/jaar)") and nothing else, the green contribution's column under a
second "(c€/kWh)" until September 2026. A card heading either otherwise, a rate
per MWh or a fee per month, or dropping one, is refused rather than billed ten
or twelve times out: a fee of 8,33 a month would have been read as 8,33 a year.
The check runs once the energy leg is read, so a formula refused for its unit
says so first, and a card that would bill its printed rates for a formula
under another unit (below) is refused as well, the heading being theirs too.

A formula failing any of these is refused the way a missing one is: myDynamic's
raise, a variable card's raises where its footnote states the green contribution
and on every professional card, and otherwise bills its printed rates (the
residential cards up to September 2026),
and a monthly feed-in formula is dropped, the month's printed figure being credited
as it stands.

### The October 2026 fixed cards

From October 2026 the three fixed cards print the yearly fee as the first figure of
the consumption row, with the header after the four rates:

```
Consommation
100,00 22,74 24,52 21,19 21,70 Tarif annuel
```

and no longer print the green energy contribution (CEV) beside it. Footnote 0 says
instead that "les prix de l'énergie et les formules tarifaires ... comprennent la
Contribution Énergie Verte (CEV), dont le montant est fixé à : 1,57 € cent/kWh"
(2,85 in Brussels, 3,36 in Wallonia). `cev_included` reads that figure,
`consumption_row` reads the row (`_totalenergies_overlays.py`), and
`_without_renewables` (`_totalenergies_cards.py`) takes the contribution back out of every
printed rate and formula base, so it stays in `TaxOverlay` like every other card's
and the card's 22,74 is billed once, as 21,17 of energy plus 1,57 of contribution.
The price is the contract's for its term, contribution included, so
`TaxOverlay.renewables_signed` marks such a card and a contract signed on it keeps
its 1,57 with its 21,17 (`green_cost_beside`, `cohort_green.py`) instead of each
later card's figure. A price typed as the signed one is the contract's and holds the
contribution too, so that card's figure comes off each one typed (`_manual_energy_leg`)
and is billed beside it, whichever boxes were filled. Up to 2026.12.40 Edit settings
showed the card's 21,17 instead, and one typed back as shown is read as that. The
boxes now show the current card's figures as the contract states its own
(`_card_figures`): 22,74 to one signed on such a card, 21,17 to one signed before
October 2026, whose card printed the contribution beside the price.
A printed rate holds the footnote's figure once, while a formula holds it in its
base before VAT, and the base is grossed up by then. How much comes off that base
depends on the card's month, read from its title. The October 2026 cards bill the
contribution without VAT, so the base loses it grossed up. Taking the bare figure
off left every October formula high by the contribution's VAT, 0,09 c/kWh in
Flanders, 0,17 in Brussels and 0,20 in Wallonia, on every myDynamic hour and on
every month an entry with a key re-prices. Read that way the printed monthly rates
solved to 162,5 to 164,0 EUR/MWh by region; read without VAT on the contribution
they solve to 164,41 to 164,74 in all three, and the Wallonia myDynamic card's 22,62
is its formula at September's 156,41. From November 2026 the formulas bill VAT on
the whole base, the contribution included, so only the bare figure comes off and
the energy leg keeps the contribution's VAT. The December Electricité Variable cards
then solve to 237,8 EUR/MWh in all three regions, the index the professional cards,
which carry no contribution, solve to; read the October way they gave 238,5 to
239,7, a region apart. The December myDynamic card in Flanders prints 28,99 at
November's 232,9 and 21,34 at the 162,40 it states, both only this way. Nothing in
the text tells the two rules apart and a card with one column cannot be fitted, so
the month decides (`_CONTRIBUTION_TAXED_FROM`); a card whose month cannot be read
follows the November rule.
Adding the footnote's figure on top of the printed rate would bill it twice. Footnote
4, which passes a change in the law on to the customer, stands on the taxes and
surcharges, not on the price holding the contribution. The figure is the one the
earlier cards printed in a column of their own (1,57 and 2,85 on both), on the same
VAT-inclusive basis. A card without the footnote takes the old path unchanged.

The same cards dropped the injection block and the page of feed-in conditions,
which moved to the feed-in card read beside them (above). Its feed-in is the same
`BELPEXM` formula, so the registry keeps `spot_indexed_injection` on them. The
October myComfort Fixe card in Flanders spells the brand "Total Energies" in its
title, which `_extract_publication_month` allows.

### The October 2026 variable cards

The variable cards republished in October 2026 take the same layout, with a
`Tarif mensuel` header and the month formula on the next two lines:

```
Consommation
94,34 22,87 24,87 21,12 21,74 Tarif mensuel
0.1098 * BELPEXM_RLP 0.1223 * BELPEXM_RLP 0.0989 * BELPEXM_RLP 0.1034 * BELPEXM_RLP Formule tarifaire
+ 3.87 + 3.87 + 3.77 + 3.87
```

Brussels and Impact print the yearly fee alone on the line after the rates
(`25,34 27,34 23,60 24,21 Tarif mensuel` then `94,34`), so `consumption_row`
takes the fee from either place. The caller says how many rates it expects,
three Impact bands or four meter columns, because a row of four figures is
otherwise either four rates with the fee left blank or Impact's fee and its
three bands. The myDrive card in Wallonia first served on 1 October 2026 was the
first case and was refused rather than read as the second; its republication the
same day prints the fee and parses, billing 24,44 c/kWh as printed. Impact prints its one energy rate in
each band, and a card whose bands differed would be refused too. A row that
prints its yearly fee among the rates is an unfilled card and is refused: the
Impact card served on the morning of 1 October 2026 was a template with 94,34
in every column, and it read as 90,98 c/kWh of energy.

The first October cards printed their "A titre indicatif" block broken: every
figure in it was a formula base (`Compteur Simple : 3.87`), the formula with
its index term left out. The myComfort card in Brussels printed 7.01 under every
meter where its exclusive-night base is 6.91, so no comparison of figures with
bases catches every variant. `_priced_on_formula` (`_totalenergies_cards.py`) solves
each billed figure for the index instead, VAT off and against its own column's
`factor * index + base`, and a figure counts as a price only when every
column solves to at least 1 EUR/MWh: the broken blocks solve to between -4 and
-2. A card that fails it has its row billed instead, the Vlaamse Nutsregulator
estimate the table has always carried, and the row has to pass the same test or
the card is refused. Read as the price, the broken block billed 2,30 c/kWh in
Flanders where the card prints 22,87, and 4,16 c/kWh on myComfort in Brussels
where it prints 24,83. TotalEnergies filled the blocks in on its afternoon
republications (26,43 under "Compteur Simple" on the Brussels Electricité
Variable card, the formula at 158,6 EUR/MWh), and those are billed again. That
Brussels block is myComfort's to the cent under Electricité Variable's own
bases, 7.52 against 7.01, so it solved about 5 EUR/MWh below the rest of the
range and billed keyless entries 0,54 c/kWh low, as printed, until TotalEnergies
reprinted the card with myComfort's bases by 5 October. The live check fails on
such a block (`_expect_indicatives_at_the_range_index`, `scripts/live_check.py`),
and a closed month does not settle on it (`_range_index`, below).
A card stating its contribution in a footnote always prints the formula, so one
that does not is refused rather than billed unchecked. The block also no longer has an injection column, and
`_realized_monthly_injection` only reads a block headed `Injection`: the last
`Compteur Simple` of a consumption-only block credited 3,87 c/kWh of feed-in on
a card that offers none. Like the fixed cards, these take their feed-in from the
feed-in card beside them.

The footnote says the formulas include the contribution as well, and on every
card of the range but one they do. The myEssential card in Brussels of 1 October
2026 prints `0.11 * BELPEXM_RLP + 3.65` where the other Brussels cards print
bases of 7 and more: its four columns solve to one index, 165 EUR/MWh, only with
the contribution left out of the bases, and to 186,7 to 191,7 with it in, where
the rest of the range agrees to within 1,3 EUR/MWh with it in.
`_formulas_hold_contribution` (`_totalenergies_cards.py`) solves the billed rates both
ways and leaves the bases as printed only when the figures settle it that way;
the rates themselves still lose the contribution, which the tax leg bills. A
card with a single column, Impact, cannot say, and the footnote stands.

The test cannot fire on a Flemish card either. The two readings drift apart by
the contribution times the spread of `1 / factor` across the columns, and
Flanders' 1,57 c/kWh is small enough that the wrong reading misses by only 2,65
to 2,69 EUR/MWh on the October 2026 Electricité Variable, myComfort and myDrive
cards, under the 3 EUR/MWh the rule needs (Wallonia's 3,36 misses by 5,74 and
Brussels' 2,85 by 3,95, both caught). A Flemish card printing its bases without
the contribution would be read as its footnote says, and an entry with a key
billed 1,57 c/kWh short. No Flemish card does: myEssential in Flanders prints
`0.11 * BELPEXM_RLP + 3.09`, which fits with the contribution inside.

The October myDynamic cards drop the exclusive-night column: the header ends on
`Heures creuses` and the row prints three figures, `19,37 19,37 19,37 Tarif
mensuel`, with the yearly fee alone on the next line. `_meter_columns`
(`totalenergies.py`) reads how many columns a dynamic card prints off that header.
The formula carries the contribution like the rest of the range, and the card does
not mention injection anywhere, so a dynamic card without the word has no
injection leg of its own rather than failing for want of a `BELPEXH` feed-in
formula, and takes the hourly one from its "Injection Dynamique" card, `0.1 *
BELPEXH -1.3`. That card prints 10,92 as its estimate and 14,34 under
"Compteur Simple"; the hour's formula is what is billed.

The myComfort cards first served in Flanders and Brussels on 1 October 2026
were empty templates, with the rates left blank, and were refused. Both were
republished the same day and bill as printed, 23,18 and 26,43 c/kWh. Late on 1
October 2026 three October cards still failed, each because of what the URL
served rather than the parser:

- myComfort in Wallonia: the URL serves the Dutch card ("Tariefkaart ...
  myComfort Variabel"). Read since the Dutch cards are, see above.
- myComfort Fixe in Brussels: the URL serves the injection card ("Injection pour
  l'électricité"), with no consumption row at all. Read off the Dutch card since.
- myEssential in Flanders: the footnote says the prices include the
  contribution and leaves its amount blank ("dont le montant est fixé à : €
  cent/kWh"), so it cannot be taken back out of the rates, and the formula row
  prints its first base inline and the other three on the next line. Read off
  the Dutch card since, which prints 1,57.

### Month-indexed energy on the variable cards

Electricité Variable, myComfort, myDrive and myEssential print a
`factor * BELPEXM_RLP + base` formula beside their four meter columns and state
that the rates above it are computed on the *previous* month's index. The pairs
are read by `_consumption_month_formula` and attached by `_with_month_formula`
(`_totalenergies_cards.py`), which sets `month_indexed` and `rlp_indexed`, so the
delivery month's own mean re-prices the leg instead of the card's stale row.

From January 2027 the formulas are on the plain `BELPEXM`, "la moyenne
arithmétique de tous les prix Epex Spot DA par quart d'heure du mois de
fourniture", and the leg is month-indexed without `rlp_indexed`
(`rlp_weighted`). The professional cards still describe a BELPEX_M_RLP below
formulas on `BELPEXM`; the formula is what is read, and the printed rates bear
it out: every January card, professional, residential and Smart, solves to
183,3 to 183,5 EUR/MWh, where December's plain mean is 183,41 and its
weighted one 187,4. The cards up to September 2026 print the feed-in formula on
`BELPEXM` under an "Injection" heading, so the plain name counts as the
consumption's only above any mention of the feed-in (`formula_index_at`). The
columns have to name one index between them, and one of these two:
`BELPEXM-RLP`, as one column of the October 2026 myComfort card in Wallonia
spells it, is the weighted one, and any other name or a mix is a formula not
read. A professional card whose formula is not read is refused, as a residential
one stating its green contribution is: billed as printed it would stay at the
month before's index.

A factor is a figure followed by `*` and every other figure a base, wherever the
index token lands. proEssential's cards of October 2025 to May 2026 print an
exclusive-night base below one (`0.1012 * BELPEXM_RLP + 0.98` in March 2026), and
myDrive's of December 2025 in Flanders and Brussels an off-peak one (`+ 0.95`):
told apart by size, a factor below one and a base above it, those bases read as
factors, the formula was dropped and the months were billed at the index the
month before closed at.
The scaling is the dynamic branch's, because it is the same card printing the
same kind of formula: `factor * vat * 10`, `base * vat / 100`. Dividing both by
100 instead put the mono column at 0.02275 EUR/kWh against the 0.18140 it
prints, about 555 EUR a year at 3500 kWh.

The card defines the index's profile as "la moyenne arithmétique des profils
de consommations RLP ... de tous les gestionnaires de réseau en Belgique", every
DSO column alike, so the leg carries `rlp_blend="columns"`, as energie.be and
Luminus BasicFlex do for the same words. Solving the monthly rates for the
index, on the archived cards and the web.archive.org captures of the `latest/`
addresses (September 2025 to September 2026, April and June not captured),
gives the columns blend's monthly mean each time, to within 0,3 EUR/MWh on
the hourly reading the engine resolves and to 0,02 at quarter-hour resolution
in 2026; the distinct blend misses by up to 2,2 EUR/MWh in summer (August 2026:
the cards solve to 135,11, columns gives 134,93 hourly and 135,11 by quarter,
distinct 133,44), about 0,2 c/kWh on that month's rate. The October 2026 cards fold the green energy
contribution into the formula base but print a monthly rate with the
contribution outside the VAT, and solve to the September columns mean once it
is taken out that way, which is how `_without_renewables` takes it out of an
October card. From November the contribution's VAT stays in the formula (above).

A closed month settles on the next card (`settle_month`, `totalenergies.py`). The
cards never name the index their rates are printed at, but the next card's rates are
its own formulas at this month's, so solving them gives it: every October 2026 card
solves to 164,41 to 164,74 EUR/MWh, the median of its columns (on myDrive and
myEssential in Wallonia the columns spread from 164,26 to 164,72, far more than the
hundredth of a cent each rate is rounded to, the mono one at about 164,4), where the
engine's hourly reading of the columns blend gives 164,42, TotalEnergies having
weighed quarter hours since January 2026. The feed-in settles the same way on the
Belpex_M the injection card prints its rate at (2,74 c/kWh at
`0.2151 * BELPEXM -0.625` is 156,4). The card held for the month keeps every field;
only its month-indexed legs move, each rebuilt on its own formula with
`index_realised` recorded (`providers/_settle.py`), so a keyed entry bills the
settled figure too. The next card is the live one while its month runs and the
copy kept beside it after (`_card_url`); while it is not out or is titled for
another month, the month stays provisional and is asked again. Home Assistant does not download it to
learn that while the live card it already holds is dated before the next month
(`next_card_not_out`, `snapshot_store.py`): the layout read costs 10 to 13 s of CPU
on a Raspberry Pi. The feed-in card is uploaded on its own and can lag (Electricité
Fixe in Flanders still said September on 5 and 14 October 2026); the live fetch
reads it all the same, but only a feed-in card titled like the tariff card settles
the feed-in, and until it is out the energy settles and the month stays provisional;
the card archive writes the row with its energy settled and asks it again daily, so
the leg that settled outlives the next card being the live one.
The energy settles only on an index the rest of the range is printed at
(`_range_index`, `totalenergies.py`): every variable card of a month is printed
at the same one, and the Brussels Electricité Variable card of the afternoon of
1 October 2026, myComfort's block under its own bases, solves to 159,9 EUR/MWh,
which would have settled September 4,8 below the 164,7 of the rest for good. The
other variable cards titled for the same month are read, the region's first, and
the card's own index stands once one solves within `_INDEX_FIT` (1,3 EUR/MWh, the
fit of a card's own columns) of it. Where two other cards solve within that of
each other and not of it, the card is the misprinted one, and the month settles
at the mean of those two; so does a card whose block is not read. Left to wait for
a card corrected within the month, such a month stayed at its estimate for good
once the next month's card replaced it, about 10 EUR a month on 3500 kWh a year
with September 2026's index 29,6 EUR/MWh above August's. With no two cards titled
for the month agreeing, the rest of the range still carrying last month's title or
its block unread, the energy waits and the month stays provisional, so a
misprinted card heard first never settles alone. Settling reads at least one card
more for that, 10 to 13 s of CPU each on a Raspberry Pi, and up to 12 while the
range still carries last month's title, so what each card said is kept for an hour (`_RANGE_HEARD`,
keyed on the month of the copy read, the live cards apart), the
card a settlement reads for itself included: the contracts and regions settling in
one refresh read each card once, the cards already heard asked first, and a month
still provisional the next day reads them afresh.
A next card printed at the other index settles no energy: December 2026 is on
BELPEXM_RLP and January's cards print December's plain mean. Its feed-in, on the
plain mean all along, settles. The energy stays provisional and is asked again
each day, the next card and its feed-in card alone being read. An entry with a
day-ahead source bills its own weighted mean, which January's index would put
0,45 c/kWh short. One without bills the rate its card printed, at November's
index: 29,61 c/kWh on myComfort in Flanders, where December's own gives 23,89.
TotalEnergies publishes BELPEX_M_RLP month by month in a PDF linked from its
"Historique de la Valeur des Indices" page, two to three months late, which is
not read.
Only a rate read off a card's "prix mensuels" block is an index
(`monthly_rates_printed`, `_totalenergies_cards.py`): where the block is not read
the parser bills the table row, the regulator's annual estimate, which on the
October 2026 Electricité Variable edition in Flanders that printed its block as the
bases solves to 161,9 EUR/MWh. Such a card's energy settles on the index the rest
of the range agrees on, and its feed-in waits for a feed-in card whose block is
read. Once the live card has moved past the next one, the month settles on the
copies kept of the next month's cards, so a row no run settled while the next card
was served (no two cards of the range agreed, or the feed-in card never carried
the month) still settles. Until the copies agree, or while no copy is kept, the
month stays provisional: a keyless entry bills the index its own card printed, the
month before's, and a keyed one the engine's hourly mean, and the archive's daily
run asks the row again.

The four carry the registry twin `month_indexed_energy` (`_MONTH_INDEXED_ENERGY`,
`totalenergies.py`), without which the config flow never offers the optional
ENTSO-E key on the no-solar and compensation regimes and the re-price has no
spots to resolve against: the parser half alone reached only the injection
regime, through `spot_indexed_injection`.

Impact prints the same formula the same way, but once per CWaPE band rather
than once per meter column, because its ENERGY leg does not band at all: the
three bands are the network side, and the card shows one rate for all of them.
`_consumption_month_formula` returns the pairs it finds and
`_with_month_formula` puts a single repeated pair on the one rate the leg has,
leaving the peak, off-peak and night coefficients unset, because that leg has
no such columns to re-price. Its September 2026 Wallonia card inverts to
135,07 EUR/MWh, the same index the four sibling cards solve to that month, and
requiring four pairs left it alone on the previous month's row.

### DSO overlay coverage

| Region | Sub-areas mapped | Row width | Fields surfaced |
|---|---|---|---|
| Flanders | 8 Fluvius sub-areas (`_FLANDERS_LABELS`) | 9 numbers | `distribution_single` (digital, includes transport), `capacity_eur_per_kw_year`, `data_management_per_year` (the quarter-hourly read column, equal to the annual or monthly read one on every card so far), `prosumer_eur_per_kva_year` |
| Wallonia | AIEG, AIESH, ORES (Namur), REW, RESA (`_WALLONIA_LABELS`) | 12 numbers | `distribution_single/peak/offpeak/exclusive_night`, Impact `pic/medium/eco`, `transport`, `data_management_per_year` (terme fixe), `prosumer_eur_per_kva_year` |
| Brussels | Sibelga | 7 numbers + power term | `distribution_single/peak/offpeak/exclusive_night`, `transport`, `data_management_per_year` (metering + power term), `brussels_osp_by_tier` |

Region specifics:

- **Flanders** distribution already includes transport, so `transport=0.0` and the
  c€/kWh lands in `distribution_single` (same convention as Engie/Luminus/Mega
  Flanders, `_totalenergies_overlays.py`, `tests/test_totalenergies.py`).
  The Flanders row's 9th column is surfaced into `prosumer_eur_per_kva_year`
  (`_totalenergies_overlays.py`); capacity is a Flanders only field.
- **Wallonia** rows carry 12 numbers; the extractor surfaces mono/jour/nuit/excl,
  the Impact PIC/MEDIUM/ECO triplet, terme fixe (as `data_management_per_year`),
  transport and prosumer. The two capacity columns (cols 10-11) are not surfaced
  (`_totalenergies_overlays.py`, `tests/test_totalenergies.py`).
- **AIEG's night rate of May 2026** is misprinted on every Walloon card of that month, household and
  professional, French and Dutch: the row prints the day rate again (12,05 and 11,37 c€/kWh). CWaPE's
  sheet has 6,28576 excluding VAT for the night and for the night circuit alike, 6,66 with VAT, which
  the same row prints for the circuit and TotalEnergies' other cards of 2026 print for both. The
  night takes the row's circuit figure (`_MISPRINTED_NIGHT`,
  `_totalenergies_overlays.py`), for that area, month and figure alone: any other figure is billed as
  printed.
- **Brussels** Sibelga has no separate capacity charge, so the metering fee and the
  `<=13kVA` "Terme de puissance mise a disposition" power term are folded together
  into `data_management_per_year` (`_totalenergies_overlays.py`). The OSP annual fee
  table is parsed by the shared `parse_brussels_osp` into `brussels_osp_by_tier`
  (`_parse.py`). The test pins `data_management_per_year == 14.73 + 50.07`
  (illustrative, `tests/test_totalenergies.py`).

### Tax overlay

`TaxOverlay` is built in `parse_snapshot` (`totalenergies.py`):

- `federal_excise`: first excise tier, the one from 0 kWh whatever its upper bound
  (3.000 kWh so far, 20.000 kWh on the table the law of 25 October 2026 set),
  mandatory, raises on a miss
  (`_totalenergies_overlays.py`). Illustrative pinned value 0.0503 EUR/kWh across all
  three regions (`tests/test_totalenergies.py`).
- `federal_excise_bands`: every `Consommation entre ... kWh` tier from the first
  (`excise_tier_bands`, `_parse.py`), which the cards print
  as a degressive schedule until July 2026 (5,03 / 5,03 / 4,82 / 4,75), so
  `resolve_excise_band` blends it over the household's volume as it does Engie's and
  Mega's. A table whose tiers all carry one rate (August 2026 on) is one rate and leaves
  it None, which keeps the law's 4,876 replacing the card's rounded 4,88.
- `energy_contribution`: federal levy. Read from the labelled "Cotisation sur
  l'énergie" line, or, when the header is wrapped, from the DSO table fallback
  (see historical bug). Both readers return `None` on a miss rather than 0.0, so
  a card that PRINTS a zero is taken at face value while a card that omits the
  row entirely still raises (`totalenergies.py`). That distinction
  matters since 2026-08-01: the levy fell to zero, and the old
  `if energy_contribution == 0.0: raise` would have taken every TotalEnergies
  contract offline the way it took Frank offline (issue #49).
  `test_zero_energy_contribution_is_accepted` (`tests/test_totalenergies.py`)
  and `test_missing_energy_contribution_is_fatal` pin both halves.
- Regional renewables land in exactly one of `flanders_renewables`,
  `wallonia_renewables`, `brussels_renewables` per region (all others 0), taken
  from the second number on the fee+renewables line (`_extract_renewables`,
  `_totalenergies_overlays.py`). Illustrative: Flanders 0.0157 (green + cogen merged),
  Wallonia 0.032, Brussels 0.0285 (`tests/test_totalenergies.py`).
- `region_connection_fee`: Wallonia only ("Redevance de raccordement"), mandatory
  there, raises on a miss (`_totalenergies_cards.py`). Illustrative 0.0007 EUR/kWh.
- `energy_fund_eur_per_month`: Flanders only ("Résidence principale sans tarif
  social" line, "Hoofdverblijfplaats zonder sociaal tarief" on a Dutch card,
  `_extract_energy_fund`, `_totalenergies_overlays.py`). A card without the line
  reads 0.
- `vat_rate` is set to `0.0`, meaning the snapshot's consumption prices are already
  VAT-incl and must not be rescaled by the pricing engine (`providers/base.py`).
  The dynamic path applies VAT during parsing (see above); the fixed/variable table
  and realized values are stored as printed.

### Injection

Two shapes, selected on `kind` in `_extract_injection` (`_totalenergies_cards.py`):

- **Dynamic contracts: hourly `factor * spot + base`.** The injection block prints
  the formula on one clean line ("0.1 * BELPEXH -1.3 ...") on every card read
  (myDynamic's Brussels cards before April 2026 put the base on the next line and
  are not read, `_READ_FROM`); the regex anchors
  after the `Injection` header so the consumption formula above is never captured
  (`_totalenergies_cards.py`). `factor = f_pdf * 10.0`, `base = b_cents / 100.0`,
  with **no VAT scaling** because residential injection is VAT-exempt
  (`providers/_rates.py`). Illustrative Wallonia: `0.1 * BELPEXH - 1.3` ->
  `factor == 1.0`, `base == -0.013` (`tests/test_totalenergies.py`). A
  dynamic card whose injection block is missing the BELPEXH formula raises rather
  than silently pricing feed-in at the flat monthly rate every hour
  (`_totalenergies_cards.py`, `tests/test_totalenergies.py`).
- **Non-dynamic contracts: month-indexed Belpex_M formula.** The table injection value is
  the V-test annual ESTIMATE; the billed value is the realized monthly indicative
  ("prix mensuels de l'injection"), so `_realized_monthly_injection`
  (`_totalenergies_cards.py`) overrides `current`, and the month formula printed under
  the injection heading is surfaced as `factor`/`base` with `month_indexed`, so
  the delivery month's mean re-prices it (`_totalenergies_cards.py`), and a closed
  month settles on the next feed-in card (`settle_month`, `totalenergies.py`), the
  fixed products included: their cards fix the consumption price alone ("Le prix de
  l'injection est un prix variable et est indexé mensuellement selon la formule reprise
  dans le tableau"), so a contract keeps the formula it signed and not the figure
  beside it. Illustrative 0.0112 EUR/kWh for both a variable and a
  fixed card (`tests/test_totalenergies.py`).

This places TotalEnergies in two of the injection taxonomy shapes
(`docs/pricing-model.md`): shape (b) hourly factor*spot+base for myDynamic, shape (d)
month-indexed formula for every other product. Until September 2026 both came off
the product cards, and from October 2026 they come off the separate feed-in cards.
Shape (c) spot-indexed-variable is not used, which is a statement
about the INDEX and not about the flag: 15 of the 16 contracts set
`spot_indexed_injection`, because a monthly-mean credit needs spots the energy leg
never fetches.

There is **no supplier-side prosumer/PV forfait**: `supplier_prosumer_eur_per_kva_year`
is left `None` (`SupplierSnapshot` default, `providers/base.py`). The only
prosumer charge is the DSO tariff (`DsoOverlay.prosumer_eur_per_kva_year`), surfaced
for both the Flanders and Wallonia rows where the card publishes it.

## Quirks and historical bugs

The land mines a future maintainer must know, each traceable to a source comment:

- **Rotated columns need pdfplumber.** pypdf cannot read the rotated DSO/tax cells;
  the extractor uses `fetch_pdf_text_layout` for these cards while other providers
  stay on pypdf (`totalenergies.py`).
- **Realized monthly indicative vs annual estimate.** For variable/fixed cards the
  table row is the regulator's annual estimate; billing uses the realized monthly
  indicative block. Prefer the realized block on both the consumption and injection
  sides (`_totalenergies_cards.py`).
- **Wrapped "Cotisation sur l'énergie" header (Brussels + Flanders).** These cards
  wrap the label across two lines, so the labelled `_extract_energy_contribution`
  regex misses. The fallback `_energy_contribution_from_table` reads the levy from a
  DSO table column: the 7th SIBELGA number in Brussels, the 8th of nine on any
  Flanders Fluvius row (it is federal and identical across rows). Without this the
  all-in price silently dropped the contribution (~0.20 c€/kWh);
  `parse_snapshot` raises when both attempts return `None`
  (`totalenergies.py`; tests ).
- **3-column card must fail loud.** The old 4-value regex used `\s+` between groups,
  spanning the line break and grabbing the 90,00 yearly fee as the exclusive-night
  rate (0.90 EUR/kWh) with no error. The row now ends at the line break, so a card
  with too few columns misses and raises (`_totalenergies_cards.py`,
  `tests/test_totalenergies.py`).
- **Impact is flat supplier energy with DSO-side bands.** It used to fail to parse
  as a standard variable card. The PIC value under `Heures PIC/MEDIUM/ECO` is the
  single supplier rate; the band variation comes from the DSO Impact distribution
  (`_totalenergies_cards.py`, `tests/test_totalenergies.py`).
- **Distinct anchors for the two BELPEX formulas.** Both consumption and injection
  print `factor * BELPEXH`. Consumption always appears first (so the first match is
  consumption, `_totalenergies_cards.py`); injection is anchored after the
  `Injection` header so the consumption formula cannot be mistaken for it
  (`_totalenergies_cards.py`).
- **Same-line base regex guards against back-off.** The tail regex uses `(?=\s|$)`
  to stop `[\d.,]+` from backing off `0.1034` to `0.103`, and `(?!\s*\*\s*BELPEXH)`
  to avoid grabbing the next column's formula (`_totalenergies_cards.py`).
- **Sibelga power term is a separate line.** The `<=13kVA` "Terme de puissance mise
  a disposition" is not in the DSO row; it is folded into `data_management_per_year`
  and is mandatory (raises on a miss, `_totalenergies_overlays.py`).
- **Mandatory levies fail loud.** Federal excise, Wallonia connection fee and the
  Sibelga power term all raise rather than defaulting to 0, so a layout drift
  surfaces as an extractor failure instead of an undercounted bill
  (`_totalenergies_cards.py`, `_totalenergies_overlays.py`). The energy contribution raises only on
  a genuinely absent row — a printed zero is a valid rate since
  2026-08-01, not drift.
- **200-OK HTML 404s.** Some products only publish a Wallonia PDF; the others return
  a "200 OK" HTML 404, which `fetch_pdf_text_layout` rejects. The per-contract
  `regions` override (e.g. Impact = Wallonia only) keeps the extractor from ever
  requesting a non-existent card (`totalenergies.py`).
- **A card costs its length.** A pattern tried from every place it could start or
  split read the rest of a long run again from each: a long word or a line of
  titles in the heading, digits before a factor or on the index line, blank lines
  after `Formule tarifaire`, `Consommation`, the exclusive-night header and a feed-in
  card's title, feed-in headings over and over on one line, and blanks around the
  slash of the feed-in formula. Each run is now read once: a heading's line stops at
  the next heading on it, a figure is read from the start of its digits and a slash
  with its blanks is one optional piece. A crafted card of 100,000 characters takes
  milliseconds where it took seconds to hours
  (`test_a_crafted_card_is_read_in_time_linear_in_its_length`,
  `tests/test_totalenergies.py`), and a real card after a crafted row still reads its
  own rates (`test_a_crafted_row_before_a_real_card_leaves_its_reading_alone`).

## Test fixtures

The tests exercise six real April 2026 fixture PDFs and the other cards listed below under `tests/fixtures/`
(all read with `layout=True`, i.e. pdfplumber):

| Fixture | Card variant |
|---|---|
| `totalenergies_dynamic_w.pdf` | myDynamic, Wallonia (same-line formula, 12-col DSO rows, connection fee) |
| `totalenergies_dynamic_v.pdf` | myDynamic, Flanders (9-col Fluvius rows, capacity, transport folded into distribution) |
| `totalenergies_dynamic_b.pdf` | myDynamic, Brussels (split-line formula, Sibelga row + power term, OSP) |
| `totalenergies_impact_w.pdf` | Impact, Wallonia (flat supplier energy, CWaPE DSO bands) |
| `totalenergies_mycomfort_fixed_w.pdf` | myComfort Fixe, Wallonia (bi-hourly fixed rates) |
| `totalenergies_mycomfort_w_2026-05.pdf` | myComfort, Wallonia, May 2026 (AIEG's night rate misprinted) |
| `totalenergies_mycomfort_v.pdf` | myComfort, Flanders (realized monthly indicative vs annual estimate) |
| `totalenergies_mycomfort_v_2026-01.pdf` | myComfort, Flanders, January 2026, the copy kept beside the live card (re-uploaded on 6 March 2026, its block at January's own index) |
| `totalenergies_mycomfort_v_2026-02.pdf` | the same, February 2026 (formula in decimal commas, block at January's index) |
| `totalenergies_mydrive_v_2026-02.pdf` | myDrive, Flanders, February 2026 (bases `1,5`, `2,6`, `1` and `1,92`) |
| `totalenergies_mydrive_v_2025-12.pdf` | myDrive, Flanders, December 2025 (off-peak base `+ 0.95`, below one, on the two-line layout) |
| `totalenergies_mydrive_v_2026-11.pdf` | myDrive, Flanders, November 2026, its last card, the copy kept beside the live one |
| `totalenergies_injection_mydrive_v_2026-11.pdf` | myDrive's feed-in card, Flanders, November 2026 (`0.03187 * BELPEXM -0.502`) |
| `totalenergies_mycomfort_v_2026-12.pdf` | myComfort, Flanders, December 2026 (printed at 237,8, settling myDrive's November) |
| `totalenergies_injection_mycomfort_v_2026-12.pdf` | myComfort's feed-in card, Flanders, December 2026 (6,80 c/kWh, a Belpex_M of 232,7) |
| `totalenergies_electricite_fixe_v_2026-10.pdf` | Electricité Fixe, Flanders, October 2026 (fee on the consumption row, CEV in the price) |
| `totalenergies_myessential_fixed_w_2026-10.pdf` | myEssential Fixe, Wallonia, October 2026 (the same layout, no feed-in block) |
| `totalenergies_electricite_variable_v_2026-10.pdf` | Electricité Variable, Flanders, October 2026 (fee on the row, indicative block at a zero index) |
| `totalenergies_electricite_variable_b_2026-10.pdf` | Electricité Variable, Brussels, October 2026 (fee on the line below the rates) |
| `totalenergies_impact_w_2026-10.pdf` | Impact, Wallonia, October 2026 (three bands, fee below) |
| `totalenergies_mydrive_w_2026-10.pdf` | myDrive, Wallonia, October 2026, the first card served on 1 October (no yearly fee printed: refused; the republication parses) |
| `totalenergies_mycomfort_b_2026-10.pdf` | myComfort, Brussels, October 2026 (block at no index, 7.01 against a 6.91 base) |
| `totalenergies_electricite_variable_b_2026-10_filled.pdf` | Electricité Variable, Brussels, October 2026 afternoon (block filled in, billed) |
| `totalenergies_impact_w_2026-10_template.pdf` | Impact, Wallonia, October 2026 morning (unfilled, the fee in every rate column: refused) |
| `totalenergies_mydynamic_v_2026-10.pdf` | myDynamic, Flanders, October 2026 (three meter columns, fee below, no feed-in block) |
| `totalenergies_mydynamic_w_2026-10.pdf` | myDynamic, Wallonia, October 2026 (the same, base printed `5,40`) |
| `totalenergies_myessential_b_2026-10.pdf` | myEssential, Brussels, October 2026 (formula bases printed without the contribution its footnote names) |
| `totalenergies_mycomfort_smart_v_2026-12.pdf` | myComfort Smart, Flanders, December 2026 (three bands, each with its formula) |
| `totalenergies_mycomfort_smart_w_2026-12_nl.pdf` | the same, Wallonia, in Dutch |
| `totalenergies_mycomfort_smart_b_2026-12.pdf` | the same, Brussels |
| `totalenergies_mycomfort_smart_fixed_v_2026-12_nl.pdf` | myComfort Smart Fixe, Flanders, December 2026, in Dutch |
| `totalenergies_mycomfort_smart_fixed_w_2026-12.pdf` | the same, Wallonia |
| `totalenergies_mycomfort_smart_fixed_b_2026-12_nl.pdf` | the same, Brussels, in Dutch |
| `totalenergies_injection_mycomfort_smart_v_2026-12_nl.pdf` | the Smart feed-in card, Flanders, December 2026, in Dutch |
| `totalenergies_injection_mycomfort_smart_w_2026-12.pdf` | the same, Wallonia (French, the monthly block headed in Dutch) |
| `totalenergies_electricite_variable_v_2026-12.pdf` | Electricité Variable, Flanders, December 2026 (VAT on the contribution in the formula, 237,8) |
| `totalenergies_electricite_variable_w_2026-12.pdf` | the same, Wallonia |
| `totalenergies_electricite_variable_b_2026-12.pdf` | the same, Brussels |
| `totalenergies_mydynamic_v_2026-12.pdf` | myDynamic, Flanders, December 2026 (28,99 at 232,9, 21,34 at 162,40) |
| `totalenergies_mydynamic_b_2026-12_nl.pdf` | the same, Brussels, in Dutch (its own wording of the six months owed on leaving early) |
| `totalenergies_injection_mycomfort_v_2026-10.pdf` | myComfort feed-in card, Flanders, October 2026 ("Injection Variable", `0.02151 * BELPEXM -0.625`, 2,74 for the month) |
| `totalenergies_injection_electricite_fixe_v_2026-09.pdf` | Electricité Fixe feed-in card, Flanders, as still served on 5 October 2026 (dated September) |
| `totalenergies_injection_electricite_fixe_v_2026-10_nl.pdf` | its Dutch edition, dated October |
| `totalenergies_injection_mydynamic_w_2026-10.pdf` | myDynamic feed-in card, Wallonia, October 2026 ("Injection Dynamique", `0.1 * BELPEXH -1.3`) |
| `totalenergies_injection_mydynamic_v_2026-10_nl.pdf` | myDynamic feed-in card, Flanders, October 2026, Dutch edition |
| `totalenergies_pro_procomfort_v_2026-11.pdf` | proComfort, Flanders, November 2026 (`tests/test_totalenergies_pro.py`) |
| `totalenergies_pro_procomfort_v_2026-11_nl.pdf` | its Dutch edition, read to the same figures |
| `totalenergies_mycomfort_v_2027-01.pdf` | myComfort, Flanders, January 2027 (formulas on the plain `BELPEXM`) |
| `totalenergies_mycomfort_b_2027-01_nl.pdf` | myComfort, Brussels, January 2027, Dutch |
| `totalenergies_mycomfort_smart_v_2027-01_nl.pdf` | myComfort Smart, Flanders, January 2027, Dutch, as served under myComfort Fixe's address |
| `totalenergies_pro_procomfort_w_2027-01.pdf` | proComfort, Wallonia, January 2027 (formulas on `BELPEXM`, text still naming BELPEX_M_RLP) |
| `totalenergies_pro_proessential_w_2027-01_gas.pdf` | proEssential's gas card, as served under the electricity address (refused) |
| `totalenergies_pro_procomfort_w_2026-11.pdf` | proComfort, Wallonia (contribution 3,02, connection fee) |
| `totalenergies_pro_procomfort_b_2026-11_nl.pdf` | proComfort, Brussels, Dutch (Sibelga row with capacity terms, excise columns) |
| `totalenergies_pro_procomfort_fixed_b_2026-11.pdf` | proComfort Fixe, Brussels (fee first on the row) |
| `totalenergies_pro_procomfort_fixed_v_2026-11.pdf` | proComfort Fixe, Flanders (titled "pro Comfort Fixe") |
| `totalenergies_pro_proessential_v_2026-11_nl.pdf` | proEssential, Flanders, Dutch (first excise tranche blank: refused) |
| `totalenergies_pro_proessential_fixed_w_2026-11_nl.pdf` | proEssential Fixe, Wallonia, Dutch (fee 35) |
| `totalenergies_pro_prodrive_b_2026-11.pdf` | proDrive, Brussels |
| `totalenergies_pro_proessential_v_2026-02.pdf` | proEssential, Flanders, February 2026 (decimal commas, exclusive-night base `0,97`) |
| `totalenergies_pro_proessential_v_2026-03.pdf` | proEssential, Flanders, March 2026 (exclusive-night base `0.98`, its own feed-in block, `0.02132 * BELPEXM -0.625`) |
| `totalenergies_pro_procomfort_v_2026-03.pdf` | proComfort, Flanders, March 2026 (the range February settles with) |
| `totalenergies_pro_procomfort_v_2026-05_nl.pdf` | proComfort, Flanders, May 2026, Dutch (monthly block headed "Verbruik Injectie") |
| `totalenergies_pro_procomfort_w_2026-05_nl.pdf` | proComfort, Wallonia, May 2026, Dutch (AIEG's night rate misprinted) |
| `totalenergies_pro_procomfort_fixed_w_2026-06_nl.pdf` | proComfort Fixe, Wallonia, June 2026, Dutch (feed-in block headed "Injectie***", billed since the French card does not read) |
| `totalenergies_injection_pro_procomfort_v_2026-11.pdf` | "Injection Variable Pro", Flanders (`0.04288 * BELPEXM -0.502`, exempt from VAT) |
| `totalenergies_injection_pro_procomfort_v_2026-11_nl.pdf` | its Dutch edition |

## When the card changes, look here

Ordered by how likely a card change is to break them:

1. **URL pattern**: `_BASE_URL` / `_card_url` / `_document_url` (`totalenergies.py`)
   and `_REGION_TO_CODE` (`_totalenergies_contracts.py`). If TotalEnergies renames the `/latest/` path, a product
   slug, or an FR suffix, every fetch and probe 404s; if it renames the
   `<YYYY>_<M>_` copies, every past month is a month with no card.
2. **Consumption table regex**: `_extract_energy` (`_totalenergies_cards.py`). New
   asterisk counts, a new intervening label, or a changed column count breaks fixed
   and variable parsing.
3. **Realized monthly block**: `_MONTHLY_BLOCK_RE` and `_realized_monthly_consumption`
   / `_realized_monthly_injection` (`_totalenergies_cards.py`). A
   reworded "prix mensuels ... BELPEX_M_RLP" heading or changed meter labels
   (`Compteur Simple`, `Heures Pleines/Creuses`, `Compteur Excl. Nuit`, `Heures PIC`)
   silently reverts the extractor to the annual estimate.
4. **Dynamic formula**: `_resolve_consumption_formula` and the injection regex
   (`_totalenergies_cards.py`). A layout change to `factor * BELPEXH + base`,
   or a swap of `BELPEXH` for another spot token, breaks myDynamic. Re-check the
   split-line Brussels path too. A reworded price heading or Belpex H sentence, or
   a row no longer priced at the stated estimate, refuses the formulas
   (`_totalenergies_formulas.py`).
5. **Fee + renewables line**: `_extract_fee_and_renewables` (`_totalenergies_overlays.py`).
   Both numbers are mandatory; a moved or reshaped `Tarif (mensuel|annuel)` anchor
   raises. On a card whose footnote 0 says its prices include the CEV, the fee comes
   from the consumption row and the contribution from the footnote, so a reworded
   footnote sends the card back to the old path, which then raises.
6. **Tax anchors**: `_extract_federal_excise` ("Consommation entre 0 et 3.000 kWh",
   any upper bound),
   `_extract_energy_contribution` + `_energy_contribution_from_table`,
   `_extract_connection_fee` (`_totalenergies_cards.py`), `_extract_energy_fund`
   (`_totalenergies_overlays.py`).
   Watch especially for the wrapped-header fallback column indices if the DSO table
   width changes.
7. **DSO row parsers**: `_FLANDERS_LABELS` / `_extract_flanders_dsos` (9 cols),
   `_WALLONIA_LABELS` / `_extract_wallonia_dsos` (12 cols),
   `_extract_brussels_dsos` (7 cols + power term) (`_totalenergies_overlays.py`-). A
   new DSO name, a renamed sub-area, or a changed column order needs the label map
   and the fixed group indices updated together.
8. **Publication label + validity**: `_extract_publication_month`
   (`_totalenergies_cards.py`) and the shared `parse_valid_until` (`_validity.py`) drive
   the `publication_label` and `valid_until` diagnostics.
9. **Discovery (CI)**: `discover` (`totalenergies.py`). If the listing markup or
   the `tariff-card/latest/<SLUG>_ELECTRICITY_<REGION>_FR` link format changes,
   `live_check` will report a slug diff before the runtime fetch path breaks.
