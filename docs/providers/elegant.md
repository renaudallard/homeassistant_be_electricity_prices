# Provider: elegant

This document is the maintainer reference for the Elegant tariff-card extractor
(`providers/elegant.py`). Elegant BV sells electricity and gas in Flanders
only; this extractor reads its residential electricity products, the two of January
2027 and the three they replaced. Read
this alongside the framework and pricing references:

- [../provider-framework.md](../provider-framework.md): the `SupplierExtractor`
  protocol, the `SupplierSnapshot` / `*Rates` dataclasses, the shared `_pdf`
  helpers, and the fetch / probe / `fetch_for_month` contracts.
- [../pricing-model.md](../pricing-model.md): how `compute_breakdown` consumes
  the energy, DSO, tax, and injection overlays this extractor produces.

## Overview

| Property | Value | Source |
| --- | --- | --- |
| Extractor id | `elegant` | `elegant.py` |
| Label | `Elegant` | `elegant.py` |
| Region(s) served | Flanders only | `EXTRACTOR`, `elegant.py` |
| Publication form | One text PDF per product, read with pdfplumber (`fetch_pdf_text_layout`); since January 2027 it holds a consumption card and a feed-in card | `fetch` |
| Current card | `https://cdn.elegant.be/Pricing/TariffCharts/Current/<file>_Residential.pdf`, overwritten in place, the file named with spaces ("Zeker & Vast Electricity") since 2 November 2026 and percent-encoded | `_current_url` |
| Archive | The card in force on the first day of each month, from November 2025 (the launch day, 8 November, for that month), through the site's tariff archive, settled on the published indices | `fetch_for_month` |
| Probe | The card's `Last-Modified` | `probe` |
| Catalog | The residential electricity links on `https://www.elegant.be/tariefkaarten` | `discover` |

The listing at `elegant.be/tariefkaarten` links the same stable addresses for
the gas cards and for the non-residential edition of each product, which this
extractor does not read. It carries them in the page's JSON, where `&` is
`\u0026`. `discover` keeps the `<Product> Electricity_Residential` links alone,
takes the spaces and the `&` out of the product, which gives the archive's key
whichever way the listing spells it (the names ran together until 2 November
2026, and are percent-encoded since January 2027), and names a product it does
not know by that key.

## Contracts

| Contract id | Label | Kind | Archive key | Card file | Injection shape |
| --- | --- | --- | --- | --- | --- |
| `elegant_budget_flex` | Budget Flex | `variable`, `month_indexed` | `BudgetFlexElectricity` | `Budget Flex Electricity` | EPEXDAMREK formula plus the printed figure (`month_indexed`) |
| `elegant_budget_fix` | Budget Fix | `fixed` | `BudgetFixElectricity` | `Budget Fix Electricity` | same |
| `elegant_flex` | Flex † | `variable`, `month_indexed` | `FlexElectricity` | `Flex Electricity` | EPEXDAMSPP formula plus the printed figure (`spp_indexed`) |
| `elegant_comfortflex` | ComfortFlex † | `variable`, `month_indexed` | `ComfortFlexElectricity` | `ComfortFlex Electricity` | same |
| `elegant_zeker_vast` | Zeker & Vast † | `fixed` | `ZekerVastElectricity` | `Zeker & Vast Electricity` | same |

The three marked † are withdrawn on 1 January 2027 (`_elegant_contracts.py`): the
tariff archive offers them up to 31 December 2026 and the two Budget products
alone from the day after, when the listing dropped them as well. Their files
still answered with December's cards on 1 January, which is the card an entry on
them keeps.

Budget Flex and Budget Fix both run for a year; their cards are described under
[The cards of January 2027](#the-cards-of-january-2027), and the sections
between describe the three older products'.

Flex runs for an indefinite term and ComfortFlex for a year; their cards print
the same figures and differ in the heading and in the fixed fee's notice
period alone. Zeker & Vast fixes its energy for a year. Every product carries
`spot_indexed_injection`, and the variable ones `month_indexed_energy`: the
ENTSO-E key is optional, and without it an entry bills the printed rates, which
are the previous month's.

Because Flex and ComfortFlex print identical figures, the card's heading is
checked: its second line names the product ("Flex", "ComfortFlex", "Zeker &
Vast", followed on the archive's copies by the card's month as "09.26", or on
the cards of 8 November 2025 by that day as "08/11/2025") and the third the
segment ("Particulier"). A card for another product or for the
professional edition is refused. The product's name is read up to its last
character that is not blank: let it end inside a run of blanks and every place
in a long run read the rest of it again (`_HEADING_RE`).

## The indices

Footnote (5) defines both indices on the Belgian day-ahead quotations:
EPEXDAMREK, "het rekenkundig gemiddelde van de quoteringen voor Day Ahead EPEX
Spot Belgium", for consumption, and EPEXDAMSPP, "de SPP gewogen quoteringen",
for feed-in. Neither is known before the month closes, so the card prints its
rates at the last value known and names it: "namelijk de waarde van september
2026. Deze bedroeg 15,641 c€/kWh voor afname en 10,053 c€/kWh voor injectie".
The Zeker & Vast card names the feed-in value alone.

Elegant publishes both series behind `elegant.be/indexatie`, the page the
footnote refers to (the site's `energyExchanges` tRPC calls, in EUR/MWh). They
were checked against the other suppliers' published indices on 2026-10-16:

- EPEXDAMREK for August 2026 is 129,3175 EUR/MWh, the plain monthly mean
  Aspiravi prints for the same month (129,32), which the integration's own
  monthly mean reproduces. So `rlp_indexed` stays off and the coefficients
  resolve on the plain mean.
- EPEXDAMSPP is the series EBEM and Trevion publish from May 2026 on (42,37,
  70,89, 62,65, 79,11 and 100,53 EUR/MWh for May to September 2026, and EBEM's
  27,95 for April). It weights each quarter-hour by its own solar share, and
  sits about 0,9 EUR/MWh below the hourly SPP mean the integration computes.

A closed month is settled on these series (see [Settlement](#settlement)), so
only the running month bills on the integration's own means, with an ENTSO-E
key.

## Energy

The consumption formulas are printed once per register, in c€/kWh against the
index in c€/kWh and with the VAT inside:

```
24h          (1,0800 x EPEXDAMREK + 1,850) x 1,06
Piek         (1,0920 x EPEXDAMREK + 1,850) x 1,06
Dal          (1,0680 x EPEXDAMREK + 1,850) x 1,06
Excl. nacht  (1,0680 x EPEXDAMREK + 1,850) x 1,06
```

Against a mean in EUR/kWh a factor keeps its value and a base goes from cents to
euros; both are grossed by the multiplier the formula prints rather than by the
header's rate. Every register is read on its own row and a missing one is
refused, since each bills its own pair. The coefficients moved in August 2026
(1,1419 / 1,1632 / 1,1206 and a base of 1,987 before), so none is pinned.

The printed rates are the "Maandelijkse prijzen" row, read from the block above
the "Geschatte jaarprijs" one: the latter is a yearly estimate on the
regulator's method and no price anybody is billed. At September's 15,641 the
formulas give back every printed rate to the cent it is printed to (19,87,
20,07, 19,67 and 19,67 c€/kWh on the October 2026 card).

Zeker & Vast prints the same row with no formula behind it, which is read as a
`FixedRates` leg. The fixed fee is 75 EUR/yr on the variable cards and 120 on
Zeker & Vast. A customer who leaves early owes six months of it on the variable
cards and twelve on Zeker & Vast (`minimum_fee`, [the pricing
model](../pricing-model.md#the-standing-charge-of-a-contract-left-early)), the twelve
for another contract with Elegant too: "eveneens verschuldigd indien de Klant een
nieuwe overeenkomst aangaat bij Elegant". The
"Energiedelen" fee (75 EUR/yr) applies only to energy sharing and is not read.

## Feed-in

`0,8500 x EPEXDAMSPP - 1,500` in c€/kWh on all three cards, VAT-exempt (footnote
(2)), printed for the 24h, Piek and Dal registers alike beside the figure at
last month's index. The leg carries the formula, the printed figure as
`current` and `spp_indexed`. A field holds one credit for every register, so a
card that gives a register a formula or a figure of its own is refused. The
base was -2,000 until March 2026, -1,000 from April and -1,500 from August.

With a negative base the printed figure goes under zero when last month's
EPEXDAMSPP was low: under 17,65 EUR/MWh at -1,500, 23,5 at -2,000. No card up to
December 2026 has printed one, but the figure is read with its sign. The cards
state no floor on the credit, so none is set: a household then pays for what it
injects, at the printed figure without a day-ahead source and at the formula on
the month's own index with one.

## Units

Each formula column states its unit in the heading above it, "Afname (c€/kWh)
Injectie(2) (c€/kWh)", and footnote (5) states the indices' in the sentence
naming them ("Deze bedroeg 17,419 c€/kWh voor afname en 14,152 c€/kWh voor
injectie", Zeker & Vast's lone figure alike). Every card from November 2025 to
November 2026 spells them all "c€/kWh", the one spelling accepted. A formula is
held to its own column's heading rather than to the nearest unit, since the
feed-in heading ends nearer the first consumption factor than the consumption
one does. An index is held to its figure in the footnote, looked for from the
sentence's opening ("namelijk de waarde van ...") rather than from the
formulas, some 1900 characters and four footnotes before it, and never as far
as the yearly estimate's figures after it. A card stating another unit, or
none, is refused (`_require_unit`): read on the old scale, a consumption
formula restated in EUR/MWh would bill a base ten times its value, and one on
an index restated in EUR/MWh a factor a tenth of it.

## Network and taxes

The network table prints the eight Fluvius areas as `FLUVIUS_CARD_LABELS` spells
them, Midden-Vlaanderen cut short to "Fluvius Midden-Vl.". Each row is read with
`numeric_row` as seven figures: the digital meter's capacity, distribution and
exclusive-night rates, then the classic meter's three and its prosumer rate, of
which only the prosumer rate is kept. The data management fee is one row for
every area. On the October 2026 card every figure matches the Fluvius rows
Aspiravi, EBEM, Energy Knights and Trevion print that month. A row that does
not read leaves its area out of the table. `fetch` then refuses the live card
rather than adopt it with a hole in it, since an entry on the missing area
would fail every tick until the next good card (`require_every_area`,
`_parse.py`), so the last good card stands in. A past
month's card keeps its short table: its energy is what the month and a
contract signed then are billed on, and the month cache bills the missing area
on the nearest card of the same calendar year that prints it (`_with_nearest_area`,
`snapshot_areas.py`), and is settled all the same
(`test_a_past_month_keeps_a_short_network_table`, `tests/test_elegant.py`).

The tax block goes through `regional_tax_overlay`: the excise row opens a table
by annual volume (read into bands while its rates differ, as before August
2026), green power and WKK are summed into `flanders_renewables` (1,17 and 0,42
c€/kWh, VAT-inclusive like the rest of the card), the energy contribution and
the residential energy fund row are optional. The excise is billed from the law
whatever the card prints (`resolve_federal_excise`).

"Forfait zonnepanelen" (4,00 EUR/kVA a month) is owed only on a compensation
meter and is kept as `supplier_prosumer_eur_per_kva_year`; the integration
bills the compensation regime in Wallonia alone.

The fixed fee, the forfait and the two levies are each read past a unit in
brackets, and that bracket is read up to the next label with its bracket at
most, which reads the same unit and figure; the fee's and the forfait's
footnote with the blanks after it is one optional piece. A run of labels with
no closing bracket, or a long run of blanks after the unit, costs the card its
length: before, the first was read to its end again from each label and the
second split between two runs of blanks in every way. The card prints no VREG
maximum tariff, which `resolve_vreg_network_ceiling` supplies.

## The cards of January 2027

A law of July 2026 has feed-in on a card of its own and the whole kWh price in
one figure. Elegant's file of a Budget product holds both cards
(`split_cards`, `_elegant_2027.py`): "Tariefkaart Afname Elektriciteit", then
"Tariefkaart Injectie Elektriciteit" for the feed-in product tied to it, "Budget
Flex Injectie". Each heading names its product, its month and whom it is for
("Particulier", "Vlaanderen"); a feed-in card of another product or month is
refused.

- **Energy.** The row of prices stands under "Energieprijs (c€/kWh, incl. groene
  stroom en WKK)", and that heading is part of the match: the green power and WKK
  costs are in the price, no row prints them apart, so `renewables_in_energy` is
  set and `flanders_renewables` is 0. Budget Flex prints the same kind of formula
  as Flex, `(1,0800 x EPEXDAMREK + 2,800) x 1,06`, its base holding both costs.
  The professional card of the same month, which still prints them apart (1,10 and
  0,39 excluding VAT), has a base of 1,308.
- **Feed-in.** `(0,4500 x EPEXDAMREK - 1,000) c€/kWh` on the plain mean of the
  month, VAT-exempt, so the leg is `month_indexed` and no longer `spp_indexed`. The
  copy of Budget Flex the archive served on 1 January 2027 credits on EPEXDAMSPP
  instead; the file at the stable address had been written again that afternoon on
  EPEXDAMREK. The index is read off the formula, so both are read as they print.
  A feed-in formula on any other index is refused.
- **Indices.** Each card names its own, "namelijk de waarde van december 2026.
  Deze bedroeg 18,341 c€/kWh.", or "namelijk december 2026: 20,190 c€/kWh." on the
  archive's copy. Budget Fix names none for its consumption. A closed month settles
  each leg on the series of the index it is on.
- **Units.** The price heading, the formulas' heading, each feed-in formula and the
  index sentence state c€/kWh, and each pattern asks for it.
- **The rest** prints as before. The energy fund's residential row is gone, the
  non-residential one remains and is not read. No card states a fee for a contract
  left early, so `minimum_fee` is none.

## Archive

The site's `tarief-archief` page queries the tRPC call
`api/trpc/tariefArchief.search` with a date, the energy type and the customer
type, and gets the product offers in force on that date, each keyed
`<key>_<YYYYMMDD>` and carrying a `tariffChartUrl`; `api/tarief-archief/tariff-chart`
turns that path into the PDF. `fetch_for_month` asks for the first day of the
month, so it reads the card in force on the 1st, and passes it through
`archive_validity_check`, which refuses a card of another month. Asked for a
month that has not started, the archive offers nothing (`{"productOffers":[]}`
for 1 November 2026 and 1 March 2027, checked on 2026-10-16), so such a month
has no card, and neither does the running one (see [Settlement](#settlement)).
The archive's copies carry the month after the product's name ("Flex 09.26"), or on the launch cards the day
the offer started ("Flex 08/11/2025"), which the heading reader allows. The
same approach reads Elegant's gas cards in the sibling gas integration.

The keys of Flex, ComfortFlex and Zeker & Vast start on 8 November 2025. On 1
November the archive still offers the products Elegant sold before (`BEGreenFlexStroom` and the
like, a combined electricity and gas card of another layout), which no
contract here matches, and on the 30th these three alone. So where
the 1st has no offer for the product, `_first_offer_in` asks about the month's
last day and, when that has one, halves the days between to find the first day
that offers it: at most seven searches, and November 2025 is read on the cards
of the 8th (`FlexElectricity_20251108` and its two siblings). A contract
signed later that month is billed on them rather than on each month's card.
The months before November 2025 offer none of the products here on either
day, are `None` and fall back to the proxy. A product's offer can change
within a month: Zeker & Vast was reissued on 6 and 21 March 2026. Read from the
archive, the month is billed on the card of the 1st; on a card kept of it, as every
month is since January 2027, on the last one issued.

## Settlement

A closed month is settled on the indices Elegant publishes for it.
`energyExchanges.listIndexes` (energy type `Electricity`) names each index with
its id, the site's database key, so EPEXDAMREK and EPEXDAMSPP are looked up by
name (ids 7 and 13 on 2026-12-02), and `energyExchanges.getRates` with that id
answers its series, one row per delivery month in EUR/MWh from the month's
first day to the next month's. Asked for one month, the same call answers a row
per day, so only a row spanning a calendar month is read (`_monthly_values`).
Flex and ComfortFlex rebuild every register and the credit on the month's
values (`settled_energy`, `settled_injection`), Zeker & Vast its credit.

The answer states no unit. So a series is used only where the card's formula
gives every rate the card prints at the value the series has for the month they
were computed on, to within half a unit of their last decimal (`_month_index`): a
series restated in c€/kWh, or renumbered to answer the other index, settles
nothing. That month is the one before the card's, or in some of the archive's
copies the one before that. Only a closed month asks, and while the series has no
value for it, or does not give the card's rates, the month comes back
`provisional` and is asked again; a timeout or a 5xx is raised for the month
cache to retry. On 1 January 2027 the series gave back every rate of the 42 cards
from November 2025 to December 2026.

A card held for the month is settled in place (`settle_month`) rather than
replaced by the archive's copy, which can be an earlier issue: Budget Flex's of 1
January 2027 credits the feed-in on the other index. For the same reason the
running month is not read from the archive at all (`fetch_for_month`): its card is
the live one. The copy serves a closed month no card was kept of, in the project's
card archive or by the entry, or whose kept card could not be had. With the card
archive switched off it also takes the place of a card the entry kept, when the
refresh action asks for the month again or a new version reads cards anew.

A month used to be settled on the next card, on the indices it names for
the month. From 1 November 2026 the archive's copies name an index a month
older than the live card's: the copies of 1 November name September for all
three products, those of 1 December November for Flex but October for
ComfortFlex and Zeker & Vast, so October and November never settled that way.
The card archive's offline replay puts back the indices a row settled at
(`settling_as`, `_settle.py`) instead of asking the series or the next card
again, as it does for the other suppliers settling in place. A row settled in
place keeps the sources of its card alone, not the series' answers. One filed
before January 2027 kept what it settled on too: the series answers, or the next
month's search and card for a row settled before 2 December 2026. The replay of 3 December 2026 still dropped them, so none of
the 39 settled rows held then keeps a copy of what its month settled at.

## Tests

`tests/test_elegant_2027.py` runs against the two cards of January 2027
(`elegant_budget_flex_2027-01.pdf`, `elegant_budget_fix_2027-01.pdf`) and the
archive's copy of the first (`elegant_budget_flex_2027-01_archive.pdf`).

`tests/test_elegant.py` runs against eight cards and three index answers:

- `elegant_flex_2026-10.pdf`, `elegant_comfortflex_2026-10.pdf` and
  `elegant_zeker_vast_2026-10.pdf`: the October 2026 cards, every field read,
  the formulas reproducing the rates the Flex card prints at September's
  indices, the running month left to the live card, October
  settled on the series though the archive's copy of 1 November names
  September, and the Flex and Zeker & Vast cards refused once a heading or an
  index states another unit, or none.
- `elegant_flex_2025-11.pdf` and `elegant_zeker_vast_2025-11.pdf`: the cards
  of 8 November 2025, when the current products were launched, with the day
  after the product's name, and the launch month read on them and settled on
  the series.
- `elegant_flex_2025-12.pdf`: the December 2025 card as the archive serves it,
  with the month after the product's name, the volume table of the excise and
  the energy contribution still printed.
- `elegant_flex_2026-09.pdf` and `elegant_zeker_vast_2026-09.pdf`: the
  September 2026 cards as the archive serves them, settled on the series, and
  a series on another scale, renumbered, or not giving the rates the card
  prints settling nothing.
- `tests/fixtures/elegant_index_list_2026-12-02.json`,
  `tests/fixtures/elegant_index_rates_epexdamrek_2026-12-02.json` and
  `tests/fixtures/elegant_index_rates_epexdamspp_2026-12-02.json`: the index
  list and the two series as the site answered them on 2026-12-02, November
  2026 the last month.

`test_a_crafted_card_is_read_in_time_linear_in_its_length` hands the heading,
the fee, the forfait and the two levy readers runs of blanks or labels with no
closing bracket, about 100,000 characters each and a million for the levies,
and the unit readers a bracket of 100,000 slashes or a figure of 100,000
digits.
